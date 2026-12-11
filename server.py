from __future__ import annotations

import argparse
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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

try:
    from mcp.server.mcpserver import MCPServer as _ServerClass
except ImportError:
    from mcp.server.fastmcp import FastMCP as _ServerClass

from mcp.types import CallToolResult, TextContent

from telemetry_store import (
    BASE_DIR,
    TELEMETRY_DIR,
    VALID_CODEX_EFFORTS,
    append_event,
    empty_tokens,
    extract_topic_keywords,
    extract_touched_files,
    finish_agent_run,
    get_pinned_session,
    init_plan,
    is_pid_alive,
    kill_process_tree,
    list_sessions_from_registry,
    load_run_detail,
    load_session_registry,
    load_settings,
    load_state,
    normalize_workspace_key,
    read_recent_events,
    reconcile_orphaned_runs,
    reset_panel_telemetry,
    save_settings,
    set_pinned_session,
    set_run_pid,
    start_agent_run,
    summarize_ledger,
    update_agent_progress,
    update_plan_step,
    upsert_run_activity,
)
from usage_collector import (
    collect_codex_session_usage,
    list_available_models,
    read_codex_default_model,
    read_codex_thread_model,
    read_dsh_headless_model_info,
    refresh_account_usage,
)

mcp = _ServerClass("local-subagents")

CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Codex account-protection guardrails (DSH remains unrestricted)
CODEX_MAX_CONCURRENCY: int = min(4, max(1, int(os.environ.get("CODEX_MAX_CONCURRENCY", "3"))))
CODEX_LAUNCH_STAGGER_SEC: float = max(1.5, float(os.environ.get("CODEX_LAUNCH_STAGGER_SEC", "2.0")))
_CODEX_SEMAPHORE = threading.Semaphore(CODEX_MAX_CONCURRENCY)
_CODEX_LAUNCH_LOCK = threading.Lock()
_CODEX_LAST_LAUNCH_TS: float = 0.0

# Per-session_id locks preventing concurrent writes to the exact same Codex/DSH session
_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.Lock] = {}

_CODEX_RATE_LIMIT_RE = re.compile(
    r"(429|rate[_\s-]?limit|too\s+many\s+requests|usage\s+limit|quota|insufficient_quota|"
    r"limit\s+reached|try\s+again\s+later|capacity|overloaded)",
    re.I,
)

CODEX_CLI_ENV = os.environ.get("CODEX_CLI_PATH", "").strip()
CODEX_CLI_FALLBACK = Path.home() / "AppData" / "Local" / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
DSH_CLI_ENV = os.environ.get("DSH_CLI_PATH", "").strip()
DSH_FALLBACK = (
    Path.home()
    / "AppData"
    / "Local"
    / "Programs"
    / "DeepSeek Harness"
    / "resources"
    / "runtime"
    / "cli"
    / "bin"
    / "dsh.cmd"
)

VALID_DSH_PERMISSION_MODES = ("read-only", "workspace-write", "danger-full-access")
VALID_STEP_STATUSES = ("pending", "running", "done", "failed")
VALID_SESSION_MODES = ("auto", "resume", "new")

AUTO_RESUME_MAX_AGE_HOURS = 24.0
AUTO_RESUME_MAX_TURNS = 10
AUTO_RESUME_MAX_TOKENS = 4_000_000
AUTO_RESUME_MIN_SCORE = 3.0

COCKPIT_APP_URI = "ui://subagent-cockpit/app.html"
COCKPIT_HTML_PATH = BASE_DIR / "extension" / "dist" / "cockpit.html"

COCKPIT_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": COCKPIT_APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Subagent Cockpit"},
            {"type": "global", "title": "Subagent Cockpit"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}


@dataclass
class _JobHandle:
    run_id: str
    agent: str
    task_title: str
    done_event: threading.Event = field(default_factory=threading.Event)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pid: int | None = None
    session_id: str = ""
    result_text: str = ""
    ok: bool = False


_JOBS_LOCK = threading.RLock()
_JOBS: dict[str, _JobHandle] = {}


def _live_run_ids() -> set[str]:
    with _JOBS_LOCK:
        return {rid for rid, j in _JOBS.items() if not j.done_event.is_set()}


def _is_session_busy(session_id: str) -> bool:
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


def _register_job(run_id: str, agent: str, task_title: str, session_id: str = "") -> _JobHandle:
    handle = _JobHandle(run_id=run_id, agent=agent, task_title=task_title, session_id=(session_id or "").strip())
    with _JOBS_LOCK:
        _JOBS[run_id] = handle
        # Keep registry bounded to latest 100 handles
        if len(_JOBS) > 100:
            done_keys = [k for k, v in _JOBS.items() if v.done_event.is_set()]
            for k in done_keys[:-60]:
                _JOBS.pop(k, None)
    return handle


def _build_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Prepare child environment with UTF-8 enforced and empty DEEPSEEK_API_KEY stripped."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if "DEEPSEEK_API_KEY" in env and not env["DEEPSEEK_API_KEY"].strip():
        env.pop("DEEPSEEK_API_KEY", None)

    if extra:
        env.update(extra)
    return env


def _resolve_workspace(workspace: str) -> Path:
    raw = os.path.expandvars(workspace or ".")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"Workspace directory does not exist or is not a directory: {path}")
    return path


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
                p = Path(candidate.strip())
                if p.is_file():
                    return p
        except Exception:
            pass

        match = re.search(r"CODEX_CLI_PATH\s*=\s*['\"]([^'\"]+)['\"]", raw_text)
        if match:
            p = Path(match.group(1).strip())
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


def _resolve_codex_exe() -> str:
    """Prefer CODEX_CLI_PATH / Codex Desktop's bundled engine, then PATH or fallback CLI."""
    if CODEX_CLI_ENV and Path(CODEX_CLI_ENV).is_file():
        return CODEX_CLI_ENV

    from_cfg = _codex_desktop_from_config()
    if from_cfg is not None:
        return str(from_cfg)

    from_appx = _codex_desktop_from_appx()
    if from_appx is not None:
        return str(from_appx)

    which_codex = shutil.which("codex")
    if which_codex:
        return which_codex

    if CODEX_CLI_FALLBACK.is_file():
        return str(CODEX_CLI_FALLBACK)

    raise FileNotFoundError(
        "Could not locate codex executable in CODEX_CLI_PATH, Codex Desktop package, PATH, or fallback path."
    )


def _resolve_dsh_command() -> tuple[list[str], dict[str, str]]:
    """Resolve dsh executable, launching Electron-as-Node directly for desktop dsh.cmd."""
    dsh_path_str = ""
    if DSH_CLI_ENV and Path(DSH_CLI_ENV).is_file():
        dsh_path_str = DSH_CLI_ENV
    else:
        dsh_path_str = (
            shutil.which("dsh")
            or shutil.which("dsh.cmd")
            or (str(DSH_FALLBACK) if DSH_FALLBACK.is_file() else "")
        )
    if not dsh_path_str:
        raise FileNotFoundError(
            "Could not locate dsh in DSH_CLI_PATH, PATH, or default install path."
        )

    dsh_path = Path(dsh_path_str)
    if dsh_path.name.lower() == "dsh.cmd":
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

    if dsh_path.suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return ([comspec, "/d", "/c", str(dsh_path)], {})

    return ([str(dsh_path)], {})


def _format_failure(name: str, returncode: int, stdout: str, stderr: str) -> str:
    parts = [f"[{name}] exited with code {returncode}."]
    out = (stdout or "").strip()
    err = (stderr or "").strip()
    if out:
        parts.append(f"--- stdout ---\n{out}")
    if err:
        parts.append(f"--- stderr ---\n{err}")
    return "\n\n".join(parts)


