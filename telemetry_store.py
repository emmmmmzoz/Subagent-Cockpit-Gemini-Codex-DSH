from __future__ import annotations

import copy
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
_ENV_TELEMETRY_DIR = os.environ.get("SUBAGENT_TELEMETRY_DIR", "").strip()
TELEMETRY_DIR = Path(_ENV_TELEMETRY_DIR).expanduser().resolve() if _ENV_TELEMETRY_DIR else BASE_DIR / "telemetry"

RUNS_DIR = TELEMETRY_DIR / "runs"
ARCHIVE_DIR = TELEMETRY_DIR / "archive"
STATE_FILE = TELEMETRY_DIR / "state.json"
EVENTS_FILE = TELEMETRY_DIR / "events.jsonl"
LEDGER_FILE = TELEMETRY_DIR / "usage_ledger.json"
ACCOUNT_USAGE_FILE = TELEMETRY_DIR / "account_usage.json"
SETTINGS_FILE = TELEMETRY_DIR / "settings.json"
SESSION_REGISTRY_FILE = TELEMETRY_DIR / "session_registry.json"

_LOCK = threading.RLock()
MAX_RUNS_IN_STATE = 60
MAX_EVENTS_RETURNED = 200
MAX_TIMELINE_IN_STATE = 200
EVENTS_MAX_BYTES = 20 * 1024 * 1024
MAX_SESSIONS_IN_REGISTRY = 150

