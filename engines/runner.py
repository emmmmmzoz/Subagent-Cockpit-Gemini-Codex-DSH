from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from weakref import WeakValueDictionary

from telemetry_store import (
    append_event,
    empty_tokens,
    finish_agent_run,
    is_pid_alive,
    kill_process_tree,
    load_run_detail,
    load_settings,
    reconcile_orphaned_runs,
    start_agent_run,
    update_agent_progress,
)


def _env_number(name: str, default: int | float) -> int | float:
    try:
        value = type(default)(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return default if isinstance(value, float) and not math.isfinite(value) else value


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CODEX_MAX_CONCURRENCY = min(4, max(1, int(_env_number("CODEX_MAX_CONCURRENCY", 3))))
CODEX_LAUNCH_STAGGER_SEC = max(1.5, float(_env_number("CODEX_LAUNCH_STAGGER_SEC", 2.0)))
_CODEX_SEMAPHORE = threading.Semaphore(CODEX_MAX_CONCURRENCY)
_CODEX_LAUNCH_LOCK = threading.Lock()
_CODEX_LAST_LAUNCH_TS = 0.0

_JOBS_LOCK = threading.RLock()
_JOBS: dict[str, JobHandle] = {}
_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()


@dataclass
class JobHandle:
    run_id: str
    agent: str
    task_title: str
    done_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pid: int | None = None
    session_id: str = ""
    result_text: str = ""
    ok: bool = False


def live_run_ids() -> set[str]:
    with _JOBS_LOCK:
        return {rid for rid, j in _JOBS.items() if not j.done_event.is_set()}


def is_session_busy(session_id: str) -> bool:
    sid = (session_id or "").strip()
    if not sid:
        return False
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(sid)
        if lock is not None and lock.locked():
            return True
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if not job.done_event.is_set() and job.session_id == sid:
                return True
    return False


def register_job(run_id: str, agent: str, task_title: str, session_id: str = "") -> JobHandle:
    handle = JobHandle(run_id=run_id, agent=agent, task_title=task_title, session_id=(session_id or "").strip())
    with _JOBS_LOCK:
        _JOBS[run_id] = handle
        # Keep registry bounded to latest 100 handles
        if len(_JOBS) > 100:
            done_keys = [k for k, v in _JOBS.items() if v.done_event.is_set()]
            for k in done_keys[:len(_JOBS) - 100]:
                _JOBS.pop(k, None)
    return handle


def get_job(run_id: str) -> JobHandle | None:
    with _JOBS_LOCK:
        return _JOBS.get(run_id)


def submit_job(
    agent: str,
    cfg: dict[str, Any],
    execute: Callable[[dict[str, Any], dict[str, Any], JobHandle], str],
    *,
    background: bool,
) -> str:
    codex = agent == "codex"
    model = cfg["display_model"] if codex else cfg["resolved_model"]
    mode = cfg["sandbox_mode"] if codex else cfg["permission_mode"]
    effort = cfg["effort"] if codex else ""
    job = register_job(cfg["run_id"], agent, cfg["label"], session_id=cfg["session_id"])
    try:
        run_doc = start_agent_run(
            agent=agent, run_id=job.run_id, model=model, reasoning_effort=effort,
            step_id=cfg["step_id"], task_title=job.task_title, prompt=cfg["prompt"],
            workspace=str(cfg["cwd_path"]), mode=mode, session_id=cfg["session_id"],
            is_resumed=cfg["is_resumed"], inherited_run_ids=cfg["inherited_run_ids"],
            route_reason=cfg["route_reason"], chain_id=cfg["chain_id"],
        )

        def run() -> str:
            try:
                return execute(cfg, run_doc, job)
            finally:
                job.done_event.set()

        if background:
            threading.Thread(target=run, daemon=True).start()
        else:
            return run()
    except Exception:
        job.done_event.set()
        raise

    result = {
        "ok": True, "run_id": job.run_id, "agent": agent, "status": "running", "model": model,
        "session_id": cfg["session_id"], "is_resumed": cfg["is_resumed"], "route_reason": cfg["route_reason"],
        "chain_id": cfg["chain_id"], "inherited_run_ids": cfg["inherited_run_ids"],
        "timeout": cfg["timeout"], "idle_timeout": cfg["idle_timeout"], "task_title": job.task_title,
    }
    if codex:
        result["reasoning_effort"] = effort
    return json.dumps(result, ensure_ascii=False)


def build_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Prepare child environment with UTF-8 enforced and empty DEEPSEEK_API_KEY stripped."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if "DEEPSEEK_API_KEY" in env and not env["DEEPSEEK_API_KEY"].strip():
        env.pop("DEEPSEEK_API_KEY", None)

    if extra:
        env.update(extra)
    return env


def resolve_workspace(workspace: str) -> Path:
    raw = os.path.expandvars(workspace or ".")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"Workspace directory does not exist or is not a directory: {path}")
    return path