def _format_token_tag(tokens: dict[str, int]) -> str:
    return (
        f"in:{tokens.get('input', 0)}/cached:{tokens.get('cached', 0)}"
        f"/out:{tokens.get('output', 0)}/total:{tokens.get('total', 0)}"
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


def _resolve_timeouts(timeout: int, idle_timeout: int) -> tuple[int, int]:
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


def _run_streaming_process(
    *,
    cmd: list[str],
    prompt: str,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    idle_timeout: int,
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
    )

    if on_started is not None and proc.pid:
        on_started(proc.pid)

    start_ts = time.monotonic()
    last_activity = [start_ts]
    stop_reason = [""]
    finished = threading.Event()
    stderr_lines: list[str] = []
    stdout_lines: list[str] = []

    def _terminate(reason: str) -> None:
        if not stop_reason[0]:
            stop_reason[0] = reason
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except OSError:
            pass

    def _watchdog() -> None:
        completed_since: float | None = None
        while not finished.wait(1.0):
            if cancel_event is not None and cancel_event.is_set():
                _terminate("cancelled")
                return
            now = time.monotonic()
            if turn_completed_event is not None and turn_completed_event.is_set():
                if completed_since is None:
                    completed_since = now
                elif completion_grace_sec > 0 and (now - completed_since) >= completion_grace_sec:
                    _terminate("completed_graceful")
                    return
                continue
            if idle_timeout > 0 and (now - last_activity[0]) >= idle_timeout:
                _terminate("idle_timeout")
                return
            if timeout > 0 and (now - start_ts) >= timeout:
                _terminate("total_timeout")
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
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                last_activity[0] = time.monotonic()
                stderr_lines.append(line.rstrip("\r\n"))
        except OSError:
            pass

    t_watch = threading.Thread(target=_watchdog, daemon=True)
    t_in = threading.Thread(target=_feed_stdin, daemon=True)
    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_watch.start()
    t_in.start()
    t_err.start()

    assert proc.stdout is not None
    try:
        for raw_line in proc.stdout:
            last_activity[0] = time.monotonic()
            line = raw_line.rstrip("\r\n")
            stdout_lines.append(line)
            if line.strip():
                on_stdout_line(line)
    finally:
        finished.set()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=3)
            except OSError:
                pass
        t_in.join(timeout=2)
        t_err.join(timeout=2)
        t_watch.join(timeout=2)

    return proc.returncode if proc.returncode is not None else -1, stdout_lines, stderr_lines, stop_reason[0]


def _parse_iso_age_hours(iso_str: str) -> float:
    raw = (iso_str or "").strip()
    if not raw:
        return 9999.0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return 9999.0


def _score_session_candidate(
    cand: dict[str, Any],
    prompt_files_low: set[str],
    prompt_kw_low: set[str],
) -> tuple[float, float]:
    """Return (score, age_hours) based on zero-cost file & anchor keyword overlap."""
    cand_files = {str(x).lower() for x in (cand.get("touched_files") or []) if x}
    cand_kws = {str(x).lower() for x in (cand.get("topic_keywords") or []) if x}

    file_hits = len(prompt_files_low & cand_files)
    kw_hits = len(prompt_kw_low & cand_kws)
    raw_score = min(9.0, file_hits * 3.0) + min(6.0, kw_hits * 1.5)

    age_h = _parse_iso_age_hours(str(cand.get("last_active_at") or ""))
    if age_h <= 6.0:
        decay = 1.0
    elif age_h <= AUTO_RESUME_MAX_AGE_HOURS:
        decay = 0.85
    else:
        decay = 0.4
    return raw_score * decay, age_h


def _is_within_resume_budget(cand: dict[str, Any], age_hours: float) -> bool:
    turns = int(cand.get("turn_count") or 0)
    cum_tot = int(((cand.get("cumulative_tokens") or {}).get("total")) or 0)
    return (
        age_hours <= AUTO_RESUME_MAX_AGE_HOURS
        and turns < AUTO_RESUME_MAX_TURNS
        and cum_tot < AUTO_RESUME_MAX_TOKENS
    )


def _resolve_session_routing(
    *,
    agent: str,
    workspace: str,
    prompt: str,
    task_title: str,
    session_id: str,
    session_mode: str,
    inherit_run_ids: list[str] | str | None,
) -> dict[str, Any]:
    """Determine whether to start a new session, natively resume an existing session, or auto-handoff."""
    mode = (session_mode or "auto").strip().lower()
    if mode not in VALID_SESSION_MODES:
        raise ValueError(
            f"Invalid session_mode {session_mode!r}. Expected one of: {', '.join(VALID_SESSION_MODES)}."
        )

    explicit_sid = (session_id or "").strip()
    reg = load_session_registry()
    sessions_map = reg.get("sessions") or {}
    norm_ws = normalize_workspace_key(workspace)

    if mode == "new":
        return {
            "session_id": "",
            "is_resumed": False,
            "route_reason": "new",
            "chain_id": "",
            "auto_inherit_run_ids": [],
        }

    # Explicit session_id passed (in auto or resume mode)
    if explicit_sid:
        entry = sessions_map.get(explicit_sid)
        if isinstance(entry, dict):
            entry_agent = str(entry.get("agent") or "").lower()
            entry_chain = str(entry.get("chain_id") or "")
            entry_rid = str(entry.get("latest_run_id") or "").strip()
            if entry_agent and entry_agent != agent:
                return {
                    "session_id": "",
                    "is_resumed": False,
                    "route_reason": "auto_handoff",
                    "chain_id": entry_chain,
                    "auto_inherit_run_ids": [entry_rid] if entry_rid else [],
                }
            return {
                "session_id": explicit_sid,
                "is_resumed": True,
                "route_reason": "explicit",
                "chain_id": entry_chain,
                "auto_inherit_run_ids": [],
            }
        return {
            "session_id": explicit_sid,
            "is_resumed": True,
            "route_reason": "explicit",
            "chain_id": "",
            "auto_inherit_run_ids": [],
        }

    def _ws_compatible(cand: dict[str, Any]) -> bool:
        if not norm_ws:
            return True
        cand_ws = str(cand.get("workspace_key") or normalize_workspace_key(str(cand.get("workspace") or "")))
        if not cand_ws:
            return True
        return cand_ws == norm_ws or cand_ws.startswith(norm_ws + "/") or norm_ws.startswith(cand_ws + "/")

    # Check pinned anchor for this agent first (valid for both mode=="resume" and mode=="auto")
    pinned_sid = get_pinned_session(agent)
    if pinned_sid and isinstance(sessions_map.get(pinned_sid), dict):
        pinned_cand = sessions_map[pinned_sid]
        if _ws_compatible(pinned_cand) and not _is_session_busy(pinned_sid):
            age_h = _parse_iso_age_hours(str(pinned_cand.get("last_active_at") or ""))
            pinned_chain = str(pinned_cand.get("chain_id") or "")
            pinned_rid = str(pinned_cand.get("latest_run_id") or "").strip()
            if _is_within_resume_budget(pinned_cand, age_h) or mode == "resume":
                return {
                    "session_id": pinned_sid,
                    "is_resumed": True,
                    "route_reason": "pinned",
                    "chain_id": pinned_chain,
                    "auto_inherit_run_ids": [],
                }
            if pinned_rid:
                return {
                    "session_id": "",
                    "is_resumed": False,
                    "route_reason": "auto_handoff",
                    "chain_id": pinned_chain,
                    "auto_inherit_run_ids": [pinned_rid],
                }

    # Explicit mode=="resume" without session_id: resume latest idle compatible session for this agent
    if mode == "resume":
        for cand in list_sessions_from_registry(workspace=workspace, agent=agent, limit=8):
            csid = str(cand.get("session_id") or "").strip()
            if not csid or _is_session_busy(csid):
                continue
            age_h = _parse_iso_age_hours(str(cand.get("last_active_at") or ""))
            c_chain = str(cand.get("chain_id") or "")
            c_rid = str(cand.get("latest_run_id") or "").strip()
            if _is_within_resume_budget(cand, age_h):
                return {
                    "session_id": csid,
                    "is_resumed": True,
                    "route_reason": "explicit",
                    "chain_id": c_chain,
                    "auto_inherit_run_ids": [],
                }
            if c_rid:
                return {
                    "session_id": "",
                    "is_resumed": False,
                    "route_reason": "auto_handoff",
                    "chain_id": c_chain,
                    "auto_inherit_run_ids": [c_rid],
                }
        return {
            "session_id": "",
            "is_resumed": False,
            "route_reason": "new",
            "chain_id": "",
            "auto_inherit_run_ids": [],
        }

    # mode == "auto": zero-cost strong-signal matching over idle candidates in same workspace
    prompt_files_low = {f.lower() for f in extract_touched_files(prompt, None, "")}
    prompt_kw_low = {k.lower() for k in extract_topic_keywords(task_title, prompt, "")}
    if not prompt_files_low and not prompt_kw_low:
        return {
            "session_id": "",
            "is_resumed": False,
            "route_reason": "new",
            "chain_id": "",
            "auto_inherit_run_ids": [],
        }

    best_same: tuple[float, float, dict[str, Any]] | None = None
    best_cross: tuple[float, float, dict[str, Any]] | None = None
    for cand in list_sessions_from_registry(workspace=workspace, limit=12):
        csid = str(cand.get("session_id") or "").strip()
        if not csid or _is_session_busy(csid):
            continue
        score, age_h = _score_session_candidate(cand, prompt_files_low, prompt_kw_low)
        cand_ag = str(cand.get("agent") or "").lower()
        if cand_ag == agent:
            if best_same is None or score > best_same[0]:
                best_same = (score, age_h, cand)
        else:
            if best_cross is None or score > best_cross[0]:
                best_cross = (score, age_h, cand)

    if best_same is not None and best_same[0] >= AUTO_RESUME_MIN_SCORE:
        _, age_h, cand = best_same
        csid = str(cand.get("session_id") or "").strip()
        c_chain = str(cand.get("chain_id") or "")
        c_rid = str(cand.get("latest_run_id") or "").strip()
        if _is_within_resume_budget(cand, age_h):
            return {
                "session_id": csid,
                "is_resumed": True,
                "route_reason": "auto_resume",
                "chain_id": c_chain,
                "auto_inherit_run_ids": [],
            }
        if c_rid:
            return {
                "session_id": "",
                "is_resumed": False,
                "route_reason": "auto_handoff",
                "chain_id": c_chain,
                "auto_inherit_run_ids": [c_rid],
            }

    caller_has_inherits = bool(_normalize_inherit_run_ids(inherit_run_ids))
    if (
        not caller_has_inherits
        and best_cross is not None
        and best_cross[0] >= 4.5
        and best_cross[1] <= AUTO_RESUME_MAX_AGE_HOURS
    ):
        _, _, cand = best_cross
        c_rid = str(cand.get("latest_run_id") or "").strip()
        c_chain = str(cand.get("chain_id") or "")
        if c_rid:
            return {
                "session_id": "",
                "is_resumed": False,
                "route_reason": "auto_handoff",
                "chain_id": c_chain,
                "auto_inherit_run_ids": [c_rid],
            }

    return {
        "session_id": "",
        "is_resumed": False,
        "route_reason": "new",
        "chain_id": "",
        "auto_inherit_run_ids": [],
    }