VALID_CODEX_EFFORTS = ("", "none", "low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_CODEX_DOC_MODEL = "gpt-6.1-sol"
DEFAULT_QUOTA_STOP_5H_LEFT_PCT = 8
DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT = 1
_QUOTA_DEFAULTS = {
    "quota_stop_5h_left_pct": DEFAULT_QUOTA_STOP_5H_LEFT_PCT,
    "quota_stop_week_left_pct": DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def local_today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _ensure_dirs() -> None:
    TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)


def _archive_run_file(fp: Path) -> None:
    """Move a finished run JSON into ARCHIVE_DIR instead of deleting cross-plan memory."""
    try:
        ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        dest = ARCHIVE_DIR / fp.name
        for attempt in range(4):
            try:
                os.replace(fp, dest)
                return
            except (PermissionError, OSError):
                time.sleep(0.02 * (attempt + 1))
    except OSError:
        pass


def _safe_run_filename(run_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", run_id or "unknown")
    return RUNS_DIR / f"{safe_id}.json"


def atomic_write_json(path: Path, data: Any, retries: int = 8) -> None:
    """Windows-safe atomic JSON write (temp file + os.replace + backoff retries)."""
    _ensure_dirs()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                os.replace(tmp_path, path)
                return
            except (PermissionError, OSError) as exc:
                last_err = exc
                time.sleep(0.03 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def safe_read_json(path: Path, default: Any, retries: int = 5) -> Any:
    if not path.is_file():
        return copy.deepcopy(default)
    for attempt in range(retries):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                return copy.deepcopy(default)
            return json.loads(text)
        except (PermissionError, OSError, json.JSONDecodeError):
            time.sleep(0.02 * (attempt + 1))
    return copy.deepcopy(default)


def default_settings() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": "",
        "codex_model": "",
        "codex_doc_model": DEFAULT_CODEX_DOC_MODEL,
        "codex_reasoning_effort": "",
        "dsh_model": "",
        "default_timeout": 1800,
        "default_idle_timeout": 300,
        **_QUOTA_DEFAULTS,
    }


def clamp_quota_threshold(value: Any, default: int) -> int:
    try:
        return max(0, min(50, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def load_settings() -> dict[str, Any]:
    with _LOCK:
        raw = safe_read_json(SETTINGS_FILE, default_settings())
        base = default_settings()
        if isinstance(raw, dict):
            base["updated_at"] = str(raw.get("updated_at") or base["updated_at"])
            base["codex_model"] = str(raw.get("codex_model") or "").strip()
            if isinstance(raw.get("codex_doc_model"), str):
                base["codex_doc_model"] = raw["codex_doc_model"].strip()
            for key, default in _QUOTA_DEFAULTS.items():
                base[key] = clamp_quota_threshold(raw.get(key), default)
            eff = str(raw.get("codex_reasoning_effort") or "").strip().lower()
            base["codex_reasoning_effort"] = eff if eff in VALID_CODEX_EFFORTS else ""
            base["dsh_model"] = str(raw.get("dsh_model") or "").strip()
            try:
                t_val = int(raw.get("default_timeout", 1800))
                base["default_timeout"] = max(0, t_val)
            except (TypeError, ValueError):
                pass
            try:
                idle_val = int(raw.get("default_idle_timeout", 300))
                base["default_idle_timeout"] = max(0, idle_val)
            except (TypeError, ValueError):
                pass
        return base


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        cur = load_settings()
        if "codex_model" in patch and patch["codex_model"] is not None:
            cur["codex_model"] = str(patch["codex_model"]).strip()
        if patch.get("codex_doc_model") is not None:
            cur["codex_doc_model"] = str(patch["codex_doc_model"]).strip()
        for key in _QUOTA_DEFAULTS:
            if patch.get(key) is not None:
                cur[key] = clamp_quota_threshold(patch[key], cur[key])
        if "codex_reasoning_effort" in patch and patch["codex_reasoning_effort"] is not None:
            eff = str(patch["codex_reasoning_effort"]).strip().lower()
            if eff not in VALID_CODEX_EFFORTS:
                raise ValueError(f"Invalid codex_reasoning_effort {eff!r}. Expected one of {VALID_CODEX_EFFORTS}.")
            cur["codex_reasoning_effort"] = eff
        if "dsh_model" in patch and patch["dsh_model"] is not None:
            cur["dsh_model"] = str(patch["dsh_model"]).strip()
        if "default_timeout" in patch and patch["default_timeout"] is not None:
            t_val = int(patch["default_timeout"])
            if t_val >= 0:
                cur["default_timeout"] = t_val
        if "default_idle_timeout" in patch and patch["default_idle_timeout"] is not None:
            idle_val = int(patch["default_idle_timeout"])
            if idle_val >= 0:
                cur["default_idle_timeout"] = idle_val
        cur["updated_at"] = utc_now_iso()
        atomic_write_json(SETTINGS_FILE, cur)
        return cur


def empty_tokens() -> dict[str, int]:
    return {"input": 0, "cached": 0, "output": 0, "reasoning": 0, "total": 0}


def empty_agent_state(default_model: str = "") -> dict[str, Any]:
    return {
        "status": "idle",
        "current_model": default_model,
        "current_effort": "",
        "current_run_id": "",
        "current_step_id": "",
        "current_task_title": "",
        "last_activity": "",
        "last_updated_at": "",
        "last_run_tokens": empty_tokens(),
        "session_tokens": {**empty_tokens(), "calls": 0},
    }


def default_state() -> dict[str, Any]:
    return {
        "version": 3,
        "updated_at": "",
        "session_started_at": "",
        "plan": None,
        "agents": {
            "codex": empty_agent_state(),
            "dsh": empty_agent_state(),
        },
        "runs": [],
        "timeline": [],
    }


def default_ledger() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": utc_now_iso(),
        "daily": {},
        "totals": {
            "codex": {**empty_tokens(), "calls": 0},
            "dsh": {**empty_tokens(), "calls": 0},
        },
    }


def load_state() -> dict[str, Any]:
    with _LOCK:
        st = safe_read_json(STATE_FILE, default_state())
        if "agents" not in st or not isinstance(st["agents"], dict):
            st["agents"] = {"codex": empty_agent_state(), "dsh": empty_agent_state()}
        for k in ("codex", "dsh"):
            if k not in st["agents"]:
                st["agents"][k] = empty_agent_state()
        if "runs" not in st or not isinstance(st["runs"], list):
            st["runs"] = []
        if "timeline" not in st or not isinstance(st["timeline"], list):
            st["timeline"] = []
        return st


def save_state(state: dict[str, Any]) -> None:
    with _LOCK:
        state["updated_at"] = utc_now_iso()
        atomic_write_json(STATE_FILE, state)


def load_run_detail(run_id: str) -> dict[str, Any] | None:
    if not run_id:
        return None
    with _LOCK:
        fp = _safe_run_filename(run_id)
        if not fp.is_file():
            fp = ARCHIVE_DIR / fp.name
        if not fp.is_file():
            return None
        data = safe_read_json(fp, None)
        return data if isinstance(data, dict) else None


def save_run_detail(run_doc: dict[str, Any]) -> None:
    run_id = str(run_doc.get("run_id") or "")
    if not run_id:
        return
    with _LOCK:
        atomic_write_json(_safe_run_filename(run_id), run_doc)


def is_pid_alive(pid: int | None) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle.restype = wintypes.BOOL
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not handle:
                return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
            try:
                return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
            finally:
                kernel.CloseHandle(handle)
        except (OSError, OverflowError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False


def kill_process_tree(pid: int | None) -> bool:
    """Terminate a Windows process tree or the POSIX group led by pid."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    try:
        os.killpg(pid, signal.SIGKILL)
        return True
    except (OSError, OverflowError):
        # A PID created outside the runner may share its parent's process group.
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except (OSError, OverflowError):
            return False


def append_event(
    *,
    agent: str,
    event_type: str,
    summary: str,
    run_id: str = "",
    step_id: str = "",
    model: str = "",
    detail: str = "",
    token_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec = {
        "ts": utc_now_iso(),
        "run_id": run_id,
        "step_id": step_id,
        "agent": agent,
        "model": model,
        "event_type": event_type,
        "summary": summary[:500],
        "detail": detail[:4000] if detail else "",
        "token_usage": token_usage,
    }
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _LOCK:
        _ensure_dirs()
        try:
            if EVENTS_FILE.is_file() and EVENTS_FILE.stat().st_size >= EVENTS_MAX_BYTES:
                rotated = TELEMETRY_DIR / f"events-{datetime.now().strftime('%Y%m%d-%H%M%S')}.jsonl"
                os.replace(EVENTS_FILE, rotated)
        except OSError:
            pass
        for attempt in range(6):
            try:
                with open(EVENTS_FILE, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
                    fh.flush()
                break
            except (PermissionError, OSError):
                time.sleep(0.02 * (attempt + 1))
    return rec


def read_recent_events(limit: int = MAX_EVENTS_RETURNED) -> list[dict[str, Any]]:
    with _LOCK:
        if not EVENTS_FILE.is_file():
            return []
        try:
            lines = EVENTS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
    out: list[dict[str, Any]] = []
    for raw in lines[-limit:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def _append_timeline(state: dict[str, Any], entry: dict[str, Any]) -> None:
    tl = state.setdefault("timeline", [])
    tl.append(entry)
    if len(tl) > MAX_TIMELINE_IN_STATE:
        state["timeline"] = tl[-MAX_TIMELINE_IN_STATE:]


def init_plan(title: str, steps: list[dict[str, Any] | str], keep_previous_runs: bool = False) -> dict[str, Any]:
    now = utc_now_iso()
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(steps, start=1):
        if isinstance(item, str):
            step_title = item.strip()
            step_agent = "antigravity"
            step_id = f"step-{idx}"
        elif isinstance(item, dict):
            step_title = str(item.get("title") or item.get("name") or f"Step {idx}").strip()
            step_agent = str(item.get("agent") or "antigravity").strip().lower()
            step_id = str(item.get("step_id") or f"step-{idx}").strip()
        else:
            step_title = str(item).strip()
            step_agent = "antigravity"
            step_id = f"step-{idx}"
        normalized.append(
            {
                "step_id": step_id,
                "index": idx,
                "title": step_title,
                "agent": step_agent,
                "status": "pending",
                "note": "",
                "started_at": None,
                "finished_at": None,
                "duration_ms": None,
            }
        )

    plan = {
        "plan_id": plan_id,
        "title": title.strip(),
        "created_at": now,
        "updated_at": now,
        "steps": normalized,
    }
    with _LOCK:
        state = load_state()
        state["plan"] = plan
        if not keep_previous_runs:
            # Start a clean timeline for the new plan; preserve any still-running runs and usage_ledger.json
            active_runs = [r for r in state.get("runs", []) if r.get("status") == "running"]
            active_ids = {r.get("run_id") for r in active_runs}
            state["runs"] = active_runs
            state["timeline"] = [t for t in state.get("timeline", []) if t.get("run_id") in active_ids]
            if RUNS_DIR.is_dir():
                for fp in RUNS_DIR.glob("*.json"):
                    if fp.stem not in active_ids:
                        _archive_run_file(fp)
        save_state(state)
    append_event(
        agent="antigravity",
        event_type="plan_init",
        summary=f"Plan initialized: {plan['title']} ({len(normalized)} steps)",
        detail=json.dumps(
            [{"step_id": s["step_id"], "title": s["title"], "agent": s["agent"]} for s in normalized],
            ensure_ascii=False,
        ),
    )
    return plan


def update_plan_step(step_id: str, status: str, note: str = "", agent: str = "") -> dict[str, Any] | None:
    now = utc_now_iso()
    with _LOCK:
        state = load_state()
        plan = state.get("plan")
        if not isinstance(plan, dict):
            return None
        target = None
        for step in plan.get("steps", []):
            if step.get("step_id") == step_id:
                target = step
                break
        if target is None:
            return None

        target["status"] = status
        if note:
            target["note"] = note
        if agent:
            target["agent"] = agent.strip().lower()

        if status == "running":
            if not target.get("started_at"):
                target["started_at"] = now
            target["finished_at"] = None
            target["duration_ms"] = None
        elif status in ("done", "failed"):
            if not target.get("started_at"):
                target["started_at"] = now
            target["finished_at"] = now
            try:
                t0 = datetime.fromisoformat(target["started_at"].replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(now.replace("Z", "+00:00"))
                target["duration_ms"] = max(0, int((t1 - t0).total_seconds() * 1000))
            except Exception:
                target["duration_ms"] = None

        plan["updated_at"] = now
        save_state(state)

    append_event(
        agent=target.get("agent") or "antigravity",
        event_type="plan_step",
        step_id=step_id,
        summary=f"[{step_id}] {target.get('title', '')} -> {status}" + (f" ({note})" if note else ""),
    )
    return target


def _run_summary_from_doc(doc: dict[str, Any]) -> dict[str, Any]:
    acts = doc.get("activities") or []
    cmd_count = sum(1 for a in acts if a.get("kind") == "command")
    fail_cmd_count = sum(
        1 for a in acts if a.get("kind") == "command" and a.get("exit_code") not in (None, 0)
    )
    return {
        "run_id": doc["run_id"],
        "plan_id": doc.get("plan_id", ""),
        "step_id": doc.get("step_id", ""),
        "agent": doc["agent"],
        "model": doc.get("model", ""),
        "reasoning_effort": doc.get("reasoning_effort", ""),
        "task_title": doc.get("task_title", ""),
        "status": doc.get("status", "running"),
        "pid": doc.get("pid"),
        "started_at": doc.get("started_at"),
        "ended_at": doc.get("ended_at"),
        "duration_sec": doc.get("duration_sec"),
        "duration_ms": doc.get("duration_ms"),
        "usage": copy.deepcopy(doc.get("usage") or empty_tokens()),
        "tokens": copy.deepcopy(doc.get("usage") or empty_tokens()),
        "session_id": doc.get("session_id", ""),
        "is_resumed": bool(doc.get("is_resumed", False)),
        "inherited_run_ids": list(doc.get("inherited_run_ids") or []),
        "route_reason": doc.get("route_reason", ""),
        "chain_id": doc.get("chain_id", ""),
        "activity_count": len(acts),
        "command_count": cmd_count,
        "failed_command_count": fail_cmd_count,
        "has_final_markdown": bool((doc.get("final_markdown") or "").strip()),
        "last_activity": doc.get("last_activity", ""),
    }


def _upsert_run_index(state: dict[str, Any], doc: dict[str, Any]) -> None:
    summary = _run_summary_from_doc(doc)
    runs = state.setdefault("runs", [])
    for idx, existing in enumerate(runs):
        if existing.get("run_id") == doc["run_id"]:
            runs[idx] = summary
            return
    runs.append(summary)
    if len(runs) > MAX_RUNS_IN_STATE:
        state["runs"] = runs[-MAX_RUNS_IN_STATE:]


def start_agent_run(
    *,
    agent: str,
    run_id: str,
    model: str,
    step_id: str,
    task_title: str,
    prompt: str,
    workspace: str = "",
    mode: str = "read-only",
    reasoning_effort: str = "",
    session_id: str = "",
    is_resumed: bool = False,
    inherited_run_ids: list[str] | None = None,
    route_reason: str = "",
    chain_id: str = "",
) -> dict[str, Any]:
    now = utc_now_iso()
    clean_title = (task_title or "").strip() or (prompt.strip().splitlines()[0][:64] if prompt.strip() else run_id)
    inh_list = [str(x).strip() for x in (inherited_run_ids or []) if str(x).strip()]
    with _LOCK:
        state = load_state()
        plan = state.get("plan")
        plan_id = plan.get("plan_id", "") if isinstance(plan, dict) else ""

        run_doc: dict[str, Any] = {
            "run_id": run_id,
            "plan_id": plan_id,
            "step_id": step_id,
            "agent": agent,
            "task_title": clean_title,
            "model": model or "",
            "reasoning_effort": reasoning_effort or "",
            "status": "running",
            "pid": None,
            "started_at": now,
            "ended_at": None,
            "duration_sec": None,
            "duration_ms": None,
            "session_id": session_id or "",
            "is_resumed": bool(is_resumed),
            "inherited_run_ids": inh_list,
            "route_reason": (route_reason or "").strip(),
            "chain_id": (chain_id or "").strip(),
            "workspace": workspace,
            "mode": mode,
            "last_activity": "开始工作",
            "usage": empty_tokens(),
            "prompt": prompt,
            "final_markdown": "",
            "error_message": "",
            "activities": [],
        }

        ag = state["agents"].setdefault(agent, empty_agent_state(model))
        ag["status"] = "running"
        ag["current_model"] = model or ag.get("current_model", "")
        ag["current_effort"] = reasoning_effort or ""
        ag["current_run_id"] = run_id
        ag["current_step_id"] = step_id
        ag["current_task_title"] = clean_title
        ag["last_activity"] = "开始工作"
        ag["last_updated_at"] = now
        ag["last_run_tokens"] = empty_tokens()

        _upsert_run_index(state, run_doc)
        _append_timeline(
            state,
            {
                "id": f"tl-{uuid.uuid4().hex[:8]}",
                "ts": now,
                "kind": "run_started",
                "run_id": run_id,
                "plan_id": plan_id,
                "step_id": step_id,
                "agent": agent,
                "task_title": clean_title,
                "text": f"{clean_title} 开始工作",
            },
        )
        _append_timeline(
            state,
            {
                "id": f"tl-{uuid.uuid4().hex[:8]}",
                "ts": now,
                "kind": "message_sent",
                "run_id": run_id,
                "plan_id": plan_id,
                "step_id": step_id,
                "agent": agent,
                "task_title": clean_title,
                "text": f"已向 {clean_title} 发送消息",
            },
        )

        save_run_detail(run_doc)
        save_state(state)
        return run_doc


def set_run_pid(run_doc: dict[str, Any], pid: int) -> None:
    with _LOCK:
        run_doc["pid"] = pid
        save_run_detail(run_doc)
        state = load_state()
        _upsert_run_index(state, run_doc)
        save_state(state)


def upsert_run_activity(
    run_doc: dict[str, Any],
    *,
    activity: dict[str, Any],
    activity_label: str = "",
    model: str = "",
    tokens: dict[str, int] | None = None,
    session_id: str = "",
) -> None:
    """Insert or update a structured activity in run_doc and atomically sync run + state JSON."""
    now = utc_now_iso()
    with _LOCK:
        if model:
            run_doc["model"] = model
        if session_id:
            run_doc["session_id"] = session_id
        if tokens is not None:
            run_doc["usage"] = copy.deepcopy(tokens)
        if activity_label:
            run_doc["last_activity"] = activity_label[:240]

        act_id = activity.get("id")
        acts = run_doc.setdefault("activities", [])
        replaced = False
        if act_id:
            for idx, existing in enumerate(acts):
                if existing.get("id") == act_id:
                    merged = {**existing, **{k: v for k, v in activity.items() if v is not None}}
                    acts[idx] = merged
                    replaced = True
                    break
        if not replaced:
            if not activity.get("id"):
                activity["id"] = f"act-{len(acts) + 1}"
            if not activity.get("ts"):
                activity["ts"] = now
            acts.append(activity)

        save_run_detail(run_doc)

        state = load_state()
        ag = state["agents"].setdefault(run_doc["agent"], empty_agent_state(run_doc.get("model", "")))
        if run_doc.get("model"):
            ag["current_model"] = run_doc["model"]
        if activity_label:
            ag["last_activity"] = activity_label[:240]
        ag["last_updated_at"] = now
        if tokens is not None:
            ag["last_run_tokens"] = copy.deepcopy(tokens)
        _upsert_run_index(state, run_doc)
        save_state(state)


def update_agent_progress(
    run_doc: dict[str, Any],
    *,
    activity: str = "",
    model: str = "",
    tokens: dict[str, int] | None = None,
    session_id: str = "",
) -> None:
    now = utc_now_iso()
    with _LOCK:
        if model:
            run_doc["model"] = model
        if session_id:
            run_doc["session_id"] = session_id
        if tokens is not None:
            run_doc["usage"] = copy.deepcopy(tokens)
        if activity:
            run_doc["last_activity"] = activity[:240]
        save_run_detail(run_doc)

        state = load_state()
        ag = state["agents"].setdefault(run_doc["agent"], empty_agent_state(run_doc.get("model", "")))
        if run_doc.get("model"):
            ag["current_model"] = run_doc["model"]
        if activity:
            ag["last_activity"] = activity[:240]
        ag["last_updated_at"] = now
        if tokens is not None:
            ag["last_run_tokens"] = copy.deepcopy(tokens)
        _upsert_run_index(state, run_doc)
        save_state(state)


def finish_agent_run(
    run_doc: dict[str, Any],
    *,
    ok: bool,
    model: str,
    tokens: dict[str, int],
    duration_ms: int,
    final_markdown: str = "",
    error_message: str = "",
    session_id: str = "",
    activity: str = "",
    status_override: str = "",
) -> None:
    now = utc_now_iso()
    duration_sec = round(duration_ms / 1000.0, 2)
    final_status = status_override or ("done" if ok else "failed")
    with _LOCK:
        run_doc["status"] = final_status
        if model:
            run_doc["model"] = model
        if session_id:
            run_doc["session_id"] = session_id
        run_doc["ended_at"] = now
        run_doc["duration_ms"] = duration_ms
        run_doc["duration_sec"] = duration_sec
        run_doc["usage"] = copy.deepcopy(tokens)
        run_doc["final_markdown"] = final_markdown
        run_doc["error_message"] = error_message
        run_doc["last_activity"] = activity or ("已完成" if ok else "执行失败")

        for act in run_doc.get("activities", []):
            if act.get("status") == "running":
                act["status"] = "done" if ok else "failed"

        if ok and final_markdown.strip():
            run_doc.setdefault("activities", []).append(
                {
                    "id": f"act-reply-{len(run_doc.get('activities', [])) + 1}",
                    "kind": "message",
                    "ts": now,
                    "status": "done",
                    "title": "已向父代理发送消息",
                    "command_text": "",
                    "tool_name": "",
                    "exit_code": None,
                    "output_preview": final_markdown.strip()[:280],
                    "detail": "",
                }
            )

        save_run_detail(run_doc)

        state = load_state()
        _upsert_run_index(state, run_doc)

        agent = run_doc["agent"]
        ag = state["agents"].setdefault(agent, empty_agent_state(run_doc.get("model", "")))
        still_running = any(
            r.get("agent") == agent and r.get("status") == "running" and r.get("run_id") != run_doc["run_id"]
            for r in state.get("runs", [])
        )
        ag["status"] = "running" if still_running else ("idle" if ok else "error")
        if run_doc.get("model"):
            ag["current_model"] = run_doc["model"]
        ag["last_activity"] = activity or ("已完成" if ok else "执行失败")
        ag["last_updated_at"] = now
        ag["last_run_tokens"] = copy.deepcopy(tokens)

        sess_tok = ag.setdefault("session_tokens", {**empty_tokens(), "calls": 0})
        sess_tok["calls"] = int(sess_tok.get("calls", 0)) + 1
        for k in ("input", "cached", "output", "reasoning", "total"):
            sess_tok[k] = int(sess_tok.get(k, 0)) + int(tokens.get(k, 0))

        tl_label = "已完成" if ok else ("已手动停止" if final_status == "cancelled" else "执行失败")
        _append_timeline(
            state,
            {
                "id": f"tl-{uuid.uuid4().hex[:8]}",
                "ts": now,
                "kind": "run_completed" if ok else "run_failed",
                "run_id": run_doc["run_id"],
                "plan_id": run_doc.get("plan_id", ""),
                "step_id": run_doc.get("step_id", ""),
                "agent": agent,
                "task_title": run_doc.get("task_title", ""),
                "duration_sec": duration_sec,
                "total_tokens": int(tokens.get("total", 0)),
                "text": f"{run_doc.get('task_title', '')} {tl_label}",
            },
        )
        save_state(state)

    if any(int(tokens.get(k, 0)) > 0 for k in ("input", "output", "total")):
        record_ledger_usage(agent=run_doc["agent"], model=run_doc.get("model") or "unknown", tokens=tokens)
    if (run_doc.get("session_id") or "").strip():
        try:
            upsert_session_registry_from_run(run_doc)
        except Exception:
            pass


def reconcile_orphaned_runs(live_run_ids: set[str]) -> bool:
    """Detect any runs stuck in 'running' whose OS process has already exited."""
    changed = False
    now = utc_now_iso()
    with _LOCK:
        state = load_state()
        for r in state.get("runs", []):
            if r.get("status") != "running":
                continue
            rid = str(r.get("run_id") or "")
            if rid in live_run_ids:
                continue
            pid = r.get("pid")
            if pid and is_pid_alive(pid):
                continue
            # Also ignore brand-new runs (<5s old) whose PID may not be written yet
            try:
                started = datetime.fromisoformat(str(r.get("started_at") or "").replace("Z", "+00:00"))
                if (datetime.now(timezone.utc) - started).total_seconds() < 8:
                    continue
            except Exception:
                pass

            doc = load_run_detail(rid)
            if doc and doc.get("status") == "running":
                doc["status"] = "failed"
                doc["ended_at"] = now
                doc["error_message"] = doc.get("error_message") or "子代理进程已退出或宿主已中断该次调用。"
                doc["last_activity"] = "已中断"
                save_run_detail(doc)
                _upsert_run_index(state, doc)
            else:
                r["status"] = "failed"
                r["ended_at"] = now
            _append_timeline(
                state,
                {
                    "id": f"tl-{uuid.uuid4().hex[:8]}",
                    "ts": now,
                    "kind": "run_failed",
                    "run_id": rid,
                    "plan_id": r.get("plan_id", ""),
                    "step_id": r.get("step_id", ""),
                    "agent": r.get("agent", "codex"),
                    "task_title": r.get("task_title", rid),
                    "text": f"{r.get('task_title', rid)} 已中断",
                },
            )
            changed = True

        if changed:
            for ag_key in ("codex", "dsh"):
                any_live = any(
                    r.get("agent") == ag_key and r.get("status") == "running"
                    for r in state.get("runs", [])
                )
                if not any_live and state["agents"].get(ag_key, {}).get("status") == "running":
                    state["agents"][ag_key]["status"] = "idle"
            save_state(state)
    return changed


def load_ledger() -> dict[str, Any]:
    with _LOCK:
        ledger = safe_read_json(LEDGER_FILE, default_ledger())
        if "daily" not in ledger or not isinstance(ledger["daily"], dict):
            ledger["daily"] = {}
        if "totals" not in ledger or not isinstance(ledger["totals"], dict):
            ledger["totals"] = {
                "codex": {**empty_tokens(), "calls": 0},
                "dsh": {**empty_tokens(), "calls": 0},
            }
        return ledger


def _add_bucket(bucket: dict[str, Any], tokens: dict[str, int]) -> None:
    bucket["calls"] = int(bucket.get("calls", 0)) + 1
    for k in ("input", "cached", "output", "reasoning", "total"):
        bucket[k] = int(bucket.get(k, 0)) + int(tokens.get(k, 0))


def record_ledger_usage(*, agent: str, model: str, tokens: dict[str, int]) -> dict[str, Any]:
    day = local_today_str()
    with _LOCK:
        ledger = load_ledger()
        day_entry = ledger["daily"].setdefault(day, {})
        ag_day = day_entry.setdefault(agent, {**empty_tokens(), "calls": 0, "by_model": {}})
        _add_bucket(ag_day, tokens)

        by_model = ag_day.setdefault("by_model", {})
        mod_entry = by_model.setdefault(model or "unknown", {**empty_tokens(), "calls": 0})
        _add_bucket(mod_entry, tokens)

        tot_entry = ledger["totals"].setdefault(agent, {**empty_tokens(), "calls": 0})
        _add_bucket(tot_entry, tokens)

        ledger["updated_at"] = utc_now_iso()
        atomic_write_json(LEDGER_FILE, ledger)
        return ledger


def summarize_ledger(ledger: dict[str, Any] | None = None) -> dict[str, Any]:
    if ledger is None:
        ledger = load_ledger()
    today_dt = datetime.now().date()
    today_key = today_dt.strftime("%Y-%m-%d")
    last_7_keys = {(today_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)}

    summary: dict[str, Any] = {}
    for agent in ("codex", "dsh"):
        today_bucket = {**empty_tokens(), "calls": 0}
        week_bucket = {**empty_tokens(), "calls": 0}
        models_seen: dict[str, dict[str, int]] = {}

        for day_str, day_data in ledger.get("daily", {}).items():
            ag_data = day_data.get(agent)
            if not isinstance(ag_data, dict):
                continue
            if day_str == today_key:
                for k in ("calls", "input", "cached", "output", "reasoning", "total"):
                    today_bucket[k] += int(ag_data.get(k, 0))
            if day_str in last_7_keys:
                for k in ("calls", "input", "cached", "output", "reasoning", "total"):
                    week_bucket[k] += int(ag_data.get(k, 0))
                for m_name, m_stats in ag_data.get("by_model", {}).items():
                    mb = models_seen.setdefault(m_name, {**empty_tokens(), "calls": 0})
                    for k in ("calls", "input", "cached", "output", "reasoning", "total"):
                        mb[k] += int(m_stats.get(k, 0))

        all_time_raw = ledger.get("totals", {}).get(agent, {})
        all_time_bucket = {
            k: int(all_time_raw.get(k, 0))
            for k in ("calls", "input", "cached", "output", "reasoning", "total")
        }
        summary[agent] = {
            "today": today_bucket,
            "last_7_days": week_bucket,
            "all_time": all_time_bucket,
            "models_last_7_days": models_seen,
        }
    return summary


def reset_panel_telemetry() -> dict[str, Any]:
    """Clear current plan, runs, timeline, and live events while preserving ledger, settings, archive, and session registry."""
    with _LOCK:
        _ensure_dirs()
        fresh = default_state()
        now = utc_now_iso()
        fresh["updated_at"] = now
        fresh["session_started_at"] = now
        atomic_write_json(STATE_FILE, fresh)

        if RUNS_DIR.is_dir():
            for fp in RUNS_DIR.glob("*.json"):
                _archive_run_file(fp)

        tmp_events = EVENTS_FILE.with_name(f".events.{os.getpid()}.tmp")
        try:
            tmp_events.write_text("", encoding="utf-8")
            for attempt in range(6):
                try:
                    os.replace(tmp_events, EVENTS_FILE)
                    break
                except (PermissionError, OSError):
                    time.sleep(0.03 * (attempt + 1))
        finally:
            if tmp_events.exists():
                try:
                    tmp_events.unlink()
                except OSError:
                    pass
        return fresh


_FILE_EXT_RE = re.compile(
    r"(?:[A-Za-z]:)?[A-Za-z0-9_./\\\-\u4e00-\u9fff]*[A-Za-z0-9_\-\u4e00-\u9fff]\."
    r"(?:py|ts|tsx|js|jsx|m|slx|sldd|docx|xlsx|vsdx|md|json|yml|yaml|c|h|cpp|hpp|arxml|csv|html|css|toml|ps1|mldatx|pdf)\b",
    re.IGNORECASE,
)
_SECTION_NUM_RE = re.compile(r"\b\d+(?:\.\d+){1,3}\b")
_ZH_SECTION_RE = re.compile(r"第\s*[一二三四五六七八九十\d]+\s*[章节条]")
_FIG_TABLE_RE = re.compile(r"(?:Fig|Figure|Table|图|表)\s*\d+(?:[-.]\d+)*", re.IGNORECASE)
_CODE_SYM_RE = re.compile(r"\b(?:SWC_[A-Za-z0-9_]+|_[A-Za-z][A-Za-z0-9_]{2,}|[A-Za-z][A-Za-z0-9]{1,20}_[A-Za-z0-9_]{2,})\b")
_CAMEL_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]+)+\b")
_META_TAIL_RE = re.compile(r"\n*\[agent=[^\[\]]+\]\s*$")
_STOP_KEYWORDS = frozenset({"read-only", "workspace-write", "utf-8", "true", "false", "none", "null"})


def normalize_workspace_key(workspace: str) -> str:
    raw = (workspace or "").strip()
    if not raw:
        return ""
    try:
        p = Path(os.path.expandvars(raw)).expanduser()
        if p.exists():
            raw = str(p.resolve())
        elif p.is_absolute():
            raw = str(p)
    except Exception:
        pass
    norm = raw.replace("\\", "/").rstrip("/")
    if sys.platform == "win32":
        norm = norm.lower()
    return norm


def _workspace_relation(ws_a: str, ws_b: str) -> int:
    """Return 2 for exact match, 1 for parent/child containment, 0 for unrelated."""
    if not ws_a or not ws_b:
        return 0
    if ws_a == ws_b:
        return 2
    if ws_a.startswith(ws_b + "/") or ws_b.startswith(ws_a + "/"):
        return 1
    return 0


def extract_touched_files(
    prompt: str,
    activities: list[dict[str, Any]] | None = None,
    final_markdown: str = "",
) -> list[str]:
    """Extract normalized touched/mentioned file basenames zero-cost from prompt, activities, and reply."""
    chunks: list[str] = [prompt or ""]
    for act in activities or []:
        if not isinstance(act, dict):
            continue
        for key in ("command_text", "detail", "output_preview", "title"):
            val = str(act.get(key) or "")
            if val:
                chunks.append(val[:1000])
    if final_markdown:
        chunks.append(final_markdown[:4000])

    seen: set[str] = set()
    out: list[str] = []
    for text in chunks:
        for m in _FILE_EXT_RE.finditer(text):
            token = m.group(0).strip().strip("`'\"()[]<>.,;:")
            base = token.replace("\\", "/").rsplit("/", 1)[-1]
            if not base or len(base) < 3:
                continue
            low = base.lower()
            if low.startswith("tmp") and low.endswith(".yml"):
                continue
            if low not in seen:
                seen.add(low)
                out.append(base)
                if len(out) >= 30:
                    return out
    return out


def extract_topic_keywords(task_title: str, prompt: str, final_markdown: str = "") -> list[str]:
    """Extract strong anchor keywords (section IDs, figure/table numbers, symbols, title tokens)."""
    head_prompt = (prompt or "")[:2000]
    head_md = (final_markdown or "")[:2000]
    combined = f"{task_title or ''}\n{head_prompt}\n{head_md}"

    seen: set[str] = set()
    out: list[str] = []

    def _add(tok: str) -> None:
        t = tok.strip().strip("`'\"()[]<>.,;:")
        if len(t) < 2 or len(t) > 48:
            return
        low = t.lower()
        if low in _STOP_KEYWORDS or low in seen:
            return
        seen.add(low)
        out.append(t)

    for rx in (_SECTION_NUM_RE, _ZH_SECTION_RE, _FIG_TABLE_RE, _CODE_SYM_RE, _CAMEL_RE):
        for m in rx.finditer(combined):
            _add(m.group(0))
            if len(out) >= 40:
                return out

    # Also capture concise backticked identifiers or alphanumeric terms in task_title
    for m in re.finditer(r"`([^`\n]{2,40})`", f"{task_title or ''}\n{head_prompt}"):
        candidate = m.group(1).strip()
        if " " not in candidate and "/" not in candidate and "\\" not in candidate:
            _add(candidate)
            if len(out) >= 40:
                return out

    for m in re.finditer(r"[\u4e00-\u9fff]{2,8}|[A-Za-z][A-Za-z0-9_-]{2,24}", task_title or ""):
        _add(m.group(0))
        if len(out) >= 40:
            break
    return out


def build_rolling_summary(
    task_title: str,
    final_markdown: str,
    error_message: str = "",
    prev_summary: str = "",
) -> str:
    """Build a deterministic <= 260 char rolling summary without calling any LLM."""
    title = (task_title or "").strip()
    body = _META_TAIL_RE.sub("", (final_markdown or "").strip())
    if not body and error_message:
        body = f"未完成：{error_message.strip()}"

    substantive: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```") or line.startswith("---"):
            continue
        # Skip boilerplate section headings from prompt compliance reports
        low = line.lower().lstrip("#* ").strip()
        if low in ("files read", "files inspected", "verification basis", "已读文件", "验证依据"):
            continue
        cleaned = re.sub(r"^[#>*\-\d.\s]+", "", line).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if cleaned:
            substantive.append(cleaned)
        if len(" ".join(substantive)) >= 210:
            break

    snippet = "；".join(substantive)[:210].strip()
    if title and snippet:
        combined = f"{title}：{snippet}"
    else:
        combined = title or snippet or prev_summary or ""
    if len(combined) > 260:
        combined = combined[:257].rstrip() + "…"
    return combined


def default_session_registry() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": utc_now_iso(),
        "pinned_sessions": {"codex": "", "dsh": ""},
        "sessions": {},
    }


def load_session_registry() -> dict[str, Any]:
    with _LOCK:
        reg = safe_read_json(SESSION_REGISTRY_FILE, default_session_registry())
        if not isinstance(reg, dict):
            return default_session_registry()
        if not isinstance(reg.get("pinned_sessions"), dict):
            reg["pinned_sessions"] = {"codex": "", "dsh": ""}
        for k in ("codex", "dsh"):
            reg["pinned_sessions"].setdefault(k, "")
        if not isinstance(reg.get("sessions"), dict):
            reg["sessions"] = {}
        return reg


def save_session_registry(reg: dict[str, Any]) -> None:
    with _LOCK:
        reg["updated_at"] = utc_now_iso()
        atomic_write_json(SESSION_REGISTRY_FILE, reg)


def _merge_capped_list(existing: list[str], incoming: list[str], cap: int) -> list[str]:
    seen = {x.lower() for x in existing}
    merged = list(existing)
    for item in incoming:
        if item and item.lower() not in seen:
            seen.add(item.lower())
            merged.append(item)
    return merged[-cap:] if len(merged) > cap else merged


def upsert_session_registry_from_run(run_doc: dict[str, Any]) -> dict[str, Any] | None:
    """Persist or update session metadata in session_registry.json when a run finishes."""
    sid = str(run_doc.get("session_id") or "").strip()
    if not sid:
        return None
    now = utc_now_iso()
    agent = str(run_doc.get("agent") or "").strip().lower() or "codex"
    workspace = str(run_doc.get("workspace") or "").strip()
    ws_key = normalize_workspace_key(workspace)
    rid = str(run_doc.get("run_id") or "").strip()
    title = str(run_doc.get("task_title") or "").strip()
    final_md = str(run_doc.get("final_markdown") or "")
    err_msg = str(run_doc.get("error_message") or "")
    prompt = str(run_doc.get("prompt") or "")
    acts = run_doc.get("activities") or []

    touched = extract_touched_files(prompt, acts, final_md)
    keywords = extract_topic_keywords(title, prompt, final_md)

    with _LOCK:
        reg = load_session_registry()
        sessions = reg.setdefault("sessions", {})
        prev = sessions.get(sid) if isinstance(sessions.get(sid), dict) else {}

        chain_id = str(run_doc.get("chain_id") or prev.get("chain_id") or f"chain-{uuid.uuid4().hex[:8]}").strip()
        summary = build_rolling_summary(title, final_md, err_msg, str(prev.get("rolling_summary") or ""))

        prev_tok = prev.get("cumulative_tokens") if isinstance(prev.get("cumulative_tokens"), dict) else empty_tokens()
        run_tok = run_doc.get("usage") if isinstance(run_doc.get("usage"), dict) else empty_tokens()
        cum_tok = {
            k: int(prev_tok.get(k, 0)) + int(run_tok.get(k, 0))
            for k in ("input", "cached", "output", "reasoning", "total")
        }

        prev_runs = [str(x) for x in (prev.get("run_ids") or []) if str(x)]
        if rid and rid not in prev_runs:
            prev_runs.append(rid)
        if len(prev_runs) > 20:
            prev_runs = prev_runs[-20:]

        entry = {
            "session_id": sid,
            "chain_id": chain_id,
            "agent": agent,
            "workspace": workspace or str(prev.get("workspace") or ""),
            "workspace_key": ws_key or str(prev.get("workspace_key") or ""),
            "latest_run_id": rid or str(prev.get("latest_run_id") or ""),
            "run_ids": prev_runs,
            "model": str(run_doc.get("model") or prev.get("model") or ""),
            "reasoning_effort": str(run_doc.get("reasoning_effort") or prev.get("reasoning_effort") or ""),
            "task_title": title or str(prev.get("task_title") or ""),
            "touched_files": _merge_capped_list(list(prev.get("touched_files") or []), touched, 35),
            "topic_keywords": _merge_capped_list(list(prev.get("topic_keywords") or []), keywords, 45),
            "rolling_summary": summary,
            "turn_count": int(prev.get("turn_count", 0)) + 1,
            "cumulative_tokens": cum_tok,
            "created_at": str(prev.get("created_at") or run_doc.get("started_at") or now),
            "last_active_at": str(run_doc.get("ended_at") or now),
            "last_status": str(run_doc.get("status") or "done"),
        }
        sessions[sid] = entry

        # Prune oldest non-pinned sessions beyond MAX_SESSIONS_IN_REGISTRY
        if len(sessions) > MAX_SESSIONS_IN_REGISTRY:
            pinned_vals = {
                str(v).strip()
                for v in (reg.get("pinned_sessions") or {}).values()
                if str(v).strip()
            }
            removable = [
                (k, str(v.get("last_active_at") or ""))
                for k, v in sessions.items()
                if k not in pinned_vals and isinstance(v, dict)
            ]
            removable.sort(key=lambda item: item[1])
            excess = len(sessions) - MAX_SESSIONS_IN_REGISTRY
            for k, _ in removable[:max(0, excess)]:
                sessions.pop(k, None)

        save_session_registry(reg)
        return copy.deepcopy(entry)


def get_pinned_session(agent: str) -> str:
    ag = (agent or "").strip().lower()
    if ag not in ("codex", "dsh"):
        return ""
    reg = load_session_registry()
    return str((reg.get("pinned_sessions") or {}).get(ag) or "").strip()


def set_pinned_session(agent: str, session_id: str) -> dict[str, Any]:
    ag = (agent or "").strip().lower()
    if ag not in ("codex", "dsh"):
        raise ValueError(f"Invalid agent {agent!r}. Expected 'codex' or 'dsh'.")
    sid = (session_id or "").strip()
    with _LOCK:
        reg = load_session_registry()
        pins = reg.setdefault("pinned_sessions", {"codex": "", "dsh": ""})
        pins[ag] = sid
        save_session_registry(reg)
        return copy.deepcopy(pins)


def list_sessions_from_registry(
    workspace: str = "",
    agent: str = "",
    query: str = "",
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Query persistent sessions from session_registry.json filtered by workspace, agent, and query."""
    reg = load_session_registry()
    ws_key = normalize_workspace_key(workspace) if (workspace or "").strip() else ""
    ag_filter = (agent or "").strip().lower()
    q = (query or "").strip().lower()
    pinned_map = reg.get("pinned_sessions") or {}

    candidates: list[tuple[tuple[int, int, str], dict[str, Any]]] = []
    for sid, raw in (reg.get("sessions") or {}).items():
        if not isinstance(raw, dict):
            continue
        cand_ag = str(raw.get("agent") or "").lower()
        if ag_filter and cand_ag != ag_filter:
            continue

        cand_ws = str(raw.get("workspace_key") or normalize_workspace_key(str(raw.get("workspace") or "")))
        rel = _workspace_relation(ws_key, cand_ws) if ws_key else 2
        if ws_key and rel == 0:
            continue

        if q:
            haystack = " ".join(
                [
                    str(raw.get("task_title") or ""),
                    str(raw.get("rolling_summary") or ""),
                    " ".join(raw.get("touched_files") or []),
                    " ".join(raw.get("topic_keywords") or []),
                ]
            ).lower()
            if q not in haystack:
                continue

        is_pinned = str(pinned_map.get(cand_ag) or "").strip() == sid
        item = copy.deepcopy(raw)
        item["is_pinned"] = is_pinned
        sort_key = (1 if is_pinned else 0, rel, str(raw.get("last_active_at") or ""))
        candidates.append((sort_key, item))

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in candidates[: max(1, limit)]]