def format_failure(name: str, returncode: int, stdout: str, stderr: str) -> str:
    parts = [f"[{name}] exited with code {returncode}."]
    out = (stdout or "").strip()
    err = (stderr or "").strip()
    if out:
        parts.append(f"--- stdout ---\n{out}")
    if err:
        parts.append(f"--- stderr ---\n{err}")
    return "\n\n".join(parts)


def format_token_tag(tokens: dict[str, int]) -> str:
    return (
        f"in:{tokens.get('input', 0)}/cached:{tokens.get('cached', 0)}"
        f"/out:{tokens.get('output', 0)}/total:{tokens.get('total', 0)}"
    )


def resolve_timeouts(timeout: int, idle_timeout: int) -> tuple[int, int]:
    """Resolve effective (total_timeout, idle_timeout).

    The user's Cockpit setting acts as a floor so an LLM caller passing e.g. timeout=300/360
    can NEVER prematurely shorten or kill a long-running subagent below user preference:
    - If user configured 0 (unlimited), always honor 0 (unlimited).
    - Otherwise use max(user_setting, caller_arg) when caller_arg > 0.
    """
    settings = load_settings()
    user_total = max(0, int(settings.get("default_timeout", 1800)))
    user_idle = max(0, int(settings.get("default_idle_timeout", 300)))

    if user_total == 0:
        eff_total = 0
    elif timeout <= 0:
        eff_total = user_total
    else:
        eff_total = max(user_total, int(timeout))

    if user_idle == 0:
        eff_idle = 0
    elif idle_timeout <= 0:
        eff_idle = user_idle
    else:
        eff_idle = max(user_idle, int(idle_timeout))

    return eff_total, eff_idle


