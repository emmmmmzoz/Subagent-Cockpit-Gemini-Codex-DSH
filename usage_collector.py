from __future__ import annotations

import json
import math
import os
import re
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from telemetry_store import (
    ACCOUNT_USAGE_FILE,
    DEFAULT_QUOTA_STOP_5H_LEFT_PCT,
    DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT,
    atomic_write_json,
    clamp_quota_threshold,
    load_settings,
    safe_read_json,
    summarize_ledger,
    utc_now_iso,
)

DEFAULT_COOLDOWN_SECONDS = 30


def _iso_from_epoch(epoch: Any) -> str | None:
    if not isinstance(epoch, (int, float)) or epoch <= 0:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_codex_default_model() -> str:
    cfg_path = Path.home() / ".codex" / "config.toml"
    if not cfg_path.is_file():
        return ""
    try:
        raw = cfg_path.read_text(encoding="utf-8-sig", errors="replace")
        try:
            data = tomllib.loads(raw)
            model = data.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
        except Exception:
            pass
        m = re.search(r'^\s*model\s*=\s*["\']([^"\']+)["\']', raw, re.M)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


def read_dsh_headless_model_info() -> dict[str, str]:
    """Read active provider/model/baseURL from ~/.dsh/profiles/headless/cordis.patch.yml."""
    info = {
        "provider": "deepseek-official",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com",
    }
    patch_path = Path.home() / ".dsh" / "profiles" / "headless" / "cordis.patch.yml"
    if not patch_path.is_file():
        return info
    try:
        text = patch_path.read_text(encoding="utf-8", errors="replace")
        # Extract agent-default-model block
        m_block = re.search(
            r"id:\s*agent-default-model\b(?P<body>.*?)(?=\n-\s+id:|\Z)",
            text,
            re.S,
        )
        if m_block:
            body = m_block.group("body")
            m_prov = re.search(r"provider:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?", body)
            m_mod = re.search(r"model:\s*['\"]?([A-Za-z0-9_.:/-]+)['\"]?", body)
            if m_prov:
                info["provider"] = m_prov.group(1)
            if m_mod:
                info["model"] = m_mod.group(1)

        # Look up matching provider baseURL if custom provider configured
        prov = info["provider"]
        if prov and prov != "deepseek-official":
            m_pblock = re.search(
                rf"{re.escape(prov)}:\s*(?P<pbody>.*?)(?=\n\s{{0,6}}[A-Za-z0-9_-]+:|\n-\s+id:|\Z)",
                text,
                re.S,
            )
            if m_pblock:
                m_url = re.search(r"baseURL:\s*['\"]?(https?://[^\s'\"]+)['\"]?", m_pblock.group("pbody"))
                if m_url:
                    info["base_url"] = m_url.group(1)
    except Exception:
        pass
    return info


