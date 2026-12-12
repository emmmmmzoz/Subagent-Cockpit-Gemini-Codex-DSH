from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any

from session_router import (
    append_handoff_to_prompt, build_inherited_memory_block, normalize_inherit_run_ids, resolve_session_routing,
)
from telemetry_store import (
    DEFAULT_CODEX_DOC_MODEL, VALID_CODEX_EFFORTS, append_event, empty_tokens, finish_agent_run, load_settings,
    set_run_pid, update_agent_progress, upsert_run_activity,
)
from usage_collector import read_codex_thread_model, refresh_account_usage

from .runner import (
    CREATE_NO_WINDOW, JobHandle, _clean_shell_command, _summarize_phase_title,
    acquire_codex_slot_and_stagger, acquire_session_lock, build_subprocess_env,
    format_failure, format_token_tag, is_session_busy, release_codex_slot,
    resolve_timeouts, resolve_workspace, run_streaming_process,
)


_CODEX_RATE_LIMIT_RE = re.compile(
    r"(429|rate[_\s-]?limit|too\s+many\s+requests|usage\s+limit|quota|insufficient_quota|"
    r"limit\s+reached|try\s+again\s+later|capacity|overloaded)",
    re.I,
)


def _codex_desktop_from_config() -> Path | None:
    config_path = Path.home() / ".codex" / "config.toml"
    if not config_path.is_file():
        return None
    try:
        raw_text = config_path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            data = tomllib.loads(raw_text)
            candidate = (
                data.get("mcp_servers", {})
                .get("node_repl", {})
                .get("env", {})
                .get("CODEX_CLI_PATH")
            )
            if isinstance(candidate, str) and candidate.strip():
                p = Path(os.path.expandvars(candidate.strip())).expanduser()
                if p.is_file():
                    return p
        except Exception:
            pass

        match = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", raw_text)
        if match:
            p = Path(os.path.expandvars(match.group(1).strip())).expanduser()
            if p.is_file():
                return p
    except Exception:
        return None
    return None


def _codex_desktop_from_appx() -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "(Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1).InstallLocation",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode == 0:
            install_loc = proc.stdout.strip()
            if install_loc:
                candidate = Path(install_loc) / "app" / "resources" / "codex.exe"
                if candidate.is_file():
                    return candidate
    except Exception:
        return None
    return None


def resolve_codex_exe() -> str:
    """Prefer CODEX_CLI_PATH / Codex Desktop's bundled engine, then PATH or fallback CLI."""
    override = os.environ.get("CODEX_CLI_PATH", "").strip()
    if override:
        candidate = Path(os.path.expandvars(override)).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())

    from_cfg = _codex_desktop_from_config()
    if from_cfg is not None:
        return str(from_cfg)

    if sys.platform == "win32":
        from_appx = _codex_desktop_from_appx()
        if from_appx is not None:
            return str(from_appx)

    which_codex = shutil.which("codex")
    if which_codex:
        return which_codex

    home = Path.home()
    if sys.platform == "win32":
        fallback = home / "AppData/Local/Programs/OpenAI/Codex/bin/codex.exe"
    else:
        fallback = home / ".local/bin/codex"
    if fallback.is_file():
        return str(fallback)

    raise FileNotFoundError(
        "Could not locate codex executable in CODEX_CLI_PATH, Codex Desktop package, PATH, or fallback path."
    )


