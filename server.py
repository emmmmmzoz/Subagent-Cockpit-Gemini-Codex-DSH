from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial
from typing import Any, Literal

from launcher import apply_data_dir

apply_data_dir(sys.argv[1:], os.environ)

try:
    from mcp.server.mcpserver import MCPServer as _ServerClass
except ImportError:
    from mcp.server.fastmcp import FastMCP as _ServerClass

from mcp.types import CallToolResult, TextContent

from cockpit_web import COCKPIT_HTML_PATH, _resume_snapshot, _snapshot as _build_cockpit_payload
from engines.codex import execute_codex_job, prepare_codex_params as _prepare_codex_params
from engines.dsh import VALID_DSH_PERMISSION_MODES, execute_dsh_job, prepare_dsh_params as _prepare_dsh_params
from engines.runner import cancel_run as _cancel_run_internal
from engines.runner import is_session_busy, submit_job, wait_for_runs
from session_router import format_recent_sessions_summary, get_run_memory as _get_run_memory, resolve_session_routing
from telemetry_store import (
    DEFAULT_CODEX_DOC_MODEL, DEFAULT_QUOTA_STOP_5H_LEFT_PCT, DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT,
    init_plan, load_run_detail, load_session_registry, load_settings, reset_panel_telemetry,
    save_settings, set_pinned_session, update_plan_step,
)
from usage_collector import list_available_models, refresh_account_usage

mcp = _ServerClass("local-subagents")

VALID_STEP_STATUSES = ("pending", "running", "done", "failed")
_resolve_session_routing = partial(resolve_session_routing, is_session_busy=is_session_busy)
_format_recent_sessions_summary = partial(format_recent_sessions_summary, is_session_busy=is_session_busy)


COCKPIT_APP_URI = "ui://subagent-cockpit/app.html"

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


