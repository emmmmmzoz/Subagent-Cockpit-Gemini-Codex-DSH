from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from tests import IsolatedTelemetryTest


class TelemetryTests(IsolatedTelemetryTest):
    def test_settings_defaults_and_clamping(self) -> None:
        self.assertEqual(self.store.load_state()["updated_at"], self.store.load_state()["updated_at"])
        self.assertEqual(self.store.load_settings()["updated_at"], self.store.load_settings()["updated_at"])
        for settings in (self.store.default_settings(), self.store.load_settings()):
            self.assertEqual(settings["codex_doc_model"], "gpt-6.1-sol")
            self.assertEqual(settings["quota_stop_5h_left_pct"], 8)
            self.assertEqual(settings["quota_stop_week_left_pct"], 1)
        self.store.save_settings({
            "codex_doc_model": "  doc-example  ",
            "quota_stop_5h_left_pct": 75,
            "quota_stop_week_left_pct": -4,
        })
        settings = self.store.load_settings()
        self.assertEqual(settings["codex_doc_model"], "doc-example")
        self.assertEqual(settings["quota_stop_5h_left_pct"], 50)
        self.assertEqual(settings["quota_stop_week_left_pct"], 0)
        self.assertEqual(self.store.save_settings({"codex_doc_model": ""})["codex_doc_model"], "")

    def test_load_settings_accepts_older_and_out_of_range_data(self) -> None:
        self.store.atomic_write_json(self.store.SETTINGS_FILE, {"codex_model": "kept"})
        settings = self.store.load_settings()
        self.assertEqual(settings["codex_model"], "kept")
        self.assertEqual(settings["codex_doc_model"], "gpt-6.1-sol")
        self.store.atomic_write_json(self.store.SETTINGS_FILE, {
            "quota_stop_5h_left_pct": "-3",
            "quota_stop_week_left_pct": 100,
        })
        settings = self.store.load_settings()
        self.assertEqual(settings["quota_stop_5h_left_pct"], 0)
        self.assertEqual(settings["quota_stop_week_left_pct"], 50)

    def test_quota_alerts_trigger_at_or_below_threshold(self) -> None:
        usage = {"primary": {"used_percent": "92"}, "secondary": {"used_percent": 101}}
        result = self.usage.evaluate_quota_alerts(usage)
        self.assertTrue(result["alert"])
        self.assertEqual(len(result["reasons"]), 2)
        self.assertEqual(result["five_hour_left_pct"], 8.0)
        self.assertEqual(result["weekly_left_pct"], 0.0)
        self.assertEqual((result["threshold_5h"], result["threshold_week"]), (8, 1))
        disabled = self.usage.evaluate_quota_alerts(usage, {
            "quota_stop_5h_left_pct": 0, "quota_stop_week_left_pct": 0,
        })
        self.assertFalse(disabled["alert"])
        self.assertEqual(disabled["reasons"], [])

    def test_quota_alerts_ignore_missing_and_invalid_windows(self) -> None:
        for usage in ({}, {"primary": {"used_percent": "invalid"}, "secondary": {"used_percent": float("nan")}}):
            with self.subTest(usage=usage):
                result = self.usage.evaluate_quota_alerts(usage, {})
                self.assertFalse(result["alert"])
                self.assertIsNone(result["five_hour_left_pct"])
                self.assertIsNone(result["weekly_left_pct"])

    def test_cached_usage_reevaluates_quota_after_settings_change(self) -> None:
        with (
            patch.object(self.usage, "collect_codex_session_usage", return_value={"primary": {"used_percent": 92}}) as codex,
            patch.object(self.usage, "collect_dsh_account_usage", return_value={}) as dsh,
        ):
            fresh = self.usage.refresh_account_usage(force=True)
            self.assertTrue(fresh["quota_alert"]["alert"])
            self.store.save_settings({"quota_stop_5h_left_pct": 0})
            cached = self.usage.refresh_account_usage()
            self.assertEqual(cached["_updated_epoch"], fresh["_updated_epoch"])
            self.assertEqual(cached["quota_alert"]["threshold_5h"], 0)
            self.assertFalse(cached["quota_alert"]["alert"])
            codex.assert_called_once()
            dsh.assert_called_once()

    def test_init_plan_archives_finished_runs_and_keeps_memory(self) -> None:
        self.store.init_plan("First", ["Review"])
        saved = self.record_run()
        self.store.init_plan("Second", ["Follow up"])
        self.assertFalse((self.store.RUNS_DIR / "example-run.json").exists())
        self.assertTrue((self.store.ARCHIVE_DIR / "example-run.json").is_file())
        self.assertEqual(self.store.load_run_detail("example-run"), saved)
        self.assertEqual(self.store.load_state()["runs"], [])
        registry = self.store.load_session_registry()
        self.assertEqual(registry["sessions"]["example-session"]["latest_run_id"], "example-run")

    def test_session_registry_extracts_files_keywords_and_summary_locally(self) -> None:
        docs = self.record_run(final_markdown="## Files read\n\nRecovered QueueWorker in runner.py.")
        files = self.store.extract_touched_files(
            docs["prompt"], [{"command_text": "read notes.md"}], docs["final_markdown"],
        )
        self.assertEqual(set(files), {"retry.py", "worker.py", "queue.py", "notes.md", "runner.py"})
        entry = self.store.load_session_registry()["sessions"]["example-session"]
        self.assertIn("RetryPolicy", entry["topic_keywords"])
        self.assertIn("runner.py", entry["touched_files"])
        self.assertIn("Recovered QueueWorker", entry["rolling_summary"])
        self.assertEqual(entry["turn_count"], 1)
        self.assertEqual(entry["cumulative_tokens"]["total"], 30)