def prepare_codex_params(
    *,
    prompt: str,
    workspace: str,
    read_only: bool,
    timeout: int,
    idle_timeout: int,
    model: str,
    reasoning_effort: str,
    step_id: str,
    task_title: str,
    session_id: str = "",
    session_mode: str = "auto",
    inherit_run_ids: list[str] | str | None = None,
    inherit_plan_memory: bool = False,
) -> dict[str, Any]:
    if not prompt or not prompt.strip():
        raise ValueError("prompt must not be empty.")
    cwd_path = resolve_workspace(workspace)
    codex_exe = resolve_codex_exe()
    settings = load_settings()

    cockpit_model = settings.get("codex_model", "").strip()
    caller_model = (model or "").strip()
    doc_model = settings.get("codex_doc_model", DEFAULT_CODEX_DOC_MODEL).strip()
    if doc_model and caller_model == doc_model and cockpit_model in ("", "gpt-6.2-sol", doc_model):
        display_model = doc_model
    else:
        display_model = cockpit_model or caller_model or "gpt-6.2-sol"
    effective_effort = settings.get("codex_reasoning_effort", "").strip().lower() or (reasoning_effort or "").strip().lower()
    if effective_effort not in VALID_CODEX_EFFORTS:
        raise ValueError(
            f"Invalid reasoning_effort {effective_effort!r}. Expected one of: {', '.join(e for e in VALID_CODEX_EFFORTS if e)}."
        )

    eff_total, eff_idle = resolve_timeouts(timeout, idle_timeout)

    run_id = f"codex-{uuid.uuid4().hex[:8]}"
    label = (task_title or "").strip() or prompt.strip().splitlines()[0][:64]
    sandbox_mode = "read-only" if read_only else "workspace-write"

    routing = resolve_session_routing(
        agent="codex",
        workspace=str(cwd_path),
        prompt=prompt,
        task_title=label,
        session_id=session_id,
        session_mode=session_mode,
        inherit_run_ids=inherit_run_ids,
        is_session_busy=is_session_busy,
    )
    resume_sid = routing["session_id"]
    is_resumed = bool(routing["is_resumed"])

    merged_inherits = list(
        dict.fromkeys([*(routing.get("auto_inherit_run_ids") or []), *normalize_inherit_run_ids(inherit_run_ids)])
    )
    handoff_block, loaded_inherit_ids = build_inherited_memory_block(
        inherit_run_ids=merged_inherits,
        inherit_plan_memory=bool(inherit_plan_memory),
    )
    effective_prompt = append_handoff_to_prompt(prompt, handoff_block)

    if resume_sid:
        cmd = [
            codex_exe,
            "exec",
            "resume",
            "--json",
            "--skip-git-repo-check",
            "-c",
            f'sandbox_mode="{sandbox_mode}"',
        ]
        cmd.extend(["-m", display_model])
        if effective_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        cmd.extend([resume_sid, "-"])
    else:
        cmd = [
            codex_exe,
            "exec",
            "--json",
            "-s",
            sandbox_mode,
            "-C",
            str(cwd_path),
            "--skip-git-repo-check",
            "--color",
            "never",
        ]
        cmd.extend(["-m", display_model])
        if effective_effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effective_effort}"'])
        cmd.append("-")

    return {
        "run_id": run_id,
        "cwd_path": cwd_path,
        "cmd": cmd,
        "display_model": display_model,
        "effort": effective_effort,
        "label": label,
        "sandbox_mode": sandbox_mode,
        "session_id": resume_sid,
        "is_resumed": is_resumed,
        "route_reason": routing["route_reason"],
        "chain_id": routing["chain_id"],
        "inherited_run_ids": loaded_inherit_ids,
        "timeout": eff_total,
        "idle_timeout": eff_idle,
        "step_id": step_id,
        "prompt": prompt,
        "effective_prompt": effective_prompt,
    }