def collect_codex_session_usage(preferred_thread_id: str = "") -> dict[str, Any]:
    """Strictly read-only local scan of ~/.codex/sessions/*.jsonl for native rate_limits & model metadata.

    GUARANTEE: Never spawns codex.exe and never sends any network/probe request to Codex/OpenAI.
    """
    default_model = read_codex_default_model()
    result: dict[str, Any] = {
        "available": False,
        "source": "codex-session-jsonl",
        "source_file": "",
        "observed_at": None,
        "default_model": default_model,
        "last_model": default_model,
        "plan_type": None,
        "model_context_window": None,
        "primary": None,
        "secondary": None,
        "credits": None,
        "note": "No Codex session rate_limits record found yet.",
    }

    sessions_root = Path.home() / ".codex" / "sessions"
    if not sessions_root.is_dir():
        return result

    try:
        candidates = sorted(
            sessions_root.rglob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:15]
    except OSError:
        return result

    if preferred_thread_id:
        prioritized = [p for p in candidates if preferred_thread_id in p.name]
        others = [p for p in candidates if preferred_thread_id not in p.name]
        candidates = prioritized + others

    for file_path in candidates:
        try:
            lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        latest_model = ""
        latest_rl_record: dict[str, Any] | None = None
        latest_ts: str | None = None
        latest_ctx_window: int | None = None

        for raw in lines:
            if '"turn_context"' in raw:
                try:
                    obj = json.loads(raw)
                    m = obj.get("payload", {}).get("model")
                    if isinstance(m, str) and m.strip():
                        latest_model = m.strip()
                except json.JSONDecodeError:
                    pass
            elif '"token_count"' in raw:
                try:
                    obj = json.loads(raw)
                    payload = obj.get("payload", {})
                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary") or rl.get("credits")):
                        latest_rl_record = rl
                        latest_ts = obj.get("timestamp")
                        info = payload.get("info")
                        if isinstance(info, dict) and isinstance(info.get("model_context_window"), int):
                            latest_ctx_window = info["model_context_window"]
                except json.JSONDecodeError:
                    pass

        if latest_rl_record is not None:
            primary = latest_rl_record.get("primary")
            secondary = latest_rl_record.get("secondary")
            credits = latest_rl_record.get("credits")

            def _fmt_window(win: Any, fallback_label: str) -> dict[str, Any] | None:
                if not isinstance(win, dict):
                    return None
                mins = win.get("window_minutes")
                label = fallback_label
                if mins == 300:
                    label = "5h 窗口"
                elif mins == 10080:
                    label = "周额度 (7d)"
                elif isinstance(mins, int) and mins > 0:
                    label = f"{mins // 60}h 窗口" if mins >= 60 else f"{mins}m 窗口"
                resets_at = win.get("resets_at")
                return {
                    "label": label,
                    "used_percent": float(win.get("used_percent", 0.0)),
                    "window_minutes": mins,
                    "resets_at": resets_at,
                    "resets_at_iso": _iso_from_epoch(resets_at),
                }

            result.update(
                {
                    "available": True,
                    "source": "codex-session-jsonl",
                    "source_file": file_path.name,
                    "observed_at": latest_ts,
                    "default_model": default_model or latest_model,
                    "last_model": latest_model or default_model,
                    "plan_type": latest_rl_record.get("plan_type"),
                    "model_context_window": latest_ctx_window,
                    "primary": _fmt_window(primary, "主窗口"),
                    "secondary": _fmt_window(secondary, "周窗口"),
                    "credits": credits if isinstance(credits, dict) else None,
                    "note": "Read from native Codex session rollout rate_limits.",
                }
            )
            return result

    return result


