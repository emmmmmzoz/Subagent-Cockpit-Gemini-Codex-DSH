"""Isolated backend test fixtures."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class IsolatedTelemetryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data_dir = self.root / "telemetry"
        self.enterContext(patch.dict(os.environ, SUBAGENT_TELEMETRY_DIR=str(self.data_dir)))
        self.enterContext(patch.object(Path, "home", return_value=self.root / "profile"))

        import telemetry_store
        import usage_collector
        from engines import dsh, runner

        self.store = telemetry_store
        self.usage = usage_collector
        files = {
            "RUNS_DIR": "runs",
            "ARCHIVE_DIR": "archive",
            "STATE_FILE": "state.json",
            "EVENTS_FILE": "events.jsonl",
            "LEDGER_FILE": "usage_ledger.json",
            "ACCOUNT_USAGE_FILE": "account_usage.json",
            "SETTINGS_FILE": "settings.json",
            "SESSION_REGISTRY_FILE": "session_registry.json",
        }
        self.enterContext(patch.multiple(
            telemetry_store, TELEMETRY_DIR=self.data_dir,
            **{key: self.data_dir / name for key, name in files.items()},
        ))
        self.enterContext(patch.object(usage_collector, "ACCOUNT_USAGE_FILE", telemetry_store.ACCOUNT_USAGE_FILE))
        self.enterContext(patch.object(usage_collector, "_read_explicit_deepseek_env_key", return_value=""))
        self.enterContext(patch.object(dsh, "TELEMETRY_DIR", self.data_dir))
        self.enterContext(patch.object(runner, "_JOBS", {}))

    def record_run(
        self,
        *,
        agent: str = "codex",
        run_id: str = "example-run",
        session_id: str = "example-session",
        final_markdown: str = "Confirmed the retry policy in services/retry.py.",
    ) -> dict:
        run = self.store.start_agent_run(
            agent=agent, run_id=run_id, model="example-model", step_id="", task_title="RetryPolicy",
            prompt="Review RetryPolicy in services/retry.py, worker.py and queue.py.",
            workspace=str(self.root), session_id=session_id,
        )
        self.store.finish_agent_run(
            run, ok=True, model="example-model", tokens={**self.store.empty_tokens(), "total": 30},
            duration_ms=200, final_markdown=final_markdown,
        )
        return run
