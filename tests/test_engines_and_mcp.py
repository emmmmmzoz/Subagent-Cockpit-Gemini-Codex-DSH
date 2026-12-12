import asyncio
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import launcher
from tests import IsolatedTelemetryTest


class EngineTests(IsolatedTelemetryTest):
    def test_codex_doc_model_pass_through_and_effort_lock(self) -> None:
        from engines import codex
        from server import _prepare_codex_params

        with patch.object(codex, "resolve_codex_exe", return_value="test-codex"):
            for cockpit_model, doc_model, caller_model, expected in (
                ("", "gpt-6.1-sol", "gpt-6.1-sol", "gpt-6.1-sol"),
                ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-sol", "gpt-6.1-sol"),
                ("gpt-6.2-sol", "prose-model", "prose-model", "prose-model"),
                ("prose-model", "prose-model", "prose-model", "prose-model"),
                ("locked-model", "prose-model", "prose-model", "locked-model"),
                ("gpt-6.2-sol", "", "gpt-6.1-sol", "gpt-6.2-sol"),
                ("", "", "", "gpt-6.2-sol"),
            ):
                with self.subTest(cockpit_model=cockpit_model, doc_model=doc_model, caller_model=caller_model):
                    self.store.save_settings({
                        "codex_model": cockpit_model, "codex_doc_model": doc_model,
                        "codex_reasoning_effort": "high",
                    })
                    cfg = _prepare_codex_params(
                        prompt="Write documentation", workspace=str(self.root), model=caller_model,
                        timeout=-1, idle_timeout=-1, reasoning_effort="low", read_only=True,
                        task_title="", step_id="", session_mode="new",
                    )
                    self.assertEqual(cfg["display_model"], expected)
                    self.assertEqual(cfg["cmd"][cfg["cmd"].index("-m") + 1], expected)
                    self.assertEqual(cfg["effort"], "high")
                    self.assertIn('model_reasoning_effort="high"', cfg["cmd"])
            self.store.save_settings({"codex_reasoning_effort": ""})
            cfg = _prepare_codex_params(
                prompt="Write documentation", workspace=str(self.root), model="", timeout=-1,
                idle_timeout=-1, reasoning_effort="low", read_only=True, task_title="", step_id="",
                session_mode="new",
            )
            self.assertEqual(cfg["effort"], "low")

    def test_dsh_cockpit_model_takes_priority_over_caller(self) -> None:
        from engines import dsh
        from server import _prepare_dsh_params

        self.store.save_settings({"dsh_model": "locked-provider/locked-model"})
        with patch.object(dsh, "resolve_dsh_command", return_value=(["test-dsh"], {})):
            cfg = _prepare_dsh_params(
                prompt="Review the project", workspace=str(self.root), permission_mode="read-only",
                session_id="", session_mode="new", timeout=-1, idle_timeout=-1, model="caller-model",
                provider="caller-provider", task_title="", step_id="",
            )
        self.assertEqual(cfg["resolved_model"], "locked-provider/locked-model")
        patch_path = cfg["tmp_patch_path"]
        self.assertEqual(patch_path.parent, self.data_dir)
        self.assertIn('provider: "locked-provider"', patch_path.read_text(encoding="utf-8"))

    def test_codex_resolution_prefers_env_then_config_then_path(self) -> None:
        from engines import codex

        override = self.root / "override-codex"
        override.touch()
        configured = self.root / "configured-codex"
        configured.touch()
        config_dir = Path.home() / ".codex"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text(
            "[mcp_servers.node_repl.env]\n" + f'CODEX_CLI_PATH = "{configured.as_posix()}"\n',
            encoding="utf-8",
        )
        with (
            patch.dict(os.environ, CODEX_CLI_PATH=str(override)),
            patch.object(codex, "_codex_desktop_from_appx", return_value=None),
            patch.object(codex.shutil, "which", return_value="path-codex") as which,
        ):
            self.assertEqual(codex.resolve_codex_exe(), str(override))
            override.unlink()
            self.assertEqual(Path(codex.resolve_codex_exe()), configured)
            configured.unlink()
            self.assertEqual(codex.resolve_codex_exe(), "path-codex")
            which.assert_called_once_with("codex")

    def test_windows_dsh_shim_uses_electron_as_node(self) -> None:
        from engines import dsh

        shim = self.root / "resources/runtime/cli/bin/dsh.cmd"
        shim.parent.mkdir(parents=True)
        shim.touch()
        electron = self.root / "DeepSeek Harness.exe"
        electron.touch()
        with patch.dict(os.environ, DSH_CLI_PATH=str(shim)), patch.object(dsh.sys, "platform", "win32"):
            command, env = dsh.resolve_dsh_command()
        self.assertEqual(command[:2], [str(electron), "--expose-internals"])
        self.assertIn("app.asar", Path(command[2]).parts)
        self.assertEqual(env, {"ELECTRON_RUN_AS_NODE": "1"})

    def test_runner_tracks_live_jobs_and_session_locks(self) -> None:
        from engines import runner

        handle = runner.register_job("run", "codex", "Review", "session")
        self.assertIs(runner.get_job("run"), handle)
        self.assertEqual(runner.live_run_ids(), {"run"})
        self.assertTrue(runner.is_session_busy("session"))
        handle.done_event.set()
        self.assertFalse(runner.is_session_busy("session"))
        lock = runner.get_session_lock("session")
        self.assertIs(lock, runner.get_session_lock("session"))
        with lock:
            self.assertTrue(runner.is_session_busy("session"))
        self.assertEqual(runner.live_run_ids(), set())

    def run_child(self, script: str, on_line, **kwargs):
        from engines.runner import build_subprocess_env, run_streaming_process

        return run_streaming_process(**{
            "cmd": [sys.executable, "-u", "-c", script],
            "prompt": "",
            "cwd": self.root,
            "env": build_subprocess_env(),
            "timeout": 5,
            "idle_timeout": 4,
            "on_stdout_line": on_line,
            **kwargs,
        })

    def test_streaming_process_allows_normal_exit_after_turn_completed(self) -> None:
        completed = threading.Event()
        result = self.run_child(
            "print('completed')", lambda line: completed.set(), turn_completed_event=completed, timeout=None,
        )
        self.assertTrue(completed.is_set())
        self.assertEqual(result, (0, ["completed"], [], ""))

    def test_streaming_process_terminates_after_completion_grace(self) -> None:
        completed = threading.Event()
        code, lines, _, reason = self.run_child(
            "import time; print('completed'); time.sleep(30)",
            lambda line: completed.set(),
            turn_completed_event=completed,
            completion_grace_sec=0.15,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(lines, ["completed"])
        self.assertEqual(reason, "completed_graceful")

    def test_streaming_process_cancels_and_reaps_child(self) -> None:
        cancelled = threading.Event()
        pids = []
        code, lines, _, reason = self.run_child(
            "import time; print('ready'); time.sleep(30)",
            lambda line: cancelled.set(),
            cancel_event=cancelled, on_started=pids.append,
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(lines, ["ready"])
        self.assertEqual(reason, "cancelled")
        self.assertEqual(len(pids), 1)
        self.assertFalse(self.store.is_pid_alive(pids[0]))

    def test_posix_pid_probe_and_group_termination(self) -> None:
        sigkill = getattr(signal, "SIGKILL", 9)
        with (
            patch.object(self.store.sys, "platform", "linux"),
            patch.object(signal, "SIGKILL", sigkill, create=True),
            patch.object(self.store.os, "kill") as kill,
            patch.object(self.store.os, "killpg", create=True) as killpg,
        ):
            self.assertTrue(self.store.is_pid_alive(42))
            kill.assert_called_once_with(42, 0)
            kill.reset_mock()
            self.assertTrue(self.store.kill_process_tree(42))
            killpg.assert_called_once_with(42, sigkill)
            kill.assert_not_called()
            killpg.side_effect = ProcessLookupError
            self.assertTrue(self.store.kill_process_tree(42))
            kill.assert_called_once_with(42, sigkill)

    def test_streaming_process_idle_timeout_and_total_timeout(self) -> None:
        script = "import time; print('ready'); time.sleep(30)"
        with self.subTest("idle"):
            result = self.run_child(script, lambda line: None, idle_timeout=0.25)
            self.assertEqual(result[3], "idle_timeout")
        with self.subTest("total"):
            result = self.run_child(script, lambda line: None, timeout=0.25, idle_timeout=0)
            self.assertEqual(result[3], "total_timeout")

    def test_codex_rate_limit_and_heartbeat_retry_markers(self) -> None:
        from engines import codex
        import server

        for streamed, no_retry in (
            ((1, [], ["429 rate limit"], ""), True),
            ((1, [], ["configuration error"], ""), True),
            ((-1, [], [], "total_timeout"), True),
            ((-1, [], [], "idle_timeout"), False),
        ):
            with (
                self.subTest(streamed=streamed),
                patch.object(codex, "resolve_codex_exe", return_value="test-codex"),
                patch.object(codex, "run_streaming_process", return_value=streamed),
                patch.object(codex, "acquire_codex_slot_and_stagger", return_value=(False, False)),
            ):
                result = server.ask_codex_gpt("Review the project", workspace=str(self.root), session_mode="new")
            self.assertEqual("[NO_AUTO_RETRY" in result, no_retry)


class LauncherTests(IsolatedTelemetryTest):
    def test_launcher_sets_data_dir_and_forwards_remaining_args(self) -> None:
        requested = self.root / "new data"
        args = ["--data-dir", str(requested), "--refresh-usage", "--force"]
        env = {}
        launcher.apply_data_dir(args, env)
        self.assertEqual(env["SUBAGENT_TELEMETRY_DIR"], str(requested))
        with (
            patch.object(sys, "argv", ["launcher.py", *args]),
            patch.object(launcher, "resolve_command", return_value=["python", "server.py"]),
            patch.object(launcher.subprocess, "call", return_value=0) as call,
            self.assertRaises(SystemExit) as done,
        ):
            launcher.main()
        self.assertEqual(done.exception.code, 0)
        self.assertEqual(call.call_args.args[0], ["python", "server.py", *args])
        self.assertEqual(call.call_args.kwargs["env"]["SUBAGENT_TELEMETRY_DIR"], str(self.data_dir))

    def test_interpreter_priority(self) -> None:
        bundled = self.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        server_path = str(self.root / "server.py")
        with (
            patch.object(launcher.importlib.util, "find_spec", return_value=object()) as find,
            patch.object(launcher.shutil, "which", return_value="uv-test") as which,
        ):
            self.assertEqual(launcher.resolve_command(self.root), [str(bundled), server_path])
            find.assert_not_called()
            bundled.unlink()
            self.assertEqual(launcher.resolve_command(self.root), [sys.executable, server_path])
            which.assert_not_called()
            find.return_value = None
            self.assertEqual(launcher.resolve_command(self.root), ["uv-test", "run", "--with", "mcp>=1.6.0", server_path])
            which.return_value = None
            with self.assertRaisesRegex(FileNotFoundError, r"install\.(ps1|sh)"):
                launcher.resolve_command(self.root)

    def test_server_import_applies_data_dir_before_loading_telemetry(self) -> None:
        env = os.environ.copy()
        env.pop("SUBAGENT_TELEMETRY_DIR")
        script = "import server, telemetry_store; print(telemetry_store.TELEMETRY_DIR)"
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", script, "--data-dir", str(self.data_dir)],
            env=env, check=True, capture_output=True, text=True, encoding="utf-8", timeout=15,
            cwd=Path(__file__).resolve().parents[1],
        )
        self.assertEqual(Path(result.stdout.strip()), self.data_dir)


class McpAndCockpitTests(IsolatedTelemetryTest):
    def test_mcp_lists_all_24_tools(self) -> None:
        from server import mcp

        listed = mcp.list_tools()
        if inspect.isawaitable(listed):
            listed = asyncio.run(listed)
        names = {tool.name for tool in listed}
        self.assertEqual(len(listed), 24)
        self.assertEqual(names, {
            "ask_codex_gpt", "start_codex_gpt", "ask_dsh", "start_dsh", "list_active_sessions",
            "get_run_memory", "wait_subagent", "cancel_subagent", "resume_subagent", "get_subagent_settings",
            "set_subagent_settings", "plan_init", "plan_update_step", "get_account_usage", "telemetry_reset",
            "open_cockpit", "cockpit_snapshot", "cockpit_run_detail", "cockpit_save_settings", "cockpit_cancel_run",
            "cockpit_resume_run", "cockpit_resume_session", "cockpit_reset", "cockpit_pin_session",
        })

    def test_session_resume_uses_archive_then_registry_fallback(self) -> None:
        import server

        self.record_run()
        self.store.init_plan("Follow up", ["Verify"])
        with patch.object(server, "start_codex_gpt", return_value=json.dumps({"ok": True, "run_id": "resumed"})) as start:
            archived = server.cockpit_resume_session("example-session", "Continue")
            self.assertEqual(archived.structured_content["resumed_run_id"], "resumed")
            self.assertEqual(start.call_args.kwargs["session_id"], "example-session")
            self.assertEqual(start.call_args.kwargs["prompt"], "Continue")
            (self.store.ARCHIVE_DIR / "example-run.json").unlink()
            resumed = server.cockpit_resume_session("example-session")
            self.assertEqual(resumed.structured_content["resume_error"], "")
            self.assertEqual(start.call_args.kwargs["session_mode"], "resume")
            self.assertEqual(start.call_args.kwargs["model"], "example-model")
            self.assertEqual(start.call_args.kwargs["workspace"], str(self.root))
            self.assertTrue(start.call_args.kwargs["read_only"])
            unknown = server.cockpit_resume_session("unknown")
            self.assertIn("not found", unknown.structured_content["resume_error"])
            self.assertEqual(start.call_count, 2)

    def test_snapshot_truncates_only_bulk_preview_and_includes_session_and_quota(self) -> None:
        import server

        markdown = "\u2713" * 20_000
        self.record_run(final_markdown=markdown)
        self.store.set_pinned_session("codex", "example-session")
        payload = server.cockpit_snapshot(active_run_id="example-run").structured_content
        preview = payload["run_details"]["example-run"]
        self.assertEqual(preview["final_markdown"], markdown[:12_000])
        self.assertTrue(preview["final_markdown_truncated"])
        self.assertEqual(payload["active_run"]["final_markdown"], markdown)
        detail = server.cockpit_run_detail("example-run").structured_content["run"]
        self.assertEqual(detail["final_markdown"], markdown)
        self.assertNotIn("final_markdown_truncated", detail)
        self.assertEqual(payload["recent_sessions"][0]["session_id"], "example-session")
        self.assertEqual(payload["pinned_sessions"]["codex"], "example-session")
        self.assertEqual(payload["quota_alert"], payload["account_usage"]["quota_alert"])

    def test_bulk_run_details_respect_byte_budget_even_for_large_records(self) -> None:
        import server

        self.record_run(run_id="small-run")
        large = self.record_run(run_id="large-run")
        large["prompt"] = "\u2713" * 70_000
        self.store.save_run_detail(large)
        self.assertEqual(set(server._build_cockpit_payload()["run_details"]), {"small-run"})

    def test_web_pin_and_resume_session_handlers(self) -> None:
        import cockpit_web
        import server

        self.record_run()
        handler = object.__new__(cockpit_web.CockpitHandler)
        handler.path = "/api/pin"
        handler._read_json_body = Mock(return_value={"agent": "codex", "session_id": "example-session"})
        handler._send_json = Mock()
        handler.do_POST()
        pinned = handler._send_json.call_args.args[0]
        self.assertEqual(pinned["pinned_sessions"]["codex"], "example-session")
        self.assertEqual(pinned["recent_sessions"][0]["session_id"], "example-session")
        self.assertIn("quota_alert", pinned)

        handler.path = "/api/resume-session"
        handler._read_json_body.return_value = {"session_id": "example-session", "prompt": "Continue"}
        with patch.object(server, "start_codex_gpt", return_value='{"ok": true, "run_id": "resumed"}') as start:
            handler.do_POST()
        self.assertEqual(start.call_args.kwargs["prompt"], "Continue")
        self.assertEqual(handler._send_json.call_args.args[0]["resumed_run_id"], "resumed")


if __name__ == "__main__":
    unittest.main()
