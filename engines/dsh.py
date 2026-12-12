from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from session_router import (
    append_handoff_to_prompt, build_inherited_memory_block, normalize_inherit_run_ids, resolve_session_routing,
)
from telemetry_store import (
    TELEMETRY_DIR, append_event, empty_tokens, finish_agent_run, load_settings,
    set_run_pid, update_agent_progress, upsert_run_activity,
)
from usage_collector import read_dsh_headless_model_info, refresh_account_usage

from .runner import (
    JobHandle, _clean_shell_command, _summarize_phase_title, acquire_session_lock, build_subprocess_env,
    format_failure, format_token_tag, is_session_busy, resolve_timeouts, resolve_workspace, run_streaming_process,
)

VALID_DSH_PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")


def resolve_dsh_command() -> tuple[list[str], dict[str, str]]:
    """Resolve dsh executable, launching Electron-as-Node directly for desktop dsh.cmd."""
    windows = sys.platform == "win32"
    override = os.environ.get("DSH_CLI_PATH", "").strip()
    dsh_path = Path(os.path.expandvars(override)).expanduser() if override else None
    if dsh_path is None or not dsh_path.is_file():
        found = shutil.which("dsh") or shutil.which("dsh.cmd")
        if found:
            dsh_path = Path(found)
        elif windows:
            dsh_path = (
                Path.home() / "AppData/Local/Programs/DeepSeek Harness/resources/runtime/cli/bin/dsh.cmd"
            )
        else:
            dsh_path = Path.home() / ".local/bin/dsh"
    if not dsh_path.is_file():
        raise FileNotFoundError(
            "Could not locate dsh in DSH_CLI_PATH, PATH, or default install path."
        )

    dsh_path = dsh_path.resolve()
    if windows and dsh_path.name.lower() == "dsh.cmd":
        electron_exe = (dsh_path.parent / ".." / ".." / ".." / ".." / "DeepSeek Harness.exe").resolve()
        cli_js = (
            dsh_path.parent
            / ".."
            / ".."
            / ".."
            / "app.asar"
            / "dsh"
            / "node_modules"
            / "@deepseek-ai"
            / "dsh-desktop-host"
            / "lib"
            / "cli.js"
        ).resolve()
        if electron_exe.is_file():
            return (
                [str(electron_exe), "--expose-internals", str(cli_js)],
                {"ELECTRON_RUN_AS_NODE": "1"},
            )

    if windows and dsh_path.suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return ([comspec, "/d", "/c", str(dsh_path)], {})

    return ([str(dsh_path)], {})


def _format_dsh_tool_call(tool_name: str, tool_input: Any) -> tuple[str, str]:
    t = (tool_name or "tool").strip()
    inp = tool_input if isinstance(tool_input, dict) else {}
    if t in ("pwsh", "bash", "shell", "terminal"):
        cmd = _clean_shell_command(str(inp.get("command") or inp.get("cmd") or ""))
        desc = str(inp.get("description") or "").strip()
        return (desc or "运行了命令", cmd or t)
    if t == "read":
        fp = str(inp.get("file_path") or inp.get("path") or "")
        parts = [f"read {fp}"]
        if inp.get("offset") is not None:
            parts.append(f"offset={inp['offset']}")
        if inp.get("limit") is not None:
            parts.append(f"limit={inp['limit']}")
        return ("读取文件", " ".join(parts).strip())
    if t == "glob":
        pat = str(inp.get("pattern") or "*")
        pth = str(inp.get("path") or ".")
        return ("搜索文件", f"glob {pat} ({pth})")
    if t == "grep":
        pat = str(inp.get("pattern") or "")
        pth = str(inp.get("path") or ".")
        return ("检索代码", f"grep {pat} ({pth})")
    if t in ("edit", "write", "str_replace_editor"):
        fp = str(inp.get("file_path") or inp.get("path") or "")
        return ("编辑文件", f"{t} {fp}".strip())
    preview = json.dumps(inp, ensure_ascii=False) if inp else ""
    return (f"调用 {t}", f"{t} {preview[:160]}".strip())


def _parse_dsh_exit_code(result_text: str, status: str) -> int | None:
    if status in ("error", "failed"):
        return 1
    m = re.search(r"\[exit code:\s*(-?\d+)\]", result_text or "", re.I)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return 0 if status == "completed" else None


