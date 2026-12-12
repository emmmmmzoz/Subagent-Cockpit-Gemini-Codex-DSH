from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from telemetry_store import (
    extract_topic_keywords,
    extract_touched_files,
    get_pinned_session,
    list_sessions_from_registry,
    load_run_detail,
    load_session_registry,
    load_state,
    normalize_workspace_key,
)

VALID_SESSION_MODES = ("auto", "resume", "new")
AUTO_RESUME_MAX_AGE_HOURS = 24.0
AUTO_RESUME_MAX_TURNS = 10
AUTO_RESUME_MAX_TOKENS = 4_000_000
AUTO_RESUME_MIN_SCORE = 3.0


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


def resolve_session_routing(
    *,
    agent: str,
    workspace: str,
    prompt: str,
    task_title: str,
    session_id: str,
    session_mode: str,
    inherit_run_ids: list[str] | str | None,
    is_session_busy: Callable[[str], bool],
) -> dict[str, Any]:
    """Select a native resume, a new session, or a new session with inherited context."""
    mode = (session_mode or "auto").strip().lower()
    if mode not in VALID_SESSION_MODES:
        raise ValueError(
            f"Invalid session_mode {session_mode!r}. Expected one of: {', '.join(VALID_SESSION_MODES)}."
        )

    def route(
        reason: str,
        sid: str = "",
        candidate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = candidate or {}
        inherited = str(entry.get("latest_run_id") or "").strip() if reason == "auto_handoff" else ""
        return {
            "session_id": sid,
            "is_resumed": bool(sid),
            "route_reason": reason,
            "chain_id": str(entry.get("chain_id") or ""),
            "auto_inherit_run_ids": [inherited] if inherited else [],
        }

    if mode == "new":
        return route("new")

    sessions = load_session_registry()["sessions"]
    explicit_sid = (session_id or "").strip()
    if explicit_sid:
        entry = sessions.get(explicit_sid)
        if not isinstance(entry, dict):
            return route("explicit", explicit_sid)
        entry_agent = str(entry.get("agent") or "").lower()
        if entry_agent and entry_agent != agent:
            return route("auto_handoff", candidate=entry)
        return route("explicit", explicit_sid, entry)

    norm_ws = normalize_workspace_key(workspace)

    def workspace_compatible(candidate: dict[str, Any]) -> bool:
        stored = candidate.get("workspace_key") or normalize_workspace_key(str(candidate.get("workspace") or ""))
        return (
            not norm_ws or not stored or stored == norm_ws
            or stored.startswith(norm_ws + "/") or norm_ws.startswith(stored + "/")
        )

    skipped_busy = False
    pinned_sid = get_pinned_session(agent)
    pinned = sessions.get(pinned_sid) if pinned_sid else None
    if isinstance(pinned, dict) and str(pinned.get("agent") or agent).lower() == agent:
        if workspace_compatible(pinned):
            if is_session_busy(pinned_sid):
                skipped_busy = True
            else:
                age = _parse_iso_age_hours(str(pinned.get("last_active_at") or ""))
                if mode == "resume" or _is_within_resume_budget(pinned, age):
                    return route("pinned", pinned_sid, pinned)
                if pinned.get("latest_run_id"):
                    return route("auto_handoff", candidate=pinned)

    if mode == "resume":
        for candidate in list_sessions_from_registry(workspace=workspace, agent=agent, limit=8):
            sid = str(candidate.get("session_id") or "").strip()
            if not sid:
                continue
            if is_session_busy(sid):
                skipped_busy = True
                continue
            age = _parse_iso_age_hours(str(candidate.get("last_active_at") or ""))
            if _is_within_resume_budget(candidate, age):
                return route("explicit", sid, candidate)
            if candidate.get("latest_run_id"):
                return route("auto_handoff", candidate=candidate)
        return route("busy_skip" if skipped_busy else "new")

    prompt_files = {f.lower() for f in extract_touched_files(prompt, None, "")}
    prompt_keywords = {k.lower() for k in extract_topic_keywords(task_title, prompt, "")}
    if not prompt_files and not prompt_keywords:
        return route("busy_skip" if skipped_busy else "new")

    best_same: tuple[float, float, dict[str, Any]] | None = None
    best_cross: tuple[float, float, dict[str, Any]] | None = None
    for candidate in list_sessions_from_registry(workspace=workspace, limit=12):
        sid = str(candidate.get("session_id") or "").strip()
        if not sid:
            continue
        score, age = _score_session_candidate(candidate, prompt_files, prompt_keywords)
        same_agent = str(candidate.get("agent") or "").lower() == agent
        if is_session_busy(sid):
            if same_agent and score >= AUTO_RESUME_MIN_SCORE:
                skipped_busy = True
            continue
        if same_agent:
            if best_same is None or score > best_same[0]:
                best_same = (score, age, candidate)
        elif best_cross is None or score > best_cross[0]:
            best_cross = (score, age, candidate)

    if best_same is not None and best_same[0] >= AUTO_RESUME_MIN_SCORE:
        _, age, candidate = best_same
        if _is_within_resume_budget(candidate, age):
            return route("auto_resume", str(candidate["session_id"]).strip(), candidate)
        if candidate.get("latest_run_id"):
            return route("auto_handoff", candidate=candidate)

    if best_cross is not None and not normalize_inherit_run_ids(inherit_run_ids):
        score, age, candidate = best_cross
        if score >= 4.5 and age <= AUTO_RESUME_MAX_AGE_HOURS and candidate.get("latest_run_id"):
            return route("auto_handoff", candidate=candidate)

    return route("busy_skip" if skipped_busy else "new")


def normalize_inherit_run_ids(inherit_run_ids: list[str] | str | None) -> list[str]:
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


def build_inherited_memory_block(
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

    for rid in normalize_inherit_run_ids(inherit_run_ids):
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


def append_handoff_to_prompt(prompt: str, handoff_block: str) -> str:
    """Append handoff memory at the END of the current turn prompt (preserves prompt cache prefix on resume)."""
    if not handoff_block:
        return prompt
    return f"{prompt.rstrip()}\n\n---\n\n{handoff_block}"


def format_recent_sessions_summary(
    workspace: str = "",
    agent: str = "",
    query: str = "",
    limit: int = 8,
    *,
    is_session_busy: Callable[[str], bool],
) -> list[dict[str, Any]]:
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
                "is_busy": is_session_busy(sid),
            }
        )
    return out


def get_run_memory(
    run_id: str,
    workspace: str,
    query: str,
    *,
    is_session_busy: Callable[[str], bool],
) -> str:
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
    recent_sessions = format_recent_sessions_summary(workspace=workspace, query=query, limit=10, is_session_busy=is_session_busy)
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