def read_codex_thread_model(thread_id: str) -> str:
    """Look up the actual model recorded in turn_context for a specific Codex thread_id."""
    if not thread_id:
        return ""
    sessions_root = Path.home() / ".codex" / "sessions"
    if not sessions_root.is_dir():
        return ""
    try:
        matches = sorted(
            sessions_root.rglob(f"*{thread_id}*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return ""
    for fp in matches[:2]:
        try:
            for raw in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                if '"turn_context"' in raw:
                    obj = json.loads(raw)
                    m = obj.get("payload", {}).get("model")
                    if isinstance(m, str) and m.strip():
                        return m.strip()
        except Exception:
            continue
    return ""


def _read_explicit_deepseek_env_key() -> str:
    """Only inspect explicit env var or ~/.dsh/.env; never scrape private credential stores."""
    env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env_key:
        return env_key
    dot_env = Path.home() / ".dsh" / ".env"
    if dot_env.is_file():
        try:
            for raw in dot_env.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == "DEEPSEEK_API_KEY":
                    val = v.strip().strip('"').strip("'")
                    if val:
                        return val
        except OSError:
            pass
    return ""


def collect_dsh_account_usage() -> dict[str, Any]:
    """Collect DSH model routing and optional official DeepSeek balance if explicit key is present."""
    dsh_info = read_dsh_headless_model_info()
    provider = dsh_info["provider"]
    result: dict[str, Any] = {
        "available": True,
        "provider": provider,
        "base_url": dsh_info["base_url"],
        "default_model": dsh_info["model"],
        "balance_available": False,
        "source": f"local-ledger ({provider})",
        "balance": None,
        "note": (
            f"当前 headless 路由至 {provider} ({dsh_info['base_url']} / {dsh_info['model']})，"
            "由 DSH 托管凭据鉴权，未暴露账号级余额接口；已由本地持久化 Token 账本兜底。"
        ),
    }

    # Only call official DeepSeek balance API if routing to deepseek-official AND an explicit DEEPSEEK_API_KEY is set.
    api_key = _read_explicit_deepseek_env_key()
    if api_key and provider == "deepseek-official":
        req = urllib.request.Request(
            "https://api.deepseek.com/user/balance",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
            result["balance_available"] = True
            result["source"] = "deepseek-official-api"
            result["balance"] = body
            result["note"] = "Fetched from official GET https://api.deepseek.com/user/balance."
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            result["note"] = f"Official DeepSeek balance query unavailable ({type(exc).__name__}); using local ledger."
    return result


def evaluate_quota_alerts(codex_usage: dict[str, Any], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compare remaining Codex quota in each observed window with the user's thresholds."""
    if settings is None:
        settings = load_settings()
    threshold_5h = clamp_quota_threshold(settings.get("quota_stop_5h_left_pct"), DEFAULT_QUOTA_STOP_5H_LEFT_PCT)
    threshold_week = clamp_quota_threshold(settings.get("quota_stop_week_left_pct"), DEFAULT_QUOTA_STOP_WEEK_LEFT_PCT)

    def _remaining(window: Any) -> float | None:
        if not isinstance(window, dict):
            return None
        try:
            used = float(window.get("used_percent"))
        except (TypeError, ValueError, OverflowError):
            return None
        return max(0.0, 100.0 - used) if math.isfinite(used) else None

    five_hour_left = _remaining(codex_usage.get("primary"))
    weekly_left = _remaining(codex_usage.get("secondary"))
    reasons = []
    for label, left, threshold in (
        ("5-hour", five_hour_left, threshold_5h),
        ("Weekly", weekly_left, threshold_week),
    ):
        if threshold > 0 and left is not None and left <= threshold:
            reasons.append(f"{label} Codex quota has {left:g}% left (threshold {threshold}%).")
    return {
        "alert": bool(reasons),
        "reasons": reasons,
        "five_hour_left_pct": five_hour_left,
        "weekly_left_pct": weekly_left,
        "threshold_5h": threshold_5h,
        "threshold_week": threshold_week,
    }


def refresh_account_usage(
    *,
    force: bool = False,
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
    preferred_codex_thread: str = "",
) -> dict[str, Any]:
    """Refresh account_usage.json with rate-limit cooldown protection."""
    existing = safe_read_json(ACCOUNT_USAGE_FILE, None)
    now_epoch = time.time()

    if not force and isinstance(existing, dict):
        last_epoch = existing.get("_updated_epoch", 0)
        if isinstance(last_epoch, (int, float)) and (now_epoch - last_epoch) < cooldown_seconds:
            # Always keep ledger summary fresh even inside cooldown window
            ledger_summary = summarize_ledger()
            if isinstance(existing.get("codex"), dict):
                existing["codex"]["ledger"] = ledger_summary["codex"]
            if isinstance(existing.get("dsh"), dict):
                existing["dsh"]["ledger"] = ledger_summary["dsh"]
            codex_usage = existing.get("codex")
            existing["quota_alert"] = evaluate_quota_alerts(
                codex_usage if isinstance(codex_usage, dict) else {}, load_settings()
            )
            return existing

    ledger_summary = summarize_ledger()
    codex_usage = collect_codex_session_usage(preferred_thread_id=preferred_codex_thread)
    codex_usage["ledger"] = ledger_summary["codex"]

    dsh_usage = collect_dsh_account_usage()
    dsh_usage["ledger"] = ledger_summary["dsh"]

    snapshot = {
        "version": 1,
        "updated_at": utc_now_iso(),
        "_updated_epoch": now_epoch,
        "cooldown_seconds": cooldown_seconds,
        "codex": codex_usage,
        "dsh": dsh_usage,
        "quota_alert": evaluate_quota_alerts(codex_usage, load_settings()),
        "antigravity": {
            "quota_api_available": False,
            "source": "not-exposed",
            "note": "Antigravity 2.0 未向扩展暴露公开的宿主配额接口，不读取内部私有状态文件。",
        },
    }
    atomic_write_json(ACCOUNT_USAGE_FILE, snapshot)
    return snapshot


def list_available_models() -> dict[str, Any]:
    """Discover available Codex models/reasoning efforts and configured DSH provider/model routes."""
    codex_models: list[dict[str, Any]] = []
    mc_path = Path.home() / ".codex" / "models_cache.json"
    if mc_path.is_file():
        try:
            mc = json.loads(mc_path.read_text(encoding="utf-8", errors="replace"))
            for m in mc.get("models", []):
                if m.get("visibility") != "list":
                    continue
                levels = [
                    str(lv.get("effort"))
                    for lv in (m.get("supported_reasoning_levels") or [])
                    if isinstance(lv, dict) and lv.get("effort")
                ]
                codex_models.append(
                    {
                        "slug": str(m.get("slug") or ""),
                        "display_name": str(m.get("display_name") or m.get("slug") or ""),
                        "default_reasoning_level": str(m.get("default_reasoning_level") or "medium"),
                        "supported_reasoning_levels": levels or ["low", "medium", "high", "xhigh", "max", "ultra"],
                    }
                )
        except Exception:
            pass

    if not codex_models:
        codex_models = [
            {
                "slug": "gpt-6.2-sol",
                "display_name": "GPT-6.2-Sol",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": ["low", "medium", "high", "xhigh", "max", "ultra"],
            }
        ]

    dsh_models: list[dict[str, str]] = []
    seen_dsh: set[str] = set()

    def _add_dsh(provider: str, model: str, label: str = "") -> None:
        key = f"{provider}/{model}"
        if key in seen_dsh or not provider or not model:
            return
        seen_dsh.add(key)
        dsh_models.append(
            {
                "value": key,
                "provider": provider,
                "model": model,
                "label": label or key,
            }
        )

    # Active headless default first
    active_dsh = read_dsh_headless_model_info()
    _add_dsh(active_dsh["provider"], active_dsh["model"], f"{active_dsh['provider']} / {active_dsh['model']} (当前默认)")

    # Scan headless & desktop cordis.patch.yml for custom providers/models
    for prof in ("headless", "desktop"):
        p_path = Path.home() / ".dsh" / "profiles" / prof / "cordis.patch.yml"
        if not p_path.is_file():
            continue
        try:
            txt = p_path.read_text(encoding="utf-8", errors="replace")
            m_pi = re.search(r"id:\s*llm-pi-ai\b(?P<body>.*?)(?=\n-\s+id:|\Z)", txt, re.S)
            if not m_pi:
                continue
            body = m_pi.group("body")
            # Match provider blocks under providers:
            for pm in re.finditer(
                r"\n\s{6}([A-Za-z0-9_-]+):\s*\n(?P<pbody>.*?)(?=\n\s{6}[A-Za-z0-9_-]+:|\Z)",
                body,
                re.S,
            ):
                prov = pm.group(1).strip()
                pbody = pm.group("pbody")
                for mm in re.finditer(r"-\s+id:\s*['\"]?([A-Za-z0-9_.:/-]+)['\"]?", pbody):
                    _add_dsh(prov, mm.group(1).strip())
        except Exception:
            pass

    _add_dsh("deepseek-official", "deepseek-flash", "deepseek-official / deepseek-flash")
    _add_dsh("deepseek-official", "deepseek-chat", "deepseek-official / deepseek-chat")
    _add_dsh("deepseek-official", "deepseek-reasoner", "deepseek-official / deepseek-reasoner")

    return {
        "codex_models": codex_models,
        "codex_efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
        "dsh_models": dsh_models,
    }