def _prepare_codex_params(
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
    cwd_path = _resolve_workspace(workspace)
    codex_exe = _resolve_codex_exe()
    settings = load_settings()

    cockpit_model = settings.get("codex_model", "").strip()
    caller_model = (model or "").strip()
    if caller_model == "gpt-6.1-sol" and cockpit_model in ("", "gpt-6.2-sol", "gpt-6.1-sol"):
        explicit_model = "gpt-6.1-sol"
    else:
        explicit_model = cockpit_model or caller_model or "gpt-6.2-sol"
    effective_effort = settings.get("codex_reasoning_effort", "").strip().lower() or (reasoning_effort or "").strip().lower()
    if effective_effort not in VALID_CODEX_EFFORTS:
        raise ValueError(
            f"Invalid reasoning_effort {effective_effort!r}. Expected one of: {', '.join(e for e in VALID_CODEX_EFFORTS if e)}."
        )

    fallback_model = read_codex_default_model() or (collect_codex_session_usage().get("last_model") or "codex-default")
    display_model = explicit_model or fallback_model
    eff_total, eff_idle = _resolve_timeouts(timeout, idle_timeout)

    run_id = f"codex-{uuid.uuid4().hex[:8]}"
    label = (task_title or "").strip() or prompt.strip().splitlines()[0][:64]
    sandbox_mode = "read-only" if read_only else "workspace-write"

    routing = _resolve_session_routing(
        agent="codex",
        workspace=str(cwd_path),
        prompt=prompt,
        task_title=label,
        session_id=session_id,
        session_mode=session_mode,
        inherit_run_ids=inherit_run_ids,
    )
    resume_sid = routing["session_id"]
    is_resumed = bool(routing["is_resumed"])

    merged_inherits = list(
        dict.fromkeys([*(routing.get("auto_inherit_run_ids") or []), *_normalize_inherit_run_ids(inherit_run_ids)])
    )
    handoff_block, loaded_inherit_ids = _build_inherited_memory_block(
        inherit_run_ids=merged_inherits,
        inherit_plan_memory=bool(inherit_plan_memory),
    )
    effective_prompt = _append_handoff_to_prompt(prompt, handoff_block)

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
        if explicit_model:
            cmd.extend(["-m", explicit_model])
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
        if explicit_model:
            cmd.extend(["-m", explicit_model])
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


def _get_session_lock(session_id: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[session_id] = lock
            if len(_SESSION_LOCKS) > 200:
                # Prune unlocked stale entries
                for k in list(_SESSION_LOCKS.keys())[:-100]:
                    if k != session_id and not _SESSION_LOCKS[k].locked():
                        _SESSION_LOCKS.pop(k, None)
        return lock


def _acquire_session_lock(
    session_id: str,
    run_doc: dict[str, Any],
    job: _JobHandle,
) -> tuple[threading.Lock | None, bool]:
    """Serialize concurrent calls targeting the SAME session_id to avoid corrupting session state."""
    sid = (session_id or "").strip()
    if not sid:
        return None, False
    lock = _get_session_lock(sid)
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
    return lock, False


def _normalize_inherit_run_ids(inherit_run_ids: list[str] | str | None) -> list[str]:
    if not inherit_run_ids:
        return []
    if isinstance(inherit_run_ids, str):
        raw_items = [x.strip() for x in inherit_run_ids.split(",")]
    else:
        raw_items = [str(x).strip() for x in inherit_run_ids]
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _build_inherited_memory_block(
    inherit_run_ids: list[str] | str | None,
    inherit_plan_memory: bool,
    *,
    per_run_char_limit: int = 2400,
    total_char_limit: int = 9000,
) -> tuple[str, list[str]]:
    """Build structured read-only handoff context from prior telemetry/runs/<run_id>.json records."""
    target_ids: list[str] = []
    seen: set[str] = set()

    if inherit_plan_memory:
        st = load_state()
        plan = st.get("plan")
        plan_id = plan.get("plan_id", "") if isinstance(plan, dict) else ""
        for r in st.get("runs", []):
            if r.get("status") != "done":
                continue
            if plan_id and r.get("plan_id") and r.get("plan_id") != plan_id:
                continue
            rid = str(r.get("run_id") or "").strip()
            if rid and rid not in seen:
                seen.add(rid)
                target_ids.append(rid)

    for rid in _normalize_inherit_run_ids(inherit_run_ids):
        if rid not in seen:
            seen.add(rid)
            target_ids.append(rid)

    if not target_ids:
        return "", []

    sections: list[str] = []
    loaded_ids: list[str] = []
    total_chars = 0

    for idx, rid in enumerate(target_ids, start=1):
        doc = load_run_detail(rid)
        if not doc:
            continue
        title = str(doc.get("task_title") or rid)
        agent = str(doc.get("agent") or "unknown")
        model = str(doc.get("model") or "unknown")
        final_md = str(doc.get("final_markdown") or "").strip()
        if not final_md and doc.get("error_message"):
            final_md = f"(该前序任务未成功完成：{str(doc.get('error_message'))[:300]})"
        if not final_md:
            final_md = "(无最终文本输出)"

        # Extract concise command/file clues from activities
        clues: list[str] = []
        for act in doc.get("activities") or []:
            if act.get("kind") == "command":
                ct = str(act.get("command_text") or "").strip()
                if ct:
                    clues.append(ct[:120])
            if len(clues) >= 5:
                break

        if len(final_md) > per_run_char_limit:
            final_md = final_md[:per_run_char_limit].rstrip() + "\n...(已截断，完整内容可查 get_run_memory)"

        block_lines = [
            f"### {idx}. {title} (`{rid}` · {agent} / {model})",
        ]
        if clues:
            block_lines.append("- 已执行/查阅关键线索：" + " ; ".join(f"`{c}`" for c in clues))
        block_lines.append("- 核心结论：")
        block_lines.append(final_md)
        block_text = "\n".join(block_lines)

        if total_chars + len(block_text) > total_char_limit and sections:
            remaining = max(0, total_char_limit - total_chars)
            if remaining > 240:
                sections.append(block_text[:remaining].rstrip() + "\n...(已达交接总长度上限截断)")
                loaded_ids.append(rid)
            break

        sections.append(block_text)
        loaded_ids.append(rid)
        total_chars += len(block_text)

    if not sections:
        return "", []

    header = (
        "## 前序子代理工作交接（只读参考）\n"
        "> 以下为前序子代理已完成的工作结论摘要，请直接在此基础上继续推进，避免重复读取已核实的内容。\n\n"
    )
    return header + "\n\n".join(sections), loaded_ids


def _append_handoff_to_prompt(prompt: str, handoff_block: str) -> str:
    """Append handoff memory at the END of the current turn prompt (preserves prompt cache prefix on resume)."""
    if not handoff_block:
        return prompt
    return f"{prompt.rstrip()}\n\n---\n\n{handoff_block}"


def _acquire_codex_slot_and_stagger(run_doc: dict[str, Any], job: _JobHandle) -> tuple[bool, bool]:
    """Acquire Codex concurrency semaphore (max 3, capped <=4) and enforce >=2s launch stagger.

    Returns (acquired_semaphore, was_cancelled).
    """
    global _CODEX_LAST_LAUNCH_TS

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

    # Enforce launch stagger (>=1.5-2.0s) between consecutive codex.exe spawns
    with _CODEX_LAUNCH_LOCK:
        now = time.monotonic()
        wait_s = CODEX_LAUNCH_STAGGER_SEC - (now - _CODEX_LAST_LAUNCH_TS)
        if wait_s > 0.05:
            if wait_s > 0.35:
                update_agent_progress(
                    run_doc,
                    activity=f"启动错峰等待 ({wait_s:.1f}s)…",
                )
            deadline = now + wait_s
            while time.monotonic() < deadline:
                if job.cancel_event.is_set():
                    return True, True
                time.sleep(min(0.15, max(0.01, deadline - time.monotonic())))
        _CODEX_LAST_LAUNCH_TS = time.monotonic()

    return True, False


def _execute_codex_job(cfg: dict[str, Any], run_doc: dict[str, Any], job: _JobHandle) -> str:
    run_id = cfg["run_id"]
    step_id = cfg["step_id"]
    prompt = cfg["prompt"]
    eff_total = cfg["timeout"]
    eff_idle = cfg["idle_timeout"]
    effort = cfg["effort"]

    env = _build_subprocess_env()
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
                    summary=f"Token usage: {_format_token_tag(tok)}",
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
        session_lock, cancelled_sess = _acquire_session_lock(cfg.get("session_id", ""), run_doc, job)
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

        acquired_sem, cancelled_before_start = _acquire_codex_slot_and_stagger(run_doc, job)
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
        rc, stdout_lines, stderr_lines, stop_reason = _run_streaming_process(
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
            _CODEX_SEMAPHORE.release()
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
        res = f"{_format_failure('ask_codex_gpt', rc, out_text, err_text)}\n\n{tag}"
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
            f"tokens={_format_token_tag(state_acc['tokens'])}",
        ]
    )
    if cfg.get("inherited_run_ids"):
        meta_parts.append(f"inherited={len(cfg['inherited_run_ids'])}")
    res = f"{final_answer}\n\n[{' | '.join(meta_parts)}]"
    job.ok = True
    job.result_text = res
    job.done_event.set()
    return res


def _prepare_dsh_params(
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
    cwd_path = _resolve_workspace(workspace)
    base_cmd, extra_env = _resolve_dsh_command()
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

    eff_total, eff_idle = _resolve_timeouts(timeout, idle_timeout)
    run_id = f"dsh-{uuid.uuid4().hex[:8]}"
    label = (task_title or "").strip() or prompt.strip().splitlines()[0][:64]

    routing = _resolve_session_routing(
        agent="dsh",
        workspace=str(cwd_path),
        prompt=prompt,
        task_title=label,
        session_id=session_id,
        session_mode=session_mode,
        inherit_run_ids=inherit_run_ids,
    )
    resume_sid = routing["session_id"]
    is_resumed = bool(routing["is_resumed"])

    merged_inherits = list(
        dict.fromkeys([*(routing.get("auto_inherit_run_ids") or []), *_normalize_inherit_run_ids(inherit_run_ids)])
    )
    handoff_block, loaded_inherit_ids = _build_inherited_memory_block(
        inherit_run_ids=merged_inherits,
        inherit_plan_memory=bool(inherit_plan_memory),
    )
    effective_prompt = _append_handoff_to_prompt(prompt, handoff_block)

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


def _execute_dsh_job(cfg: dict[str, Any], run_doc: dict[str, Any], job: _JobHandle) -> str:
    run_id = cfg["run_id"]
    step_id = cfg["step_id"]
    prompt = cfg["prompt"]
    eff_total = cfg["timeout"]
    eff_idle = cfg["idle_timeout"]
    tmp_patch_path: Path | None = cfg.get("tmp_patch_path")

    env = _build_subprocess_env(cfg["extra_env"])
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
                    summary=f"Token usage ({phase}): {_format_token_tag(tok)}",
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
        session_lock, cancelled_sess = _acquire_session_lock(cfg.get("session_id", ""), run_doc, job)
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
        rc, stdout_lines, stderr_lines, stop_reason = _run_streaming_process(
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
        res = _format_failure("ask_dsh", rc, out_text, err_text)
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
        f"tokens={_format_token_tag(state_acc['tokens'])}",
    ]
    if cfg.get("inherited_run_ids"):
        meta_parts.append(f"inherited={len(cfg['inherited_run_ids'])}")
    res = f"{final_answer}\n\n[{' | '.join(meta_parts)}]"
    job.ok = True
    job.result_text = res
    job.done_event.set()
    return res


@mcp.tool()
def ask_codex_gpt(
    prompt: str,
    workspace: str = ".",
    read_only: bool = True,
    timeout: int = -1,
    model: str = "",
    reasoning_effort: str = "",
    idle_timeout: int = -1,
    session_id: str = "",
    session_mode: Literal["auto", "resume", "new"] = "auto",
    inherit_run_ids: list[str] | None = None,
    inherit_plan_memory: bool = False,
    step_id: str = "",
    task_title: str = "",
) -> str:
    """Delegate a task to local Codex Desktop / CLI (GPT) via streaming `codex exec --json`.

    Follow-ups or rework on an already-inspected module/file should keep `session_mode="auto"` or
    pass the prior `session_id` (`session_mode="resume"`) to preserve Prompt Cache; only pass
    `session_mode="new"` when launching an independent parallel branch or explicitly isolating a clean session.

    Args:
        prompt: Self-contained task prompt passed via stdin.
        workspace: Working directory for Codex (defaults to current directory).
        read_only: If True, runs with `-s read-only`; otherwise `-s workspace-write`.
        timeout: Total timeout in seconds (-1 = use Cockpit default; never shortened below Cockpit floor).
        model: Optional model slug override. Pass `"gpt-6.1-sol"` ONLY when using Codex to edit/write document prose or document text content; for all other Codex tasks use `"gpt-6.2-sol"` (or leave empty to default to Cockpit's `"gpt-6.2-sol"`).
        reasoning_effort: Optional reasoning effort (low, medium, high, xhigh, max, ultra; leave empty by default to follow Subagent Cockpit — non-empty Cockpit setting locks and overrides caller arguments).
        idle_timeout: Max seconds with zero output before killing (-1 = use Cockpit default 300s; 0 = disable).
        session_id: Optional Codex thread_id UUID to continue an existing session via `codex exec resume` (preserves Prompt Cache).
        session_mode: Session routing policy: `"auto"` (default; resumes Cockpit pinned anchor or strong file/topic match in workspace), `"resume"` (force resume `session_id` or latest idle session), or `"new"` (force a fresh isolated session).
        inherit_run_ids: Optional list of prior subagent run_ids whose conclusions are appended as read-only handoff memory.
        inherit_plan_memory: If True, automatically inherit conclusions of all completed runs in the current plan.
        step_id: Optional plan step ID to link this run in Subagent Cockpit.
        task_title: Optional concise task label shown in Subagent Cockpit.
    """
    try:
        cfg = _prepare_codex_params(
            prompt=prompt,
            workspace=workspace,
            read_only=read_only,
            timeout=timeout,
            idle_timeout=idle_timeout,
            model=model,
            reasoning_effort=reasoning_effort,
            step_id=step_id,
            task_title=task_title,
            session_id=session_id,
            session_mode=session_mode,
            inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return f"[ask_codex_gpt] Setup error: {exc}"

    run_doc = start_agent_run(
        agent="codex",
        run_id=cfg["run_id"],
        model=cfg["display_model"],
        reasoning_effort=cfg["effort"],
        step_id=cfg["step_id"],
        task_title=cfg["label"],
        prompt=cfg["prompt"],
        workspace=str(cfg["cwd_path"]),
        mode=cfg["sandbox_mode"],
        session_id=cfg.get("session_id", ""),
        is_resumed=bool(cfg.get("is_resumed")),
        inherited_run_ids=cfg.get("inherited_run_ids") or [],
        route_reason=cfg.get("route_reason", ""),
        chain_id=cfg.get("chain_id", ""),
    )
    job = _register_job(cfg["run_id"], "codex", cfg["label"], session_id=cfg.get("session_id", ""))
    return _execute_codex_job(cfg, run_doc, job)


@mcp.tool()
def start_codex_gpt(
    prompt: str,
    workspace: str = ".",
    read_only: bool = True,
    timeout: int = -1,
    model: str = "",
    reasoning_effort: str = "",
    idle_timeout: int = -1,
    session_id: str = "",
    session_mode: Literal["auto", "resume", "new"] = "auto",
    inherit_run_ids: list[str] | None = None,
    inherit_plan_memory: bool = False,
    step_id: str = "",
    task_title: str = "",
) -> str:
    """Start a long-running Codex task in the background and return its run_id immediately.

    Pass `model="gpt-6.1-sol"` ONLY when using Codex to edit/write document prose or document text content;
    for all other Codex tasks use `"gpt-6.2-sol"` (or leave empty to default to Cockpit's `"gpt-6.2-sol"`).
    Pass `session_id` / `session_mode="auto"` (default) to continue matching prior sessions via
    `codex exec resume`, or `session_mode="new"` for an independent parallel/fresh session.
    Use `wait_subagent(run_ids=[...], wait_seconds=120)` to collect results.
    """
    try:
        cfg = _prepare_codex_params(
            prompt=prompt,
            workspace=workspace,
            read_only=read_only,
            timeout=timeout,
            idle_timeout=idle_timeout,
            model=model,
            reasoning_effort=reasoning_effort,
            step_id=step_id,
            task_title=task_title,
            session_id=session_id,
            session_mode=session_mode,
            inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    run_doc = start_agent_run(
        agent="codex",
        run_id=cfg["run_id"],
        model=cfg["display_model"],
        reasoning_effort=cfg["effort"],
        step_id=cfg["step_id"],
        task_title=cfg["label"],
        prompt=cfg["prompt"],
        workspace=str(cfg["cwd_path"]),
        mode=cfg["sandbox_mode"],
        session_id=cfg.get("session_id", ""),
        is_resumed=bool(cfg.get("is_resumed")),
        inherited_run_ids=cfg.get("inherited_run_ids") or [],
        route_reason=cfg.get("route_reason", ""),
        chain_id=cfg.get("chain_id", ""),
    )
    job = _register_job(cfg["run_id"], "codex", cfg["label"], session_id=cfg.get("session_id", ""))
    t = threading.Thread(target=_execute_codex_job, args=(cfg, run_doc, job), daemon=True)
    t.start()
    return json.dumps(
        {
            "ok": True,
            "run_id": cfg["run_id"],
            "agent": "codex",
            "status": "running",
            "model": cfg["display_model"],
            "reasoning_effort": cfg["effort"],
            "session_id": cfg.get("session_id", ""),
            "is_resumed": bool(cfg.get("is_resumed")),
            "route_reason": cfg.get("route_reason", ""),
            "chain_id": cfg.get("chain_id", ""),
            "inherited_run_ids": cfg.get("inherited_run_ids") or [],
            "timeout": cfg["timeout"],
            "idle_timeout": cfg["idle_timeout"],
            "task_title": cfg["label"],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def ask_dsh(
    prompt: str,
    workspace: str = ".",
    permission_mode: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only",
    session_id: str = "",
    session_mode: Literal["auto", "resume", "new"] = "auto",
    timeout: int = -1,
    model: str = "",
    provider: str = "",
    idle_timeout: int = -1,
    inherit_run_ids: list[str] | None = None,
    inherit_plan_memory: bool = False,
    step_id: str = "",
    task_title: str = "",
) -> str:
    """Delegate a task to local DeepSeek Harness (`dsh`) via streaming headless `--json`.

    Follow-ups on an existing topic should keep `session_mode="auto"` or pass `session_id`;
    use `session_mode="new"` when running an independent parallel branch or isolated session.

    Args:
        prompt: Self-contained task prompt passed via stdin.
        workspace: Working directory for dsh (defaults to current directory).
        permission_mode: One of `read-only` (default), `workspace-write`, `danger-full-access`.
        session_id: Optional persisted session ID to resume via `--session-id` (preserves Prompt Cache).
        session_mode: `"auto"` (default; matches Cockpit pin or strong file/topic anchor), `"resume"`, or `"new"`.
        timeout: Total timeout in seconds (-1 = use Cockpit default 1800s; 0 = unlimited).
        model: Optional model override (leave empty by default to follow Subagent Cockpit; non-empty Cockpit setting locks and overrides caller arguments).
        provider: Optional provider override if `model` has no `provider/` prefix (ignored when Cockpit locks `dsh_model`).
        idle_timeout: Max seconds with zero output before killing (-1 = use Cockpit default 300s; 0 = disable).
        inherit_run_ids: Optional list of prior subagent run_ids whose conclusions are appended as read-only handoff memory.
        inherit_plan_memory: If True, automatically inherit conclusions of all completed runs in the current plan.
        step_id: Optional plan step ID to link this run in Subagent Cockpit.
        task_title: Optional concise task label shown in Subagent Cockpit.
    """
    try:
        cfg = _prepare_dsh_params(
            prompt=prompt,
            workspace=workspace,
            permission_mode=permission_mode,
            session_id=session_id,
            session_mode=session_mode,
            timeout=timeout,
            idle_timeout=idle_timeout,
            model=model,
            provider=provider,
            step_id=step_id,
            task_title=task_title,
            inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return f"[ask_dsh] Setup error: {exc}"

    run_doc = start_agent_run(
        agent="dsh",
        run_id=cfg["run_id"],
        model=cfg["resolved_model"],
        step_id=cfg["step_id"],
        task_title=cfg["label"],
        prompt=cfg["prompt"],
        workspace=str(cfg["cwd_path"]),
        mode=cfg["permission_mode"],
        session_id=cfg.get("session_id", ""),
        is_resumed=bool(cfg.get("is_resumed")),
        inherited_run_ids=cfg.get("inherited_run_ids") or [],
        route_reason=cfg.get("route_reason", ""),
        chain_id=cfg.get("chain_id", ""),
    )
    job = _register_job(cfg["run_id"], "dsh", cfg["label"], session_id=cfg.get("session_id", ""))
    return _execute_dsh_job(cfg, run_doc, job)


@mcp.tool()
def start_dsh(
    prompt: str,
    workspace: str = ".",
    permission_mode: Literal["read-only", "workspace-write", "danger-full-access"] = "read-only",
    session_id: str = "",
    session_mode: Literal["auto", "resume", "new"] = "auto",
    timeout: int = -1,
    model: str = "",
    provider: str = "",
    idle_timeout: int = -1,
    inherit_run_ids: list[str] | None = None,
    inherit_plan_memory: bool = False,
    step_id: str = "",
    task_title: str = "",
) -> str:
    """Start a long-running DeepSeek Harness task in the background and return its run_id immediately."""
    try:
        cfg = _prepare_dsh_params(
            prompt=prompt,
            workspace=workspace,
            permission_mode=permission_mode,
            session_id=session_id,
            session_mode=session_mode,
            timeout=timeout,
            idle_timeout=idle_timeout,
            model=model,
            provider=provider,
            step_id=step_id,
            task_title=task_title,
            inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    run_doc = start_agent_run(
        agent="dsh",
        run_id=cfg["run_id"],
        model=cfg["resolved_model"],
        step_id=cfg["step_id"],
        task_title=cfg["label"],
        prompt=cfg["prompt"],
        workspace=str(cfg["cwd_path"]),
        mode=cfg["permission_mode"],
        session_id=cfg.get("session_id", ""),
        is_resumed=bool(cfg.get("is_resumed")),
        inherited_run_ids=cfg.get("inherited_run_ids") or [],
        route_reason=cfg.get("route_reason", ""),
        chain_id=cfg.get("chain_id", ""),
    )
    job = _register_job(cfg["run_id"], "dsh", cfg["label"], session_id=cfg.get("session_id", ""))
    t = threading.Thread(target=_execute_dsh_job, args=(cfg, run_doc, job), daemon=True)
    t.start()
    return json.dumps(
        {
            "ok": True,
            "run_id": cfg["run_id"],
            "agent": "dsh",
            "status": "running",
            "model": cfg["resolved_model"],
            "session_id": cfg.get("session_id", ""),
            "is_resumed": bool(cfg.get("is_resumed")),
            "route_reason": cfg.get("route_reason", ""),
            "chain_id": cfg.get("chain_id", ""),
            "inherited_run_ids": cfg.get("inherited_run_ids") or [],
            "timeout": cfg["timeout"],
            "idle_timeout": cfg["idle_timeout"],
            "task_title": cfg["label"],
        },
        ensure_ascii=False,
    )


def _format_recent_sessions_summary(workspace: str = "", agent: str = "", query: str = "", limit: int = 8) -> list[dict[str, Any]]:
    sessions = list_sessions_from_registry(workspace=workspace, agent=agent, query=query, limit=limit)
    out: list[dict[str, Any]] = []
    for s in sessions:
        sid = str(s.get("session_id") or "")
        out.append(
            {
                "session_id": sid,
                "chain_id": s.get("chain_id", ""),
                "latest_run_id": s.get("latest_run_id", ""),
                "agent": s.get("agent", ""),
                "model": s.get("model", ""),
                "workspace": s.get("workspace", ""),
                "task_title": s.get("task_title", ""),
                "touched_files": (s.get("touched_files") or [])[:12],
                "rolling_summary": s.get("rolling_summary", ""),
                "turn_count": int(s.get("turn_count") or 1),
                "last_active_at": s.get("last_active_at", ""),
                "is_pinned": bool(s.get("is_pinned", False)),
                "is_busy": _is_session_busy(sid),
            }
        )
    return out


@mcp.tool()
def list_active_sessions(
    workspace: str = "",
    agent: str = "",
    query: str = "",
    limit: int = 10,
) -> str:
    """List persistent subagent sessions across plans for a workspace so you can pick the right session_id to resume or inherit."""
    sessions = _format_recent_sessions_summary(workspace=workspace, agent=agent, query=query, limit=limit)
    reg = load_session_registry()
    return json.dumps(
        {
            "ok": True,
            "workspace_filter": workspace,
            "pinned_sessions": reg.get("pinned_sessions") or {"codex": "", "dsh": ""},
            "count": len(sessions),
            "sessions": sessions,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def get_run_memory(run_id: str = "", workspace: str = "", query: str = "") -> str:
    """Read-only lookup of current plan runs AND persistent cross-plan session memories (run_id, session_id, rolling_summary).

    Args:
        run_id: If provided, returns full structured memory and final_markdown of that run_id (checks both runs/ and archive/).
        workspace: Optional workspace path filter when listing persistent sessions.
        query: Optional keyword filter over session titles, touched files, and rolling summaries.
    """
    rid = (run_id or "").strip()
    if rid:
        doc = load_run_detail(rid)
        if not doc:
            return json.dumps({"ok": False, "error": f"Run {rid!r} not found."}, ensure_ascii=False)
        clues = [
            str(a.get("command_text") or "").strip()[:140]
            for a in (doc.get("activities") or [])
            if a.get("kind") == "command" and a.get("command_text")
        ][:10]
        return json.dumps(
            {
                "ok": True,
                "run_id": doc["run_id"],
                "plan_id": doc.get("plan_id", ""),
                "step_id": doc.get("step_id", ""),
                "agent": doc.get("agent"),
                "model": doc.get("model"),
                "reasoning_effort": doc.get("reasoning_effort", ""),
                "task_title": doc.get("task_title"),
                "status": doc.get("status"),
                "session_id": doc.get("session_id", ""),
                "is_resumed": bool(doc.get("is_resumed", False)),
                "route_reason": doc.get("route_reason", ""),
                "chain_id": doc.get("chain_id", ""),
                "inherited_run_ids": doc.get("inherited_run_ids") or [],
                "duration_sec": doc.get("duration_sec"),
                "usage": doc.get("usage"),
                "key_commands": clues,
                "final_markdown": doc.get("final_markdown", ""),
                "error_message": doc.get("error_message", ""),
            },
            ensure_ascii=False,
            indent=2,
        )

    st = load_state()
    plan = st.get("plan")
    items: list[dict[str, Any]] = []
    for r in st.get("runs", []):
        r_id = str(r.get("run_id") or "")
        doc = load_run_detail(r_id)
        md = str((doc or {}).get("final_markdown") or "").strip()
        summary = (md[:400].rstrip() + "…") if len(md) > 400 else md
        items.append(
            {
                "run_id": r_id,
                "step_id": r.get("step_id", ""),
                "agent": r.get("agent"),
                "model": r.get("model"),
                "reasoning_effort": r.get("reasoning_effort", ""),
                "task_title": r.get("task_title"),
                "status": r.get("status"),
                "session_id": r.get("session_id", ""),
                "is_resumed": bool(r.get("is_resumed", False)),
                "route_reason": r.get("route_reason", ""),
                "chain_id": r.get("chain_id", ""),
                "inherited_run_ids": r.get("inherited_run_ids") or [],
                "duration_sec": r.get("duration_sec"),
                "usage": r.get("usage"),
                "summary": summary,
            }
        )
    recent_sessions = _format_recent_sessions_summary(workspace=workspace, query=query, limit=10)
    return json.dumps(
        {
            "ok": True,
            "plan_id": plan.get("plan_id", "") if isinstance(plan, dict) else "",
            "plan_title": plan.get("title", "") if isinstance(plan, dict) else "",
            "runs": items,
            "recent_sessions": recent_sessions,
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def wait_subagent(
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
        with _JOBS_LOCK:
            j = _JOBS.get(rid)
            if j is not None:
                return j.done_event.is_set()
        doc = load_run_detail(rid)
        return doc is None or doc.get("status") != "running"

    while True:
        statuses = [_is_done(rid) for rid in ids]
        if (all(statuses) if not wait_for_any else any(statuses)) or time.monotonic() >= deadline:
            break
        time.sleep(0.35)

    reconcile_orphaned_runs(_live_run_ids())

    results: list[dict[str, Any]] = []
    for rid in ids:
        doc = load_run_detail(rid)
        with _JOBS_LOCK:
            job = _JOBS.get(rid)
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


def _cancel_run_internal(run_id: str) -> dict[str, Any]:
    rid = (run_id or "").strip()
    if not rid:
        return {"ok": False, "error": "run_id must not be empty."}

    killed = False
    with _JOBS_LOCK:
        job = _JOBS.get(rid)
        if job is not None and not job.done_event.is_set():
            job.cancel_event.set()
            if job.pid:
                kill_process_tree(job.pid)
            killed = True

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


@mcp.tool()
def cancel_subagent(run_id: str) -> str:
    """Stop a running Codex or DeepSeek Harness subagent by its run_id."""
    return json.dumps(_cancel_run_internal(run_id), ensure_ascii=False)


DEFAULT_RESUME_PROMPT = "继续完成刚才中断的任务，不要重复已经确认过的检查，直接接着往下做并输出最终结论。"


def _resume_run_internal(
    *,
    run_id: str,
    prompt: str = "",
    background: bool = True,
    timeout: int = -1,
    idle_timeout: int = -1,
    model: str = "",
    reasoning_effort: str = "",
) -> dict[str, Any]:
    doc = load_run_detail(run_id)
    if not doc:
        return {"ok": False, "error": f"Run {run_id!r} not found in telemetry/runs/."}

    sid = str(doc.get("session_id") or "").strip()
    if not sid:
        return {
            "ok": False,
            "error": f"Run {run_id!r} has no persisted session_id (it may have stopped before session initialization).",
        }

    agent = str(doc.get("agent") or "")
    ws = str(doc.get("workspace") or ".")
    step_id = str(doc.get("step_id") or "")
    base_title = str(doc.get("task_title") or run_id)
    title = base_title if base_title.endswith("(续)") else f"{base_title} (续)"
    follow_prompt = (prompt or "").strip() or DEFAULT_RESUME_PROMPT
    mode = str(doc.get("mode") or "read-only")

    if agent == "codex":
        read_only = mode != "workspace-write"
        eff_model = (model or "").strip()
        eff_effort = (reasoning_effort or "").strip() or str(doc.get("reasoning_effort") or "")
        if background:
            res_str = start_codex_gpt(
                prompt=follow_prompt,
                workspace=ws,
                read_only=read_only,
                timeout=timeout,
                model=eff_model,
                reasoning_effort=eff_effort,
                idle_timeout=idle_timeout,
                session_id=sid,
                session_mode="resume",
                step_id=step_id,
                task_title=title,
            )
            parsed = json.loads(res_str)
            parsed["resumed_from"] = run_id
            return parsed
        out = ask_codex_gpt(
            prompt=follow_prompt,
            workspace=ws,
            read_only=read_only,
            timeout=timeout,
            model=eff_model,
            reasoning_effort=eff_effort,
            idle_timeout=idle_timeout,
            session_id=sid,
            session_mode="resume",
            step_id=step_id,
            task_title=title,
        )
        return {"ok": True, "resumed_from": run_id, "session_id": sid, "result_text": out}

    if agent == "dsh":
        perm = mode if mode in VALID_DSH_PERMISSION_MODES else "read-only"
        if background:
            res_str = start_dsh(
                prompt=follow_prompt,
                workspace=ws,
                permission_mode=perm,  # type: ignore[arg-type]
                session_id=sid,
                session_mode="resume",
                timeout=timeout,
                model=(model or "").strip(),
                idle_timeout=idle_timeout,
                step_id=step_id,
                task_title=title,
            )
            parsed = json.loads(res_str)
            parsed["resumed_from"] = run_id
            return parsed
        out = ask_dsh(
            prompt=follow_prompt,
            workspace=ws,
            permission_mode=perm,  # type: ignore[arg-type]
            session_id=sid,
            session_mode="resume",
            timeout=timeout,
            model=(model or "").strip(),
            idle_timeout=idle_timeout,
            step_id=step_id,
            task_title=title,
        )
        return {"ok": True, "resumed_from": run_id, "session_id": sid, "result_text": out}

    return {"ok": False, "error": f"Unsupported agent {agent!r} for resume."}


@mcp.tool()
def resume_subagent(
    run_id: str,
    prompt: str = "",
    background: bool = True,
    timeout: int = -1,
    idle_timeout: int = -1,
    model: str = "",
    reasoning_effort: str = "",
) -> str:
    """Resume an interrupted, timed-out, or completed Codex/DSH run from its exact saved session_id.

    Avoids restarting from scratch by continuing the exact Codex thread (`codex exec resume`)
    or DSH session (`--session-id`). Defaults to background=True (use `wait_subagent` to collect).
    """
    res = _resume_run_internal(
        run_id=run_id,
        prompt=prompt,
        background=bool(background),
        timeout=timeout,
        idle_timeout=idle_timeout,
        model=model,
        reasoning_effort=reasoning_effort,
    )
    return json.dumps(res, ensure_ascii=False, indent=2)


@mcp.tool()
def get_subagent_settings() -> str:
    """Return current default subagent model, reasoning effort, timeout settings, and available model catalog."""
    return json.dumps(
        {"settings": load_settings(), "catalog": list_available_models()},
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
def set_subagent_settings(
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    dsh_model: str | None = None,
    default_timeout: int | None = None,
    default_idle_timeout: int | None = None,
) -> str:
    """Persist default Codex model, Codex reasoning effort, DSH model, and timeout settings."""
    try:
        updated = save_settings(
            {
                "codex_model": codex_model,
                "codex_reasoning_effort": codex_reasoning_effort,
                "dsh_model": dsh_model,
                "default_timeout": default_timeout,
                "default_idle_timeout": default_idle_timeout,
            }
        )
        return json.dumps({"ok": True, "settings": updated}, ensure_ascii=False, indent=2)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


@mcp.tool()
def plan_init(
    title: str,
    steps: list[dict[str, Any] | str],
    keep_previous_runs: bool = False,
    workspace: str = "",
) -> str:
    """Initialize the multi-step execution plan shown in Subagent Cockpit and surface prior active sessions.

    Pass `workspace` (project directory) so `recent_sessions` returns matching persisted sessions
    you can immediately resume (`session_id` / `session_mode="resume"` or `"auto"`) or inherit.
    """
    if not title or not title.strip():
        return "[plan_init] Error: title must not be empty."
    if not steps:
        return "[plan_init] Error: steps must not be empty."
    plan = init_plan(title=title, steps=steps, keep_previous_runs=bool(keep_previous_runs))
    ws_clean = (workspace or "").strip()
    recent = _format_recent_sessions_summary(workspace=ws_clean, limit=8)
    reg = load_session_registry()
    return json.dumps(
        {
            "plan_id": plan["plan_id"],
            "title": plan["title"],
            "steps": [
                {"step_id": s["step_id"], "title": s["title"], "agent": s["agent"], "status": s["status"]}
                for s in plan["steps"]
            ],
            "pinned_sessions": reg.get("pinned_sessions") or {"codex": "", "dsh": ""},
            "recent_sessions": recent,
        },
        ensure_ascii=False,
    )


@mcp.tool()
def plan_update_step(
    step_id: str,
    status: Literal["pending", "running", "done", "failed"],
    note: str = "",
    agent: str = "",
) -> str:
    """Update status, agent, or note of a step in the active Subagent Cockpit plan."""
    if status not in VALID_STEP_STATUSES:
        return f"[plan_update_step] Error: invalid status {status!r}. Expected one of {VALID_STEP_STATUSES}."
    updated = update_plan_step(step_id=step_id, status=status, note=note, agent=agent)
    if updated is None:
        return f"[plan_update_step] Error: step_id {step_id!r} not found in active plan."
    return json.dumps(updated, ensure_ascii=False)


@mcp.tool()
def get_account_usage(refresh: bool = False) -> str:
    """Return Codex & DeepSeek Harness account quota snapshot and today / 7-day / all-time token ledger."""
    snapshot = refresh_account_usage(force=bool(refresh))
    clean = {k: v for k, v in snapshot.items() if not k.startswith("_")}
    return json.dumps(clean, ensure_ascii=False, indent=2)


@mcp.tool()
def telemetry_reset() -> str:
    """Clear current Subagent Cockpit plan, runs, and event feed (preserves usage_ledger.json and settings.json)."""
    fresh = reset_panel_telemetry()
    return json.dumps(
        {"ok": True, "updated_at": fresh["updated_at"], "note": "Panel cleared; usage_ledger.json preserved."},
        ensure_ascii=False,
    )


def _load_recent_run_details(state: dict[str, Any], max_bytes: int = 500_000) -> dict[str, Any]:
    details: dict[str, Any] = {}
    used_bytes = 0
    for run in reversed(state.get("runs", [])):
        rid = str(run.get("run_id") or "")
        if not rid or rid in details:
            continue
        doc = load_run_detail(rid)
        if not doc:
            continue
        approx_size = len(json.dumps(doc, ensure_ascii=False))
        if used_bytes + approx_size > max_bytes and details:
            break
        details[rid] = doc
        used_bytes += approx_size
    return details


def _build_cockpit_payload(refresh_usage: bool = False, active_run_id: str = "") -> dict[str, Any]:
    reconcile_orphaned_runs(_live_run_ids())
    state = load_state()
    events = read_recent_events(limit=150)
    account_usage = refresh_account_usage(force=bool(refresh_usage))
    account_clean = {k: v for k, v in account_usage.items() if not k.startswith("_")}
    ledger_summary = summarize_ledger()
    run_details = _load_recent_run_details(state)
    active_run = run_details.get(active_run_id) or (load_run_detail(active_run_id) if active_run_id else None)
    reg = load_session_registry()
    return {
        "state": state,
        "events": events,
        "ledger": ledger_summary,
        "account_usage": account_clean,
        "settings": load_settings(),
        "catalog": list_available_models(),
        "run_details": run_details,
        "active_run": active_run,
        "pinned_sessions": reg.get("pinned_sessions") or {"codex": "", "dsh": ""},
    }


def _cockpit_fallback_html() -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Subagent Cockpit</title></head>"
        "<body style='font-family:system-ui,sans-serif;padding:16px;'>"
        "<h3>Subagent Cockpit UI bundle not built yet</h3>"
        "<p>Run npm run build in extension/.</p>"
        "</body></html>"
    )


@mcp.resource(
    COCKPIT_APP_URI,
    name="Subagent Cockpit",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def cockpit_app_html() -> str:
    if COCKPIT_HTML_PATH.is_file():
        return COCKPIT_HTML_PATH.read_text(encoding="utf-8", errors="replace")
    return _cockpit_fallback_html()


@mcp.tool(
    name="open_cockpit",
    title="Subagent Cockpit",
    meta=COCKPIT_PANE_META,
)
def open_cockpit() -> CallToolResult:
    """Open the live Subagent Cockpit dashboard in Antigravity's side pane or sidebar."""
    payload = _build_cockpit_payload(refresh_usage=False)
    plan = payload["state"].get("plan")
    plan_title = plan.get("title") if isinstance(plan, dict) else "No active plan"
    summary_text = (
        f"Subagent Cockpit opened. Active plan: {plan_title}. "
        f"Runs recorded: {len(payload['state'].get('runs', []))}."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=summary_text)],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_snapshot", meta=APP_ONLY_META)
def cockpit_snapshot(refresh_usage: bool = False, active_run_id: str = "") -> CallToolResult:
    """App-only polling endpoint returning live telemetry, settings, catalog, ledger, and account usage."""
    payload = _build_cockpit_payload(refresh_usage=bool(refresh_usage), active_run_id=active_run_id)
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_run_detail", meta=APP_ONLY_META)
def cockpit_run_detail(run_id: str) -> CallToolResult:
    """App-only endpoint returning full structured run detail from telemetry/runs/<run_id>.json."""
    detail = load_run_detail(run_id)
    return CallToolResult(
        content=[TextContent(type="text", text="ok" if detail else "not_found")],
        structured_content={"run": detail},
    )


@mcp.tool(name="cockpit_save_settings", meta=APP_ONLY_META)
def cockpit_save_settings(
    codex_model: str = "",
    codex_reasoning_effort: str = "",
    dsh_model: str = "",
    default_timeout: int = 1800,
    default_idle_timeout: int = 300,
) -> CallToolResult:
    """App-only endpoint saving user model/effort/timeout preferences from Subagent Cockpit UI."""
    save_settings(
        {
            "codex_model": codex_model,
            "codex_reasoning_effort": codex_reasoning_effort,
            "dsh_model": dsh_model,
            "default_timeout": default_timeout,
            "default_idle_timeout": default_idle_timeout,
        }
    )
    payload = _build_cockpit_payload(refresh_usage=False)
    return CallToolResult(
        content=[TextContent(type="text", text="saved")],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_cancel_run", meta=APP_ONLY_META)
def cockpit_cancel_run(run_id: str) -> CallToolResult:
    """App-only endpoint allowing the user to stop a running subagent from Subagent Cockpit UI."""
    _cancel_run_internal(run_id)
    payload = _build_cockpit_payload(refresh_usage=False, active_run_id=run_id)
    return CallToolResult(
        content=[TextContent(type="text", text="cancelled")],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_resume_run", meta=APP_ONLY_META)
def cockpit_resume_run(run_id: str, prompt: str = "") -> CallToolResult:
    """App-only endpoint resuming an interrupted or completed subagent session from Cockpit UI."""
    res = _resume_run_internal(run_id=run_id, prompt=prompt, background=True)
    new_rid = str(res.get("run_id") or run_id)
    payload = _build_cockpit_payload(refresh_usage=False, active_run_id=new_rid)
    payload["resumed_run_id"] = res.get("run_id")
    payload["resume_error"] = "" if res.get("ok") else str(res.get("error") or "Resume failed")
    return CallToolResult(
        content=[TextContent(type="text", text="resumed" if res.get("ok") else "error")],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_reset", meta=APP_ONLY_META)
def cockpit_reset() -> CallToolResult:
    """App-only reset endpoint clearing panel state/runs/events while preserving ledger, archive, and session registry."""
    reset_panel_telemetry()
    payload = _build_cockpit_payload(refresh_usage=False)
    return CallToolResult(
        content=[TextContent(type="text", text="reset")],
        structured_content=payload,
    )


@mcp.tool(name="cockpit_pin_session", meta=APP_ONLY_META)
def cockpit_pin_session(agent: str, session_id: str = "") -> CallToolResult:
    """App-only endpoint pinning or unpinning a target session_id as the default resume anchor for that agent."""
    pins = set_pinned_session(agent=agent, session_id=session_id)
    payload = _build_cockpit_payload(refresh_usage=False)
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps({"ok": True, "pinned_sessions": pins}, ensure_ascii=False))],
        structured_content=payload,
    )


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="local-subagents MCP Server")
    parser.add_argument(
        "--refresh-usage",
        action="store_true",
        help="Refresh telemetry/account_usage.json and exit without starting MCP stdio server.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass cooldown when used with --refresh-usage.",
    )
    args, _ = parser.parse_known_args()

    if args.refresh_usage:
        snapshot = refresh_account_usage(force=bool(args.force))
        clean = {k: v for k, v in snapshot.items() if not k.startswith("_")}
        print(json.dumps(clean, ensure_ascii=False, indent=2))
        return

    mcp.run(transport="stdio")


if __name__ == "__main__":
    _cli_main()