class SessionRoutingTests(IsolatedTelemetryTest):
    def route(self, **overrides) -> dict:
        from session_router import resolve_session_routing

        return resolve_session_routing(**{
            "agent": "codex",
            "workspace": str(self.root),
            "prompt": "Review RetryPolicy in services/retry.py, worker.py and queue.py.",
            "task_title": "RetryPolicy",
            "session_id": "",
            "session_mode": "auto",
            "inherit_run_ids": None,
            "is_session_busy": lambda sid: False,
            **overrides,
        })

    def test_auto_resume_uses_matching_session_and_chain(self) -> None:
        self.record_run()
        result = self.route()
        self.assertEqual(result["route_reason"], "auto_resume")
        self.assertEqual(result["session_id"], "example-session")
        self.assertTrue(result["is_resumed"])
        self.assertTrue(result["chain_id"])

    def test_busy_match_is_skipped(self) -> None:
        self.record_run()
        result = self.route(is_session_busy=lambda sid: sid == "example-session")
        self.assertEqual(result["route_reason"], "busy_skip")
        self.assertEqual(result["session_id"], "")
        self.assertFalse(result["is_resumed"])
        self.assertEqual(result["auto_inherit_run_ids"], [])
        self.record_run(run_id="idle-run", session_id="idle-session")
        self.assertEqual(self.route(is_session_busy=lambda sid: sid == "example-session")["session_id"], "idle-session")

    def test_over_budget_candidates_handoff(self) -> None:
        from session_router import AUTO_RESUME_MAX_TOKENS, AUTO_RESUME_MAX_TURNS

        self.record_run()
        for updated in (
            {"turn_count": AUTO_RESUME_MAX_TURNS},
            {"last_active_at": (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()},
            {"cumulative_tokens": {"total": AUTO_RESUME_MAX_TOKENS}},
        ):
            with self.subTest(updated=updated):
                registry = self.store.load_session_registry()
                original = registry["sessions"]["example-session"]
                registry["sessions"]["example-session"] = {**original, **updated}
                self.store.save_session_registry(registry)
                result = self.route()
                self.assertEqual(result["route_reason"], "auto_handoff")
                self.assertEqual(result["session_id"], "")
                self.assertEqual(result["auto_inherit_run_ids"], ["example-run"])
                self.assertEqual(result["chain_id"], original["chain_id"])
                registry["sessions"]["example-session"] = original
                self.store.save_session_registry(registry)

    def test_cross_engine_handoff_and_explicit_resume(self) -> None:
        self.record_run(agent="dsh")
        automatic = self.route()
        explicit_cross = self.route(session_id="example-session", session_mode="resume")
        self.assertEqual(automatic, explicit_cross)
        self.assertEqual(automatic["route_reason"], "auto_handoff")
        self.assertEqual(automatic["auto_inherit_run_ids"], ["example-run"])
        self.assertEqual(self.route(inherit_run_ids=["custom"])["route_reason"], "new")
        for selected in ("", "example-session"):
            explicit_same = self.route(agent="dsh", session_id=selected, session_mode="resume")
            self.assertEqual(explicit_same["route_reason"], "explicit")
            self.assertEqual(explicit_same["session_id"], "example-session")

    def test_new_mode_and_unmatched_auto(self) -> None:
        self.assertEqual(self.route()["route_reason"], "new")
        self.record_run()
        self.assertEqual(self.route(session_id="example-session", session_mode="new")["route_reason"], "new")
        self.assertEqual(self.route(prompt="Hello", task_title="")["route_reason"], "new")
        with self.assertRaisesRegex(ValueError, "Invalid session_mode"):
            self.route(session_mode="invalid")

    def test_pinned_session_precedes_topic_matching(self) -> None:
        self.record_run()
        self.store.set_pinned_session("codex", "example-session")
        self.assertEqual(self.store.get_pinned_session("codex"), "example-session")
        self.assertEqual(self.route(prompt="Hello", task_title="")["route_reason"], "pinned")
        self.assertEqual(self.route(is_session_busy=lambda sid: True)["route_reason"], "busy_skip")
        self.store.set_pinned_session("codex", "")
        self.assertEqual(self.store.get_pinned_session("codex"), "")

    def test_handoff_accepts_deduplicated_archived_runs(self) -> None:
        from session_router import append_handoff_to_prompt, build_inherited_memory_block, normalize_inherit_run_ids

        self.record_run()
        self.store.init_plan("Follow up", ["Check results"])
        self.assertEqual(normalize_inherit_run_ids(" example-run, ,example-run "), ["example-run"])
        handoff, ids = build_inherited_memory_block(["example-run", "missing-run"], False)
        self.assertEqual(ids, ["example-run"])
        self.assertIn("Confirmed the retry policy", handoff)
        self.assertTrue(append_handoff_to_prompt("Continue", handoff).startswith("Continue\n\n---\n\n"))