def _submit_job(agent: str, cfg: dict[str, Any], *, background: bool) -> str:
    execute = execute_codex_job if agent == "codex" else execute_dsh_job
    return submit_job(agent, cfg, execute, background=background)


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
    The Cockpit settings take priority for reasoning effort and model selection. To write or edit prose,
    pass the documentation model configured in `get_subagent_settings`.
    """
    try:
        cfg = _prepare_codex_params(
            prompt=prompt, workspace=workspace, read_only=read_only,
            timeout=timeout, idle_timeout=idle_timeout, model=model,
            reasoning_effort=reasoning_effort, step_id=step_id, task_title=task_title,
            session_id=session_id, session_mode=session_mode, inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return f"[ask_codex_gpt] Setup error: {exc}"
    return _submit_job("codex", cfg, background=False)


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

    Use the configured documentation model for prose tasks. Other tasks follow the Cockpit model.
    Pass `session_id` / `session_mode="auto"` (default) to continue matching prior sessions via
    `codex exec resume`, or `session_mode="new"` for an independent parallel/fresh session.
    Use `wait_subagent(run_ids=[...], wait_seconds=120)` to collect results.
    """
    try:
        cfg = _prepare_codex_params(
            prompt=prompt, workspace=workspace, read_only=read_only,
            timeout=timeout, idle_timeout=idle_timeout, model=model,
            reasoning_effort=reasoning_effort, step_id=step_id, task_title=task_title,
            session_id=session_id, session_mode=session_mode, inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    return _submit_job("codex", cfg, background=True)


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
    A Cockpit model setting takes priority over caller model and provider arguments.
    """
    try:
        cfg = _prepare_dsh_params(
            prompt=prompt, workspace=workspace, permission_mode=permission_mode,
            session_id=session_id, session_mode=session_mode, timeout=timeout,
            idle_timeout=idle_timeout, model=model, provider=provider,
            step_id=step_id, task_title=task_title, inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return f"[ask_dsh] Setup error: {exc}"
    return _submit_job("dsh", cfg, background=False)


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
            prompt=prompt, workspace=workspace, permission_mode=permission_mode,
            session_id=session_id, session_mode=session_mode, timeout=timeout,
            idle_timeout=idle_timeout, model=model, provider=provider,
            step_id=step_id, task_title=task_title, inherit_run_ids=inherit_run_ids,
            inherit_plan_memory=bool(inherit_plan_memory),
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    return _submit_job("dsh", cfg, background=True)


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
    return _get_run_memory(run_id, workspace, query, is_session_busy=is_session_busy)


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
    return wait_for_runs(run_ids, wait_seconds, wait_for_any)


@mcp.tool()
def cancel_subagent(run_id: str) -> str:
    """Stop a running Codex or DeepSeek Harness subagent by its run_id."""
    return json.dumps(_cancel_run_internal(run_id), ensure_ascii=False)


DEFAULT_RESUME_PROMPT = '继续完成刚才中断的任务，不要重复已经确认过的检查，直接接着往下做并输出最终结论。'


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

    if not str(doc.get("session_id") or "").strip():
        return {
            "ok": False,
            "error": f"Run {run_id!r} has no persisted session_id (it may have stopped before session initialization).",
        }
    return _start_direct_session_resume(
        entry=doc, resumed_from=run_id, prompt=prompt, background=background,
        timeout=timeout, idle_timeout=idle_timeout, model=model, reasoning_effort=reasoning_effort,
    )


def _start_direct_session_resume(
    *,
    entry: dict[str, Any],
    resumed_from: str,
    prompt: str,
    background: bool = True,
    timeout: int = -1,
    idle_timeout: int = -1,
    model: str = "",
    reasoning_effort: str = "",
) -> dict[str, Any]:
    sid = str(entry["session_id"]).strip()
    agent = str(entry.get("agent") or "")
    base_title = str(entry.get("task_title") or resumed_from or sid)
    title = base_title if base_title.endswith("(续)") else f"{base_title} (续)"
    mode = str(entry.get("mode") or "read-only")
    common = dict(
        prompt=(prompt or "").strip() or DEFAULT_RESUME_PROMPT,
        workspace=str(entry.get("workspace") or "."),
        timeout=timeout, idle_timeout=idle_timeout, model=(model or "").strip(),
        session_id=sid, session_mode="resume", step_id=str(entry.get("step_id") or ""), task_title=title,
    )
    if agent == "codex":
        call = start_codex_gpt if background else ask_codex_gpt
        output = call(
            **common,
            read_only=mode != "workspace-write",
            reasoning_effort=(reasoning_effort or "").strip() or str(entry.get("reasoning_effort") or ""),
        )
    elif agent == "dsh":
        call_dsh = start_dsh if background else ask_dsh
        permission = mode if mode in VALID_DSH_PERMISSION_MODES else "read-only"
        output = call_dsh(**common, permission_mode=permission)
    else:
        return {"ok": False, "error": f"Unsupported agent {agent!r} for resume."}

    if background:
        return {**json.loads(output), "resumed_from": resumed_from}
    return {"ok": True, "resumed_from": resumed_from, "session_id": sid, "result_text": output}


def _resume_session_internal(*, session_id: str, prompt: str = "") -> dict[str, Any]:
    sid = (session_id or "").strip()
    entry = load_session_registry()["sessions"].get(sid)
    if not sid or not isinstance(entry, dict):
        return {"ok": False, "error": f"Session {sid!r} not found in the session registry."}

    run_id = str(entry.get("latest_run_id") or "").strip()
    model = str(entry.get("model") or "")
    doc = load_run_detail(run_id)
    if doc and str(doc.get("session_id") or "").strip() == sid:
        return _resume_run_internal(run_id=run_id, prompt=prompt, model=model)
    return _start_direct_session_resume(
        entry={**entry, "session_id": sid}, resumed_from=run_id, prompt=prompt, model=model,
    )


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
    codex_doc_model: str | None = None,
    quota_stop_5h_left_pct: int | None = None,
    quota_stop_week_left_pct: int | None = None,
) -> str:
    """Persist default models, Codex reasoning effort, timeout settings, and quota alert thresholds."""
    try:
        updated = save_settings(
            {
                "codex_model": codex_model,
                "codex_reasoning_effort": codex_reasoning_effort,
                "dsh_model": dsh_model,
                "default_timeout": default_timeout,
                "default_idle_timeout": default_idle_timeout,
                "codex_doc_model": codex_doc_model,
                "quota_stop_5h_left_pct": quota_stop_5h_left_pct,
                "quota_stop_week_left_pct": quota_stop_week_left_pct,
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


def _cockpit_result(message: str, payload: dict[str, Any]) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], structured_content=payload)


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
    return _cockpit_result(summary_text, payload)


@mcp.tool(name="cockpit_snapshot", meta=APP_ONLY_META)
def cockpit_snapshot(refresh_usage: bool = False, active_run_id: str = "") -> CallToolResult:
    """App-only polling endpoint returning live telemetry, settings, catalog, ledger, and account usage."""
    payload = _build_cockpit_payload(refresh_usage=bool(refresh_usage), active_run_id=active_run_id)
    return _cockpit_result("ok", payload)


@mcp.tool(name="cockpit_run_detail", meta=APP_ONLY_META)
def cockpit_run_detail(run_id: str) -> CallToolResult:
    """App-only endpoint returning full structured run detail from telemetry/runs/<run_id>.json."""
    detail = load_run_detail(run_id)
    return _cockpit_result("ok" if detail else "not_found", {"run": detail})


@mcp.tool(name="cockpit_save_settings", meta=APP_ONLY_META)
def cockpit_save_settings(
    codex_model: str = "",
    codex_reasoning_effort: str = "",
    dsh_model: str = "",
    default_timeout: int = 1800,
    default_idle_timeout: int = 300,
    codex_doc_model: str = DEFAULT_CODEX_DOC_MODEL,
    quota_stop_5h_left_pct: int = DEFAULT_QUOTA_STOP_5H_LEFT_PCT,
    quota_stop_week_left_pct: int = DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT,
) -> CallToolResult:
    """App-only endpoint saving user model/effort/timeout preferences from Subagent Cockpit UI."""
    save_settings(
        {
            "codex_model": codex_model,
            "codex_reasoning_effort": codex_reasoning_effort,
            "dsh_model": dsh_model,
            "default_timeout": default_timeout,
            "default_idle_timeout": default_idle_timeout,
            "codex_doc_model": codex_doc_model,
            "quota_stop_5h_left_pct": quota_stop_5h_left_pct,
            "quota_stop_week_left_pct": quota_stop_week_left_pct,
        }
    )
    payload = _build_cockpit_payload(refresh_usage=False)
    return _cockpit_result("saved", payload)


@mcp.tool(name="cockpit_cancel_run", meta=APP_ONLY_META)
def cockpit_cancel_run(run_id: str) -> CallToolResult:
    """App-only endpoint allowing the user to stop a running subagent from Subagent Cockpit UI."""
    _cancel_run_internal(run_id)
    payload = _build_cockpit_payload(refresh_usage=False, active_run_id=run_id)
    return _cockpit_result("cancelled", payload)


@mcp.tool(name="cockpit_resume_run", meta=APP_ONLY_META)
def cockpit_resume_run(run_id: str, prompt: str = "") -> CallToolResult:
    """Resume an interrupted or completed subagent run from Cockpit."""
    result = _resume_run_internal(run_id=run_id, prompt=prompt, background=True)
    return _cockpit_result("resumed" if result.get("ok") else "error", _resume_snapshot(result, run_id))


@mcp.tool(name="cockpit_resume_session", meta=APP_ONLY_META)
def cockpit_resume_session(session_id: str, prompt: str = "") -> CallToolResult:
    """Resume a saved session by ID, including when its run file is unavailable."""
    result = _resume_session_internal(session_id=session_id, prompt=prompt)
    return _cockpit_result("resumed" if result.get("ok") else "error", _resume_snapshot(result))


@mcp.tool(name="cockpit_reset", meta=APP_ONLY_META)
def cockpit_reset() -> CallToolResult:
    """App-only reset endpoint clearing panel state/runs/events while preserving ledger, archive, and session registry."""
    reset_panel_telemetry()
    payload = _build_cockpit_payload(refresh_usage=False)
    return _cockpit_result("reset", payload)


@mcp.tool(name="cockpit_pin_session", meta=APP_ONLY_META)
def cockpit_pin_session(agent: str, session_id: str = "") -> CallToolResult:
    """App-only endpoint pinning or unpinning a target session_id as the default resume anchor for that agent."""
    pins = set_pinned_session(agent=agent, session_id=session_id)
    payload = _build_cockpit_payload(refresh_usage=False)
    return _cockpit_result(json.dumps({"ok": True, "pinned_sessions": pins}, ensure_ascii=False), payload)


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="local-subagents MCP Server")
    parser.add_argument("--data-dir", help="Directory for telemetry data.")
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
