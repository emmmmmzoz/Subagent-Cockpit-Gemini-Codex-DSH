from __future__ import annotations

import argparse
import json
import os
import sys
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from launcher import apply_data_dir

if __name__ == "__main__":
    apply_data_dir(sys.argv[1:], os.environ)

from engines.runner import cancel_run, is_session_busy, live_run_ids
from session_router import format_recent_sessions_summary
from telemetry_store import (
    BASE_DIR,
    load_run_detail,
    load_session_registry,
    load_settings,
    load_state,
    read_recent_events,
    reconcile_orphaned_runs,
    reset_panel_telemetry,
    save_settings,
    set_pinned_session,
    summarize_ledger,
)
from usage_collector import list_available_models, refresh_account_usage

COCKPIT_HTML_PATH = BASE_DIR / "extension" / "dist" / "cockpit.html"
_format_recent_sessions_summary = partial(format_recent_sessions_summary, is_session_busy=is_session_busy)


def _load_recent_run_details(state: dict[str, Any], max_bytes: int = 180_000) -> dict[str, Any]:
    details: dict[str, Any] = {}
    used_bytes = 0
    for run in reversed(state.get("runs", [])):
        rid = str(run.get("run_id") or "")
        if not rid or rid in details:
            continue
        doc = load_run_detail(rid)
        if not doc:
            continue
        markdown = doc.get("final_markdown")
        if isinstance(markdown, str) and len(markdown) > 12_000:
            doc = {**doc, "final_markdown": markdown[:12_000], "final_markdown_truncated": True}
        size = len(json.dumps({rid: doc}, ensure_ascii=False).encode("utf-8"))
        if used_bytes + size <= max_bytes:
            details[rid] = doc
            used_bytes += size
    return details


def _snapshot(refresh_usage: bool = False, active_run_id: str = "") -> dict[str, Any]:
    reconcile_orphaned_runs(live_run_ids())
    state = load_state()
    usage = refresh_account_usage(force=refresh_usage)
    account_clean = {key: value for key, value in usage.items() if not key.startswith("_")}
    return {
        "state": state,
        "events": read_recent_events(limit=150),
        "ledger": summarize_ledger(),
        "account_usage": account_clean,
        "settings": load_settings(),
        "catalog": list_available_models(),
        "run_details": _load_recent_run_details(state),
        "active_run": load_run_detail(active_run_id) if active_run_id else None,
        "recent_sessions": _format_recent_sessions_summary(limit=30),
        "pinned_sessions": load_session_registry()["pinned_sessions"],
        "quota_alert": account_clean.get("quota_alert"),
    }


def _resume_snapshot(result: dict[str, Any], active_run_id: str = "") -> dict[str, Any]:
    snapshot = _snapshot(active_run_id=str(result.get("run_id") or active_run_id))
    snapshot["resumed_run_id"] = result.get("run_id")
    snapshot["resume_error"] = "" if result.get("ok") else str(result.get("error") or "Resume failed")
    return snapshot


class CockpitHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except json.JSONDecodeError:
            return {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            if not COCKPIT_HTML_PATH.is_file():
                self.send_error(404, "cockpit.html not built yet")
                return
            html_bytes = COCKPIT_HTML_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if parsed.path == "/api/snapshot":
            qs = parse_qs(parsed.query)
            run_id = (qs.get("active_run_id") or [""])[0]
            self._send_json(_snapshot(refresh_usage=False, active_run_id=run_id))
            return

        if parsed.path.startswith("/api/runs/"):
            run_id = parsed.path[len("/api/runs/") :].strip("/")
            detail = load_run_detail(run_id)
            self._send_json({"run": detail}, status=200 if detail else 404)
            return

        self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/refresh-usage":
            qs = parse_qs(parsed.query)
            run_id = (qs.get("active_run_id") or [""])[0]
            self._send_json(_snapshot(refresh_usage=True, active_run_id=run_id))
            return
        if parsed.path == "/api/reset":
            reset_panel_telemetry()
            self._send_json(_snapshot(refresh_usage=False))
            return
        if parsed.path == "/api/settings":
            body = self._read_json_body()
            save_settings(body)
            self._send_json(_snapshot(refresh_usage=False))
            return
        if parsed.path == "/api/cancel":
            body = self._read_json_body()
            rid = str(body.get("run_id") or "")
            cancel_run(rid)
            self._send_json(_snapshot(refresh_usage=False, active_run_id=rid))
            return
        if parsed.path in ("/api/pin", "/api/pin-session"):
            body = self._read_json_body()
            try:
                set_pinned_session(agent=str(body.get("agent") or ""), session_id=str(body.get("session_id") or ""))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            self._send_json(_snapshot())
            return
        if parsed.path in ("/api/resume", "/api/resume-session"):
            from server import _resume_run_internal, _resume_session_internal

            body = self._read_json_body()
            prompt = str(body.get("prompt") or "")
            if parsed.path == "/api/resume-session":
                result = _resume_session_internal(session_id=str(body.get("session_id") or ""), prompt=prompt)
                self._send_json(_resume_snapshot(result))
            else:
                rid = str(body.get("run_id") or "")
                result = _resume_run_internal(run_id=rid, prompt=prompt, background=True)
                self._send_json(_resume_snapshot(result, active_run_id=rid))
            return
        self.send_error(404, "Not Found")


def main() -> None:
    parser = argparse.ArgumentParser(description="Subagent Cockpit zero-dependency local Web dashboard")
    parser.add_argument("--data-dir", help="Directory for telemetry data.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), CockpitHandler)
    print(f"Subagent Cockpit Web Dashboard running at http://{args.host}:{args.port}/ (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
