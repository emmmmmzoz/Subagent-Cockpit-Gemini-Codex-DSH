from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from telemetry_store import (
    BASE_DIR,
    kill_process_tree,
    load_run_detail,
    load_settings,
    load_state,
    read_recent_events,
    reconcile_orphaned_runs,
    reset_panel_telemetry,
    save_settings,
    summarize_ledger,
)
from usage_collector import list_available_models, refresh_account_usage

COCKPIT_HTML_PATH = BASE_DIR / "extension" / "dist" / "cockpit.html"


def _snapshot(refresh_usage: bool = False, active_run_id: str = "") -> dict[str, Any]:
    reconcile_orphaned_runs(set())
    state = load_state()
    au = refresh_account_usage(force=refresh_usage)
    run_details: dict[str, Any] = {}
    for run in reversed(state.get("runs", [])):
        rid = str(run.get("run_id") or "")
        if rid and rid not in run_details:
            doc = load_run_detail(rid)
            if doc:
                run_details[rid] = doc
    return {
        "state": state,
        "events": read_recent_events(limit=150),
        "ledger": summarize_ledger(),
        "account_usage": {k: v for k, v in au.items() if not k.startswith("_")},
        "settings": load_settings(),
        "catalog": list_available_models(),
        "run_details": run_details,
        "active_run": run_details.get(active_run_id) or (load_run_detail(active_run_id) if active_run_id else None),
    }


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
            doc = load_run_detail(rid)
            if doc and doc.get("pid"):
                kill_process_tree(doc["pid"])
            self._send_json(_snapshot(refresh_usage=False, active_run_id=rid))
            return
        if parsed.path == "/api/resume":
            import server as _srv  # noqa: PLC0415

            body = self._read_json_body()
            rid = str(body.get("run_id") or "")
            prompt = str(body.get("prompt") or "")
            res = _srv._resume_run_internal(run_id=rid, prompt=prompt, background=True)
            new_rid = str(res.get("run_id") or rid)
            snap = _snapshot(refresh_usage=False, active_run_id=new_rid)
            snap["resumed_run_id"] = res.get("run_id")
            snap["resume_error"] = "" if res.get("ok") else str(res.get("error") or "Resume failed")
            self._send_json(snap)
            return
        self.send_error(404, "Not Found")


def main() -> None:
    parser = argparse.ArgumentParser(description="Subagent Cockpit zero-dependency local Web dashboard")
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