def run_streaming_process(
    *,
    cmd: list[str],
    prompt: str,
    cwd: Path,
    env: dict[str, str],
    timeout: float | None = None,
    idle_timeout: float,
    on_stdout_line: Callable[[str], None],
    cancel_event: threading.Event | None = None,
    on_started: Callable[[int], None] | None = None,
    turn_completed_event: threading.Event | None = None,
    completion_grace_sec: float = 8.0,
) -> tuple[int, list[str], list[str], str]:
    """Run child process with heartbeat idle timeout, optional total timeout, cancellation, and tree kill.

    Returns (returncode, stdout_lines, stderr_lines, stop_reason) where stop_reason is
    "" | "cancelled" | "idle_timeout" | "total_timeout" | "completed_graceful".
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=CREATE_NO_WINDOW,
        start_new_session=os.name == "posix",
    )

    start_ts = time.monotonic()
    last_activity = start_ts
    stop_reason = ""
    finished = threading.Event()
    stderr_lines: list[str] = []
    stdout_lines: list[str] = []

    def _kill_child() -> None:
        if not kill_process_tree(proc.pid):
            try:
                proc.kill()
            except OSError:
                pass

    def _watchdog() -> None:
        nonlocal stop_reason
        completed_since: float | None = None
        while not finished.wait(0.1):
            now = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                stop_reason = "cancelled"
            elif turn_completed_event is not None and turn_completed_event.is_set() and completion_grace_sec > 0:
                if completed_since is None:
                    completed_since = now
                elif now - completed_since >= completion_grace_sec:
                    stop_reason = "completed_graceful"
            elif idle_timeout > 0 and now - last_activity >= idle_timeout:
                stop_reason = "idle_timeout"
            elif timeout is not None and timeout > 0 and now - start_ts >= timeout:
                stop_reason = "total_timeout"
            if stop_reason:
                _kill_child()
                return

    def _feed_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt)
            proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _drain_stderr() -> None:
        nonlocal last_activity
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                last_activity = time.monotonic()
                stderr_lines.append(line.rstrip("\r\n"))
        except OSError:
            pass

    with proc:
        threads = []
        try:
            if on_started is not None:
                on_started(proc.pid)
            for target in (_watchdog, _feed_stdin, _drain_stderr):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                threads.append(thread)
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                last_activity = time.monotonic()
                line = raw_line.rstrip("\r\n")
                stdout_lines.append(line)
                if line.strip():
                    on_stdout_line(line)
            proc.wait()
        except BaseException:
            _kill_child()
            raise
        finally:
            finished.set()
            for thread in threads:
                thread.join(timeout=2)

    return proc.returncode, stdout_lines, stderr_lines, stop_reason


def get_session_lock(session_id: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[session_id] = lock
        return lock


def acquire_session_lock(
    session_id: str,
    run_doc: dict[str, Any],
    job: JobHandle,
) -> tuple[threading.Lock | None, bool]:
    """Serialize concurrent calls targeting the SAME session_id to avoid corrupting session state."""
    if job.cancel_event.is_set():
        return None, True
    sid = (session_id or "").strip()
    if not sid:
        return None, False
    lock = get_session_lock(sid)
    if lock.acquire(blocking=False):
        return lock, False

    update_agent_progress(run_doc, activity=f"排队等待同会话锁 ({sid[:16]})…")
    append_event(
        agent=run_doc["agent"],
        event_type="status",
        run_id=run_doc["run_id"],
        step_id=run_doc.get("step_id", ""),
        model=run_doc.get("model", ""),
        summary=f"Queued for same-session lock: {sid}",
    )
    while not lock.acquire(timeout=0.4):
        if job.cancel_event.is_set():
            return None, True
    if job.cancel_event.is_set():
        lock.release()
        return None, True
    return lock, False


def acquire_codex_slot_and_stagger(run_doc: dict[str, Any], job: JobHandle) -> tuple[bool, bool]:
    """Take a Codex slot and wait for the configured interval between launches.

    Returns (acquired_semaphore, was_cancelled).
    """
    global _CODEX_LAST_LAUNCH_TS

    if job.cancel_event.is_set():
        return False, True
    acquired = _CODEX_SEMAPHORE.acquire(blocking=False)
    if not acquired:
        update_agent_progress(
            run_doc,
            activity=f"排队等待 Codex 并发槽位（上限 {CODEX_MAX_CONCURRENCY}）…",
        )
        append_event(
            agent="codex",
            event_type="status",
            run_id=run_doc["run_id"],
            step_id=run_doc.get("step_id", ""),
            model=run_doc.get("model", ""),
            summary=f"Queued for Codex concurrency slot (limit={CODEX_MAX_CONCURRENCY})",
        )
        while not acquired:
            if job.cancel_event.is_set():
                return False, True
            acquired = _CODEX_SEMAPHORE.acquire(timeout=0.4)

    try:
        with _CODEX_LAUNCH_LOCK:
            wait_s = CODEX_LAUNCH_STAGGER_SEC - (time.monotonic() - _CODEX_LAST_LAUNCH_TS)
            if wait_s > 0.35:
                update_agent_progress(
                    run_doc,
                    activity=f"启动错峰等待 ({wait_s:.1f}s)…",
                )
            if job.cancel_event.wait(max(0, wait_s)):
                return True, True
            _CODEX_LAST_LAUNCH_TS = time.monotonic()
    except BaseException:
        release_codex_slot()
        raise
    return True, False


def release_codex_slot() -> None:
    _CODEX_SEMAPHORE.release()


def cancel_run(run_id: str) -> dict[str, Any]:
    rid = (run_id or "").strip()
    if not rid:
        return {"ok": False, "error": "run_id must not be empty."}

    job = get_job(rid)
    if job is not None and not job.done_event.is_set():
        job.cancel_event.set()
        return {"ok": True, "run_id": rid, "cancelled": True}

    killed = False
    doc = load_run_detail(rid)
    if doc and doc.get("status") == "running":
        pid = doc.get("pid")
        if pid and is_pid_alive(pid):
            kill_process_tree(pid)
            killed = True
        if job is None:
            finish_agent_run(
                doc,
                ok=False,
                model=doc.get("model", ""),
                tokens=doc.get("usage") or empty_tokens(),
                duration_ms=0,
                error_message="任务已被手动停止。",
                activity="已停止",
                status_override="cancelled",
            )
            killed = True

    return {"ok": True, "run_id": rid, "cancelled": killed}


def wait_for_runs(
    run_ids: list[str] | str,
    wait_seconds: int = 120,
    wait_for_any: bool = False,
) -> str:
    """Wait up to `wait_seconds` (max 240s) for one or more background subagent runs.

    Returns immediately when all (or any, if wait_for_any=True) runs finish, otherwise returns
    live progress snapshots so the primary agent can call `wait_subagent` again without ever
    hitting MCP client call timeouts.
    """
    ids = [run_ids] if isinstance(run_ids, str) else [str(x).strip() for x in run_ids if str(x).strip()]
    if not ids:
        return json.dumps({"ok": False, "error": "run_ids must not be empty."}, ensure_ascii=False)

    clamped_wait = max(1, min(240, int(wait_seconds)))
    deadline = time.monotonic() + clamped_wait

    def _is_done(rid: str) -> bool:
        job = get_job(rid)
        if job is not None:
            return job.done_event.is_set()
        doc = load_run_detail(rid)
        return doc is None or doc.get("status") != "running"

    while True:
        statuses = [_is_done(rid) for rid in ids]
        if (all(statuses) if not wait_for_any else any(statuses)) or time.monotonic() >= deadline:
            break
        time.sleep(0.35)

    reconcile_orphaned_runs(live_run_ids())

    results: list[dict[str, Any]] = []
    for rid in ids:
        doc = load_run_detail(rid)
        job = get_job(rid)
        if not doc:
            results.append({"run_id": rid, "status": "not_found"})
            continue

        acts = doc.get("activities") or []
        cmd_count = sum(1 for a in acts if a.get("kind") == "command")
        entry: dict[str, Any] = {
            "run_id": rid,
            "agent": doc.get("agent"),
            "task_title": doc.get("task_title"),
            "model": doc.get("model"),
            "reasoning_effort": doc.get("reasoning_effort", ""),
            "status": doc.get("status"),
            "duration_sec": doc.get("duration_sec"),
            "command_count": cmd_count,
            "last_activity": doc.get("last_activity", ""),
            "usage": doc.get("usage"),
            "session_id": doc.get("session_id", ""),
        }
        if doc.get("status") == "done":
            entry["final_markdown"] = doc.get("final_markdown", "")
            if job and job.result_text:
                entry["result_text"] = job.result_text
        elif doc.get("status") in ("failed", "cancelled"):
            err_msg = str(doc.get("error_message") or "")
            entry["error_message"] = err_msg
            if doc.get("agent") == "codex" and doc.get("status") == "failed":
                is_heartbeat_stall = "无任何输出/心跳" in err_msg or "idle_timeout" in err_msg
                if not is_heartbeat_stall:
                    entry["no_auto_retry"] = True
                    entry["action_required"] = "STOP_AND_REPORT_TO_USER_DO_NOT_RETRY"
        results.append(entry)

    all_finished = all(r.get("status") != "running" for r in results)
    return json.dumps(
        {"all_finished": all_finished, "runs": results},
        ensure_ascii=False,
        indent=2,
    )


def _clean_shell_command(raw_cmd: str) -> str:
    s = (raw_cmd or "").strip()
    if not s:
        return ""
    m = re.match(
        r'^(?:"[^"]*(?:powershell|pwsh|cmd)(?:\.exe)?"|\S*(?:powershell|pwsh|cmd)(?:\.exe)?)\s+(?:-[A-Za-z]+\s+)*(?:-Command|-c|/c)\s+(.+)$',
        s,
        re.I | re.S,
    )
    if m:
        inner = m.group(1).strip()
        if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ('"', "'"):
            inner = inner[1:-1]
        s = inner.replace('\\"', '"')
    return re.sub(r"\s+", " ", s).strip()


def _summarize_phase_title(text: str, max_len: int = 72) -> str:
    for line in (text or "").splitlines():
        clean = line.strip().lstrip("#*- ").strip()
        if clean:
            first_sent = re.split(r"(?<=[。！？.!?])\s+", clean, maxsplit=1)[0].strip()
            pick = first_sent if 6 <= len(first_sent) <= max_len else clean
            return (pick[: max_len - 1] + "…") if len(pick) > max_len else pick
    return "思考与规划"