def prepare_dsh_params(
    *,
    prompt: str,
    workspace: str,
    permission_mode: str,
    session_id: str,
    session_mode: str = "auto",
    timeout: int,
    idle_timeout: int,
    model: str,
    provider: str,
    step_id: str,
    task_title: str,
    inherit_run_ids: list[str] | str | None = None,
    inherit_plan_memory: bool = False,
) -> dict[str, Any]:
    if not prompt or not prompt.strip():
        raise ValueError("prompt must not be empty.")
    if permission_mode not in VALID_DSH_PERMISSION_MODES:
        raise ValueError(
            f"invalid permission_mode {permission_mode!r}. Expected one of: {', '.join(VALID_DSH_PERMISSION_MODES)}."
        )
    cwd_path = resolve_workspace(workspace)
    base_cmd, extra_env = resolve_dsh_command()
    settings = load_settings()
    dsh_cfg = read_dsh_headless_model_info()

    locked_dsh = settings.get("dsh_model", "").strip()
    raw_override = locked_dsh or (model or "").strip()
    ov_provider = "" if locked_dsh else (provider or "").strip()
    ov_model = ""
    if raw_override:
        if "/" in raw_override and not ov_provider:
            ov_provider, ov_model = raw_override.split("/", 1)
            ov_provider = ov_provider.strip()
            ov_model = ov_model.strip()
        else:
            ov_model = raw_override
    if ov_model and not ov_provider:
        ov_provider = dsh_cfg["provider"]

    eff_provider = ov_provider or dsh_cfg["provider"]
    eff_model = ov_model or dsh_cfg["model"]
    resolved_model = f"{eff_provider}/{eff_model}"
    needs_patch = bool(ov_model) and (eff_provider != dsh_cfg["provider"] or eff_model != dsh_cfg["model"])

    eff_total, eff_idle = resolve_timeouts(timeout, idle_timeout)
    run_id = f"dsh-{uuid.uuid4().hex[:8]}"
    label = (task_title or "").strip() or prompt.strip().splitlines()[0][:64]

    routing = resolve_session_routing(
        agent="dsh",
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

    tmp_patch_path: Path | None = None
    cmd = [*base_cmd, "--profile", "headless"]
    if needs_patch:
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        tmp_patch_path = TELEMETRY_DIR / f".tmp-dsh-patch-{run_id}.yml"
        patch_yaml = (
            "- id: agent-default-model\n"
            '  name: "@deepseek-ai/dsh-agent-default-model"\n'
            "  config:\n"
            f"    provider: {json.dumps(eff_provider)}\n"
            f"    model: {json.dumps(eff_model)}\n"
        )
        tmp_patch_path.write_text(patch_yaml, encoding="utf-8")
        cmd.extend(["--patch", str(tmp_patch_path)])

    cmd.extend(
        [
            "--json",
            "--permission-mode",
            permission_mode,
            "--approval-policy",
            "never",
        ]
    )
    if resume_sid:
        cmd.extend(["--session-id", resume_sid])
    cmd.append("-")

    return {
        "run_id": run_id,
        "cwd_path": cwd_path,
        "cmd": cmd,
        "extra_env": extra_env,
        "resolved_model": resolved_model,
        "label": label,
        "permission_mode": permission_mode,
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
        "tmp_patch_path": tmp_patch_path,
    }


def execute_dsh_job(cfg: dict[str, Any], run_doc: dict[str, Any], job: JobHandle) -> str:
    run_id = cfg["run_id"]
    step_id = cfg["step_id"]
    prompt = cfg["prompt"]
    eff_total = cfg["timeout"]
    eff_idle = cfg["idle_timeout"]
    tmp_patch_path: Path | None = cfg.get("tmp_patch_path")

    env = build_subprocess_env(cfg["extra_env"])
    t0 = time.monotonic()

    append_event(
        agent="dsh",
        event_type="prompt",
        run_id=run_id,
        step_id=step_id,
        model=cfg["resolved_model"],
        summary=f"Task ({cfg['permission_mode']}): {cfg['label']}",
        detail=prompt[:2000],
    )

    state_acc: dict[str, Any] = {
        "session_id": cfg["session_id"],
        "model": cfg["resolved_model"],
        "text_chunks": [],
        "final_text": "",
        "raw_non_json": [],
        "tokens": empty_tokens(),
        "errors": [],
        "thinking_seq": 0,
        "tool_meta": {},
    }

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

        if etype == "session":
            sid = str(evt.get("sessionId") or evt.get("session_id") or "")
            if sid:
                state_acc["session_id"] = sid
                job.session_id = sid
            update_agent_progress(run_doc, activity="正在思考…", session_id=sid)
            append_event(
                agent="dsh",
                event_type="session",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=f"DSH session: {sid}",
            )
        elif etype == "status":
            phase = str(evt.get("phase") or "")
            usage = evt.get("usage")
            if isinstance(usage, dict):
                uncached_in = int(usage.get("inputTokens") or usage.get("input_tokens") or 0)
                cache_read = int(usage.get("cacheReadTokens") or usage.get("cached_input_tokens") or 0)
                cache_write = int(usage.get("cacheWriteTokens") or usage.get("cacheCreationTokens") or 0)
                out = int(usage.get("outputTokens") or usage.get("output_tokens") or 0)
                reas = int(usage.get("reasoningTokens") or usage.get("reasoning_output_tokens") or 0)
                total = int(
                    usage.get("totalTokens")
                    or usage.get("total_tokens")
                    or (uncached_in + cache_read + cache_write + out)
                )
                total_input = uncached_in + cache_read + cache_write

                tok = state_acc["tokens"]
                tok["input"] += total_input
                tok["cached"] += cache_read
                tok["output"] += out
                tok["reasoning"] += reas
                tok["total"] += total
                update_agent_progress(run_doc, tokens=tok)
                append_event(
                    agent="dsh",
                    event_type="usage",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=f"Token usage ({phase}): {format_token_tag(tok)}",
                    token_usage=dict(tok),
                )
            elif phase:
                append_event(
                    agent="dsh",
                    event_type="status",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=f"Status: {phase} (turn={evt.get('turn', '')}, step={evt.get('step', '')})",
                )
        elif etype in ("thinking", "reasoning"):
            rtext = str(evt.get("text") or evt.get("content") or "").strip()
            if rtext:
                state_acc["thinking_seq"] += 1
                title = _summarize_phase_title(rtext)
                upsert_run_activity(
                    run_doc,
                    activity={
                        "id": f"think-{state_acc['thinking_seq']}",
                        "kind": "reasoning",
                        "status": "done",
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
                    agent="dsh",
                    event_type="reasoning",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=rtext[:240],
                    detail=rtext,
                )
        elif etype in ("tool_call", "tool_use", "tool_start"):
            call_id = str(evt.get("callId") or evt.get("id") or f"call-{len(run_doc.get('activities', [])) + 1}")
            tname = str(evt.get("tool") or evt.get("name") or evt.get("toolName") or "tool")
            tinp = evt.get("input") or evt.get("arguments") or {}
            title_hint, cmd_text = _format_dsh_tool_call(tname, tinp)
            state_acc["tool_meta"][call_id] = (tname, title_hint, cmd_text)
            upsert_run_activity(
                run_doc,
                activity={
                    "id": call_id,
                    "kind": "command",
                    "status": "running",
                    "title": title_hint,
                    "command_text": cmd_text,
                    "tool_name": tname,
                    "exit_code": None,
                    "output_preview": "",
                    "detail": json.dumps(tinp, ensure_ascii=False)[:2000],
                },
                activity_label=f"{title_hint}: {cmd_text[:90]}",
            )
            append_event(
                agent="dsh",
                event_type="tool",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=f"tool_call [{tname}]: {cmd_text[:180]}",
                detail=json.dumps(tinp, ensure_ascii=False)[:2000],
            )
        elif etype in ("tool_result", "tool_end"):
            call_id = str(evt.get("callId") or evt.get("id") or "")
            status_raw = str(evt.get("status") or "completed")
            res_raw = evt.get("result")
            res_text = res_raw if isinstance(res_raw, str) else json.dumps(res_raw, ensure_ascii=False)
            exit_code = _parse_dsh_exit_code(res_text, status_raw)
            act_status = "failed" if exit_code not in (None, 0) else "done"
            tname, title_hint, cmd_text = state_acc["tool_meta"].get(call_id, ("tool", "运行了命令", call_id))
            upsert_run_activity(
                run_doc,
                activity={
                    "id": call_id or f"res-{len(run_doc.get('activities', [])) + 1}",
                    "kind": "command",
                    "status": act_status,
                    "title": title_hint,
                    "command_text": cmd_text,
                    "tool_name": tname,
                    "exit_code": exit_code,
                    "output_preview": res_text[:2000],
                },
                activity_label=f"{tname} {'失败' if act_status == 'failed' else '完成'}",
            )
            append_event(
                agent="dsh",
                event_type="tool",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=f"tool_result [{tname}, exit={exit_code}]: {res_text[:160]}",
                detail=res_text[:2000],
            )
        elif etype == "text":
            chunk = str(evt.get("text") or "").strip()
            if chunk:
                state_acc["text_chunks"].append(chunk)
                update_agent_progress(run_doc, activity="正在输出内容…")
        elif etype == "final":
            sid = str(evt.get("sessionId") or evt.get("session_id") or "")
            if sid:
                state_acc["session_id"] = sid
            ftext = str(evt.get("text") or "").strip()
            if ftext:
                state_acc["final_text"] = ftext
                append_event(
                    agent="dsh",
                    event_type="message",
                    run_id=run_id,
                    step_id=step_id,
                    model=state_acc["model"],
                    summary=ftext[:240],
                    detail=ftext,
                )
            turn_completed_event.set()
        elif etype == "error":
            err = str(evt.get("message") or evt.get("error") or evt)
            state_acc["errors"].append(err)
            append_event(
                agent="dsh",
                event_type="error",
                run_id=run_id,
                step_id=step_id,
                model=state_acc["model"],
                summary=err[:240],
                detail=err,
            )

    def _on_pid(pid: int) -> None:
        job.pid = pid
        set_run_pid(run_doc, pid)

    turn_completed_event = threading.Event()
    session_lock: threading.Lock | None = None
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
                session_id=state_acc["session_id"],
                activity="已停止",
                status_override="cancelled",
            )
            res = f"[ask_dsh] {msg} [run_id={run_id}]"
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
            session_id=state_acc["session_id"],
            activity=f"执行异常: {exc}",
        )
        res = f"[ask_dsh] Execution error: {exc}"
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res
    finally:
        if session_lock is not None:
            session_lock.release()
        if tmp_patch_path is not None and tmp_patch_path.exists():
            try:
                tmp_patch_path.unlink()
            except OSError:
                pass

    duration_ms = int((time.monotonic() - t_exec_start) * 1000)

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
            session_id=state_acc["session_id"],
            activity="已停止" if stop_reason == "cancelled" else f"超时 ({stop_reason})",
            status_override="cancelled" if stop_reason == "cancelled" else "failed",
        )
        append_event(
            agent="dsh",
            event_type="error",
            run_id=run_id,
            step_id=step_id,
            model=state_acc["model"],
            summary=msg,
        )
        refresh_account_usage(force=True)
        res = f"[ask_dsh] {msg} [run_id={run_id}]"
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res

    ok = rc == 0
    final_answer = (
        state_acc["final_text"]
        or (state_acc["text_chunks"][-1] if state_acc["text_chunks"] else "")
        or "\n".join(state_acc["raw_non_json"]).strip()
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
        session_id=state_acc["session_id"],
        activity="已完成" if ok else f"失败 (code {rc})",
    )
    refresh_account_usage(force=True)

    if not ok:
        out_text = final_answer or "\n".join(stdout_lines)
        res = format_failure("ask_dsh", rc, out_text, err_text)
        job.ok = False
        job.result_text = res
        job.done_event.set()
        return res

    if not final_answer:
        final_answer = "[ask_dsh] Completed with empty output."

    meta_parts = [
        "agent=dsh",
        f"model={state_acc['model']}",
        f"session_id={state_acc['session_id'] or ''}",
        f"run_id={run_id}",
        f"resumed={'true' if cfg.get('is_resumed') else 'false'}",
        f"route={cfg.get('route_reason') or 'new'}",
        f"tokens={format_token_tag(state_acc['tokens'])}",
    ]
    if cfg.get("inherited_run_ids"):
        meta_parts.append(f"inherited={len(cfg['inherited_run_ids'])}")
    res = f"{final_answer}\n\n[{' | '.join(meta_parts)}]"
    job.ok = True
    job.result_text = res
    job.done_event.set()
    return res