def execute_codex_job(cfg: dict[str, Any], run_doc: dict[str, Any], job: JobHandle) -> str:
    run_id = cfg["run_id"]
    step_id = cfg["step_id"]
    prompt = cfg["prompt"]
    eff_total = cfg["timeout"]
    eff_idle = cfg["idle_timeout"]
    effort = cfg["effort"]

    env = build_subprocess_env()
    t0 = time.monotonic()

    append_event(
        agent="codex",
        event_type="prompt",
        run_id=run_id,
        step_id=step_id,
        model=cfg["display_model"],
        summary=f"Task ({cfg['sandbox_mode']}" + (f", {effort}" if effort else "") + f"): {cfg['label']}",
        detail=prompt[:2000],
    )

    state_acc: dict[str, Any] = {
        "thread_id": cfg.get("session_id", ""),
        "model": cfg["display_model"],
        "messages": [],
        "raw_non_json": [],
        "tokens": empty_tokens(),
        "errors": [],
        "pending_phase_msg_idx": None,
    }

    def _promote_last_message_to_phase() -> None:
        if state_acc["messages"] and state_acc["pending_phase_msg_idx"] != len(state_acc["messages"]) - 1:
            idx = len(state_acc["messages"]) - 1
            msg_text = state_acc["messages"][idx]
            state_acc["pending_phase_msg_idx"] = idx
            upsert_run_activity(
                run_doc,
                activity={
                    "id": f"phase-msg-{idx}",
                    "kind": "phase",
                    "status": "done",
                    "title": _summarize_phase_title(msg_text),
                    "command_text": "",
                    "tool_name": "",
                    "exit_code": None,
                    "output_preview": "",
                    "detail": msg_text,
                },
                activity_label=_summarize_phase_title(msg_text),
            )

    def _handle_line(line: str) -> None:
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            state_acc["raw_non_json"].append(line)
            return
        if not isinstance(evt, dict):
            return

        etype = str(evt.get("type", ""))
        if isinstance(evt.get("model"), str) and evt["model"].strip():
            state_acc["model"] = evt["model"].strip()

        if etype == "thread.started":
            tid = str(evt.get("thread_id") or "")
            state_acc["thread_id"] = tid
            if tid:
                job.session_id = tid
            update_agent_progress(run_doc, activity="正在思考…", session_id=tid)
            append_event(
                agent="codex",
                event_type="session",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=f"Codex thread started: {tid}",
            )
        elif etype == "turn.started":
            update_agent_progress(run_doc, activity="正在思考…")
            append_event(
                agent="codex",
                event_type="status",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary="Turn started",
            )
        elif etype in ("item.started", "item.updated", "item.completed"):
            item = evt.get("item")
            if not isinstance(item, dict):
                return
            itype = str(item.get("type", ""))
            item_id = str(item.get("id") or f"item-{len(run_doc.get('activities', [])) + 1}")

            if itype == "agent_message":
                text = str(item.get("text") or "").strip()
                if text and etype == "item.completed":
                    state_acc["messages"].append(text)
                    update_agent_progress(run_doc, activity="正在组织回复…")
                    append_event(
                        agent="codex",
                        event_type="message",
                        run_id=run_id,
                        step_id=step_id,
                        model=state_acc["model"],
                        summary=text[:240],
                        detail=text,
                    )
            elif itype == "reasoning":
                rtext = str(item.get("text") or item.get("summary") or "").strip()
                if rtext:
                    title = _summarize_phase_title(rtext)
                    upsert_run_activity(
                        run_doc,
                        activity={
                            "id": item_id,
                            "kind": "reasoning",
                            "status": "running" if etype != "item.completed" else "done",
                            "title": title,
                            "command_text": "",
                            "tool_name": "",
                            "exit_code": None,
                            "output_preview": "",
                            "detail": rtext[:3000],
                        },
                        activity_label=f"思考: {title}",
                    )
                    append_event(
                        agent="codex",
                        event_type="reasoning",
                        run_id=run_id,
                        step_id=step_id,
                        model=state_acc["model"],
                        summary=rtext[:240],
                        detail=rtext,
                    )
            elif itype == "command_execution":
                _promote_last_message_to_phase()
                raw_cmd = str(item.get("command") or "")
                clean_cmd = _clean_shell_command(raw_cmd)
                exit_code = item.get("exit_code")
                agg_out = str(item.get("aggregated_output") or "")
                is_done = etype == "item.completed" or item.get("status") in ("completed", "failed")
                act_status = (
                    "running"
                    if not is_done
                    else ("failed" if exit_code not in (None, 0) else "done")
                )
                upsert_run_activity(
                    run_doc,
                    activity={
                        "id": item_id,
                        "kind": "command",
                        "status": act_status,
                        "title": "运行了命令",
                        "command_text": clean_cmd or raw_cmd,
                        "tool_name": "command_execution",
                        "exit_code": exit_code,
                        "output_preview": agg_out[:2000],
                        "detail": raw_cmd,
                    },
                    activity_label=f"运行命令: {clean_cmd[:90]}",
                )
                append_event(
                    agent="codex",
                    event_type="tool",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=f"command_execution [{act_status}, exit={exit_code}]: {clean_cmd[:180]}",
                    detail=agg_out[:2000],
                )
            elif itype in ("mcp_tool_call", "file_change", "web_search"):
                _promote_last_message_to_phase()
                cmd_desc = str(
                    item.get("tool")
                    or item.get("name")
                    or item.get("query")
                    or item.get("command")
                    or itype
                )
                is_done = etype == "item.completed"
                upsert_run_activity(
                    run_doc,
                    activity={
                        "id": item_id,
                        "kind": "command",
                        "status": "done" if is_done else "running",
                        "title": f"调用 {itype}",
                        "command_text": cmd_desc,
                        "tool_name": itype,
                        "exit_code": 0 if is_done else None,
                        "output_preview": json.dumps(item, ensure_ascii=False)[:1200],
                        "detail": json.dumps(item, ensure_ascii=False)[:2000],
                    },
                    activity_label=f"{itype}: {cmd_desc[:90]}",
                )
                append_event(
                    agent="codex",
                    event_type="tool",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=f"{itype}: {cmd_desc[:180]}",
                    detail=json.dumps(item, ensure_ascii=False)[:2000],
                )
            elif itype == "error":
                msg = str(item.get("message") or "").strip()
                if msg:
                    if "ignoring" in msg.lower() and "unrecognized configuration" in msg.lower():
                        append_event(
                            agent="codex",
                            event_type="warning",
                            run_id=run_id,
                            step_id=step_id,
                            model=state_acc["model"],
                            summary=msg.splitlines()[0][:200],
                        )
                    else:
                        state_acc["errors"].append(msg)
                        append_event(
                            agent="codex",
                            event_type="error",
                            run_id=run_id,
                            step_id=step_id,
                            model=state_acc["model"],
                            summary=msg[:240],
                            detail=msg,
                        )
        elif etype == "turn.completed":
            usage = evt.get("usage")
            if isinstance(usage, dict):
                inp = int(usage.get("input_tokens") or 0)
                cached = int(usage.get("cached_input_tokens") or 0)
                out = int(usage.get("output_tokens") or 0)
                reas = int(usage.get("reasoning_output_tokens") or 0)
                tot = int(usage.get("total_tokens") or (inp + out))
                tok = state_acc["tokens"]
                tok["input"] += inp
                tok["cached"] += cached
                tok["output"] += out
                tok["reasoning"] += reas
                tok["total"] += tot
                update_agent_progress(run_doc, activity="正在收尾…", tokens=tok)
                append_event(
                    agent="codex",
                    event_type="usage",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=f"Token usage: {format_token_tag(tok)}",
                    token_usage=dict(tok),
                )
            turn_completed_event.set()
        elif etype in ("turn.failed", "error"):
            err_obj = evt.get("error") or evt.get("message") or str(evt)
            err_str = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            state_acc["errors"].append(err_str)
            append_event(
                agent="codex",
                event_type="error",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=err_str[:240],
                detail=err_str,
            )

    def _on_pid(pid: int) -> None:
        job.pid = pid
        set_run_pid(run_doc, pid)

    turn_completed_event = threading.Event()
    session_lock: threading.Lock | None = None
    acquired_sem = False
    try:
        session_lock, cancelled_sess = acquire_session_lock(cfg.get("session_id", ""), run_doc, job)
        if cancelled_sess:
            duration_ms = int((time.monotonic() - t0) * 1000)
            msg = "任务在等待同会话锁阶段已被手动停止。"
            finish_agent_run(
                run_doc,
                ok=False,
                model=state_acc["model"],
                tokens=state_acc["tokens"],
                duration_ms=duration_ms,
                error_message=msg,
                session_id=state_acc["thread_id"],
                activity="已停止",
                status_override="cancelled",
            )
            res = f"[ask_codex_gpt] {msg} [run_id={run_id}]"
            job.ok = False
            job.result_text = res
            job.done_event.set()
            return res

        acquired_sem, cancelled_before_start = acquire_codex_slot_and_stagger(run_doc, job)
        if cancelled_before_start:
            duration_ms = int((time.monotonic() - t0) * 1000)
            msg = "任务在排队/错峰等待阶段已被手动停止。"
            finish_agent_run(
                run_doc,
                ok=False,
                model=state_acc["model"],
                tokens=state_acc["tokens"],
                duration_ms=duration_ms,
                error_message=msg,
                session_id=state_acc["thread_id"],
                activity="已停止",
                status_override="cancelled",
            )
            res = f"[ask_codex_gpt] {msg} [run_id={run_id}]"
            job.ok = False
            job.result_text = res
            job.done_event.set()
            return res

        t_exec_start = time.monotonic()
        rc, stdout_lines, stderr_lines, stop_reason = run_streaming_process(
            cmd=cfg["cmd"],
            prompt=cfg.get("effective_prompt") or prompt,
            cwd=cfg["cwd_path"],
            env=env,
            timeout=eff_total,
            idle_timeout=eff_idle,
            on_stdout_line=_handle_line,
            cancel_event=job.cancel_event,
            on_started=_on_pid,
            turn_completed_event=turn_completed_event,
            completion_grace_sec=8.0,
        )
        if stop_reason == "completed_graceful":
            stop_reason = ""
            rc = 0
    except Exception as exc:
        duration_ms = int((time.monotonic() - t0) * 1000)
        finish_agent_run(
            run_doc,
            ok=False,
            model=state_acc["model"],
            tokens=state_acc["tokens"],
            duration_ms=duration_ms,
            error_message=str(exc),
            activity=f"执行异常: {exc}",
        )
        res = (
            f"[ask_codex_gpt] Execution error: {exc}\n\n"
            "[NO_AUTO_RETRY: Codex execution failed — stop immediately and report to user without retrying.]"
        )
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res
    finally:
        if acquired_sem:
            release_codex_slot()
        if session_lock is not None:
            session_lock.release()

    duration_ms = int((time.monotonic() - t_exec_start) * 1000)
    if state_acc["thread_id"]:
        exact_model = read_codex_thread_model(state_acc["thread_id"])
        if exact_model:
            state_acc["model"] = exact_model

    if stop_reason:
        reason_map = {
            "cancelled": "任务已被手动停止。",
            "idle_timeout": f"连续 {eff_idle} 秒无任何输出/心跳，判定为卡死并已终止。",
            "total_timeout": f"总运行时长已达到上限 {eff_total} 秒并已终止。",
        }
        msg = reason_map.get(stop_reason, stop_reason)
        finish_agent_run(
            run_doc,
            ok=False,
            model=state_acc["model"],
            tokens=state_acc["tokens"],
            duration_ms=duration_ms,
            error_message=msg,
            session_id=state_acc["thread_id"],
            activity="已停止" if stop_reason == "cancelled" else f"超时 ({stop_reason})",
            status_override="cancelled" if stop_reason == "cancelled" else "failed",
        )
        append_event(
            agent="codex",
            event_type="error",
            run_id=run_id,
            step_id=step_id,
            model=state_acc["model"],
            summary=msg,
        )
        refresh_account_usage(force=True, preferred_codex_thread=state_acc["thread_id"])
        res = f"[ask_codex_gpt] {msg} [run_id={run_id}]"
        if stop_reason == "total_timeout":
            res += "\n\n[NO_AUTO_RETRY: Codex exceeded its total timeout.]"
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res

    ok = rc == 0
    final_answer = (
        state_acc["messages"][-1]
        if state_acc["messages"]
        else "\n".join(state_acc["raw_non_json"]).strip()
    )
    err_text = "\n".join(state_acc["errors"]) if state_acc["errors"] else "\n".join(stderr_lines)

    finish_agent_run(
        run_doc,
        ok=ok,
        model=state_acc["model"],
        tokens=state_acc["tokens"],
        duration_ms=duration_ms,
        final_markdown=final_answer if ok else "",
        error_message="" if ok else err_text,
        session_id=state_acc["thread_id"],
        activity="已完成" if ok else f"失败 (code {rc})",
    )
    refresh_account_usage(force=True, preferred_codex_thread=state_acc["thread_id"])

    if not ok:
        out_text = final_answer or "\n".join(stdout_lines)
        is_rl = bool(_CODEX_RATE_LIMIT_RE.search(err_text or "") or _CODEX_RATE_LIMIT_RE.search(out_text or ""))
        tag = (
            "[NO_AUTO_RETRY: Codex hit rate-limit/quota — stop ALL Codex calls immediately and report to user without retrying.]"
            if is_rl
            else "[NO_AUTO_RETRY: Codex returned an error (non-heartbeat) — stop immediately and report to user without auto-retrying.]"
        )
        res = f"{format_failure('ask_codex_gpt', rc, out_text, err_text)}\n\n{tag}"
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res

    if not final_answer:
        final_answer = "[ask_codex_gpt] Completed with empty output."

    meta_parts = [
        "agent=codex",
        f"model={state_acc['model']}",
    ]
    if effort:
        meta_parts.append(f"effort={effort}")
    meta_parts.extend(
        [
            f"session_id={state_acc['thread_id'] or ''}",
            f"run_id={run_id}",
            f"resumed={'true' if cfg.get('is_resumed') else 'false'}",
            f"route={cfg.get('route_reason') or 'new'}",
            f"tokens={format_token_tag(state_acc['tokens'])}",
        ]
    )
    if cfg.get("inherited_run_ids"):
        meta_parts.append(f"inherited={len(cfg['inherited_run_ids'])}")
    res = f"{final_answer}\n\n[{' | '.join(meta_parts)}]"
    job.ok = True
    job.result_text = res
    job.done_event.set()
    return res
