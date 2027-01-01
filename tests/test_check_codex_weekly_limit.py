import importlib.util
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = REPOSITORY_ROOT / "scripts" / "check-codex-weekly-limit.py"
SPEC = importlib.util.spec_from_file_location("weekly_limit_checker", str(HELPER_PATH))
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


def make_usage(remaining=75, checked_at_epoch=1000, source="fresh"):
    return {
        "status": "success",
        "used_percent": 100 - remaining,
        "remaining_percent": remaining,
        "resets_at": "2026-08-15T09:35:00Z",
        "checked_at": checker.utc_timestamp(checked_at_epoch),
        "checked_at_epoch": checked_at_epoch,
        "source": source,
    }


class WeeklyWindowTests(unittest.TestCase):
    def test_finds_nested_camel_case_window(self):
        result = {
            "rateLimits": {
                "short": {"windowDurationMins": 300},
                "weekly": {
                    "windowDurationMins": 10080,
                    "usedPercent": 37,
                    "resetsAt": 1786786500,
                },
            }
        }
        window = checker.find_weekly_window(result)
        usage = checker.usage_from_window(window, checked_at_epoch=1000)
        self.assertEqual(usage["used_percent"], 37)
        self.assertEqual(usage["remaining_percent"], 63)
        self.assertEqual(usage["resets_at"], "2026-08-15T09:35:00Z")

    def test_finds_snake_case_window_and_fields(self):
        result = {
            "windows": [
                {
                    "window_duration_mins": 10080,
                    "used_percent": 12.5,
                    "resets_at": "2026-08-15T09:35:00Z",
                }
            ]
        }
        usage = checker.usage_from_window(
            checker.find_weekly_window(result), checked_at_epoch=1000
        )
        self.assertEqual(usage["used_percent"], 12.5)
        self.assertEqual(usage["remaining_percent"], 87.5)

    def test_missing_weekly_window_fails_explicitly(self):
        with self.assertRaisesRegex(checker.CheckerError, "seven-day"):
            checker.find_weekly_window({"windows": [{"windowDurationMins": 300}]})

    def test_missing_required_fields_fail_explicitly(self):
        with self.assertRaisesRegex(checker.CheckerError, "usedPercent"):
            checker.usage_from_window(
                {"windowDurationMins": 10080, "resetsAt": 1},
                checked_at_epoch=1000,
            )
        with self.assertRaisesRegex(checker.CheckerError, "resetsAt"):
            checker.usage_from_window(
                {"windowDurationMins": 10080, "usedPercent": 1},
                checked_at_epoch=1000,
            )

    def test_malformed_percentages_fail_explicitly(self):
        for value in (True, "25", -1, 101, float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(checker.CheckerError):
                    checker.usage_from_window(
                        {
                            "windowDurationMins": 10080,
                            "usedPercent": value,
                            "resetsAt": 1,
                        },
                        checked_at_epoch=1000,
                    )

    def test_percentage_calculation_preserves_useful_decimals(self):
        usage = checker.usage_from_window(
            {
                "windowDurationMins": 10080,
                "usedPercent": 33.3,
                "resetsAt": "2026-08-15T09:35:00Z",
            },
            checked_at_epoch=1000,
        )
        self.assertEqual(usage["remaining_percent"], 66.7)


class RecordingInput(io.StringIO):
    def close(self):
        self.flush()


class FakeProcess:
    def __init__(self, output_lines):
        self.stdin = RecordingInput()
        self.stdout = io.StringIO("".join(output_lines))
        self.stderr = io.StringIO()
        self.running = True

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.running = False

    def kill(self):
        self.running = False

    def wait(self, timeout=None):
        self.running = False
        return 0


class AppServerTests(unittest.TestCase):
    def test_fake_app_server_handshake_and_weekly_request(self):
        weekly_result = {
            "rateLimits": {
                "short": {"windowDurationMins": 300},
                "weekly": {
                    "windowDurationMins": 10080,
                    "usedPercent": 40,
                    "resetsAt": "2026-08-15T09:35:00Z",
                },
            }
        }
        process = FakeProcess(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}) + "\n",
                json.dumps({"jsonrpc": "2.0", "method": "notice"}) + "\n",
                json.dumps({"jsonrpc": "2.0", "id": 2, "result": weekly_result})
                + "\n",
            ]
        )
        commands = []

        def popen_factory(command, **kwargs):
            commands.append((command, kwargs))
            return process

        usage = checker.retrieve_weekly_usage(
            codex_executable="/opt/codex",
            popen_factory=popen_factory,
            now_fn=lambda: 1000,
        )
        self.assertEqual(commands[0][0], ["/opt/codex", "app-server", "--stdio"])
        sent = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
        self.assertEqual(
            [message["method"] for message in sent],
            ["initialize", "initialized", "account/rateLimits/read"],
        )
        self.assertEqual(usage["remaining_percent"], 60)

    def test_json_rpc_error_does_not_expose_raw_response(self):
        process = FakeProcess(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {"secret": "must-not-appear"},
                    }
                )
                + "\n"
            ]
        )
        with self.assertRaises(checker.RetrievalError) as context:
            checker.retrieve_weekly_usage(
                codex_executable="codex",
                popen_factory=lambda *args, **kwargs: process,
            )
        self.assertNotIn("must-not-appear", str(context.exception))


class ExecutablePathTests(unittest.TestCase):
    def test_windows_path_from_path_is_preserved(self):
        executable = checker.find_codex_executable(
            which=lambda name: r"C:\Program Files\Codex\codex.exe",
            platform="win32",
        )
        self.assertEqual(executable, r"C:\Program Files\Codex\codex.exe")
        self.assertEqual(
            checker.build_codex_command(executable),
            [r"C:\Program Files\Codex\codex.exe", "app-server", "--stdio"],
        )

    def test_macos_bundled_fallback_is_supported(self):
        executable = checker.find_codex_executable(
            which=lambda name: None,
            platform="darwin",
            isfile=lambda path: True,
            access=lambda path, mode: True,
        )
        self.assertEqual(executable, checker.CODEX_BUNDLED_PATHS[0])

    def test_unix_without_codex_fails(self):
        with self.assertRaises(checker.RetrievalError):
            checker.find_codex_executable(which=lambda name: None, platform="linux")

    def test_hook_config_has_unix_and_windows_commands(self):
        hooks = json.loads((REPOSITORY_ROOT / "hooks" / "hooks.json").read_text())
        for event_name in ("SessionStart", "PreToolUse", "Stop"):
            command = hooks["hooks"][event_name][0]["hooks"][0]
            self.assertIn("${PLUGIN_ROOT}", command["command"])
            self.assertIn("%PLUGIN_ROOT%", command["command_windows"])


class ProjectConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        (self.root / ".git").mkdir()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write_config(self, payload):
        config_path = self.root / checker.CONFIG_RELATIVE_PATH
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(payload), encoding="utf-8")
        return config_path

    def test_absent_configuration_disables_protection(self):
        config = checker.load_guard_config(str(self.root))
        self.assertFalse(config.enabled)
        self.assertIsNone(config.path)

    def test_disabled_configuration_stays_off(self):
        self.write_config(
            {
                "enabled": False,
                "remaining_threshold_percent": 20,
                "check_interval_seconds": 60,
            }
        )
        config = checker.load_guard_config(str(self.root))
        self.assertFalse(config.enabled)
        self.assertEqual(config.threshold, 20)

    def test_disabled_configuration_is_off_even_with_stale_invalid_values(self):
        self.write_config(
            {
                "enabled": False,
                "remaining_threshold_percent": 999,
                "check_interval_seconds": "old-value",
            }
        )
        config = checker.load_guard_config(str(self.root))
        self.assertFalse(config.enabled)
        self.assertIsNone(config.threshold)
        self.assertEqual(
            config.check_interval_seconds, checker.DEFAULT_CHECK_INTERVAL_SECONDS
        )

    def test_enabled_configuration_uses_default_interval(self):
        config_path = self.write_config(
            {"enabled": True, "remaining_threshold_percent": 20}
        )
        nested = self.root / "src" / "nested"
        nested.mkdir(parents=True)
        config = checker.load_guard_config(str(nested))
        self.assertTrue(config.enabled)
        self.assertEqual(config.threshold, 20)
        self.assertEqual(
            config.check_interval_seconds, checker.DEFAULT_CHECK_INTERVAL_SECONDS
        )
        self.assertEqual(config.path, config_path.resolve())

    def test_invalid_thresholds_are_rejected(self):
        for threshold in (-1, 101, True, "20"):
            with self.subTest(threshold=threshold):
                self.write_config(
                    {
                        "enabled": True,
                        "remaining_threshold_percent": threshold,
                    }
                )
                with self.assertRaises(checker.ConfigurationError):
                    checker.load_guard_config(str(self.root))

    def test_enabled_configuration_requires_threshold(self):
        self.write_config({"enabled": True})
        with self.assertRaisesRegex(checker.ConfigurationError, "required"):
            checker.load_guard_config(str(self.root))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_path = Path(self.temporary_directory.name)
        self.config = checker.GuardConfig(True, 20, 300, None)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_fresh_cache_avoids_second_retrieval(self):
        calls = []

        def retrieve():
            calls.append(True)
            return make_usage(remaining=70, checked_at_epoch=1000)

        first = checker.usage_for_hook(
            self.config, self.data_path, retrieve, now_fn=lambda: 1000
        )
        second = checker.usage_for_hook(
            self.config, self.data_path, retrieve, now_fn=lambda: 1100
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["source"], "fresh")
        self.assertEqual(second["source"], "cache")

    def test_expired_cache_is_refreshed(self):
        clock = [1000]
        calls = []

        def retrieve():
            calls.append(clock[0])
            return make_usage(remaining=70, checked_at_epoch=clock[0])

        checker.usage_for_hook(
            self.config, self.data_path, retrieve, now_fn=lambda: clock[0]
        )
        clock[0] = 1301
        checker.usage_for_hook(
            self.config, self.data_path, retrieve, now_fn=lambda: clock[0]
        )
        self.assertEqual(calls, [1000, 1301])

    def test_retrieval_error_keeps_stale_cache_distinct(self):
        cache_path = self.data_path / checker.CACHE_FILENAME
        checker.atomic_write_json(
            cache_path,
            {
                "schema_version": 1,
                "checked_at_epoch": 1000,
                "usage": make_usage(remaining=45, checked_at_epoch=1000),
            },
        )

        def fail():
            raise checker.RetrievalError("app-server unavailable")

        outcome = checker.usage_for_hook(
            self.config, self.data_path, fail, now_fn=lambda: 1400
        )
        self.assertEqual(outcome["status"], "retrieval_error")
        self.assertEqual(outcome["last_known"]["source"], "stale_cache")

    def test_atomic_write_leaves_old_file_when_replace_is_interrupted(self):
        target = self.data_path / "cache.json"
        target.write_text('{"old":true}\n', encoding="utf-8")
        with mock.patch.object(checker.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                checker.atomic_write_json(target, {"new": True})
        self.assertEqual(json.loads(target.read_text()), {"old": True})
        self.assertEqual(list(self.data_path.glob(".cache.json.*.tmp")), [])

    def test_concurrent_checks_share_one_uncorrupted_cache(self):
        calls = []
        calls_lock = threading.Lock()
        results = []
        errors = []

        def retrieve():
            with calls_lock:
                calls.append(True)
            time.sleep(0.05)
            return make_usage(remaining=72, checked_at_epoch=1000)

        def worker():
            try:
                results.append(
                    checker.usage_for_hook(
                        self.config,
                        self.data_path,
                        retrieve,
                        now_fn=lambda: 1000,
                    )
                )
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=worker) for unused in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 6)
        cache = json.loads(
            (self.data_path / checker.CACHE_FILENAME).read_text(encoding="utf-8")
        )
        self.assertEqual(cache["usage"]["remaining_percent"], 72)


class HookTests(unittest.TestCase):
    def setUp(self):
        self.temporary_project = tempfile.TemporaryDirectory()
        self.temporary_data = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_project.name)
        (self.root / ".git").mkdir()
        self.data_path = self.temporary_data.name

    def tearDown(self):
        self.temporary_project.cleanup()
        self.temporary_data.cleanup()

    def write_config(self, enabled=True, threshold=20, interval=300):
        config_path = self.root / checker.CONFIG_RELATIVE_PATH
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(
                {
                    "enabled": enabled,
                    "remaining_threshold_percent": threshold,
                    "check_interval_seconds": interval,
                }
            ),
            encoding="utf-8",
        )

    def event(self, event_name):
        return {
            "session_id": "session-123",
            "cwd": str(self.root),
            "hook_event_name": event_name,
        }

    def test_disabled_configuration_returns_empty_json_for_all_events(self):
        self.write_config(enabled=False)

        def should_not_run():
            self.fail("retriever should not run while protection is disabled")

        for event_name in ("SessionStart", "PreToolUse", "Stop"):
            with self.subTest(event_name=event_name):
                response = checker.handle_hook_event(
                    self.event(event_name), self.data_path, retriever=should_not_run
                )
                self.assertEqual(response, {})
                json.dumps(response)

    def test_session_start_reports_active_guard_with_supported_shape(self):
        self.write_config()
        response = checker.handle_hook_event(
            self.event("SessionStart"),
            self.data_path,
            retriever=lambda: make_usage(remaining=60, checked_at_epoch=1000),
            now_fn=lambda: 1000,
        )
        self.assertEqual(
            set(response),
            {"hookSpecificOutput"},
        )
        specific = response["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "SessionStart")
        self.assertIn("60% remains", specific["additionalContext"])

    def test_pre_tool_allows_when_above_threshold(self):
        self.write_config()
        response = checker.handle_hook_event(
            self.event("PreToolUse"),
            self.data_path,
            retriever=lambda: make_usage(remaining=20.1, checked_at_epoch=1000),
            now_fn=lambda: 1000,
        )
        self.assertEqual(response, {})

    def test_threshold_equality_denies_pre_tool_and_pauses_session(self):
        self.write_config(threshold=20)
        response = checker.handle_hook_event(
            self.event("PreToolUse"),
            self.data_path,
            retriever=lambda: make_usage(remaining=20, checked_at_epoch=1000),
            now_fn=lambda: 1000,
        )
        self.assertEqual(set(response), {"hookSpecificOutput"})
        specific = response["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        reason = specific["permissionDecisionReason"]
        self.assertIn("20% remains", reason)
        self.assertIn("configured 20% threshold", reason)
        self.assertIn("resets at", reason)
        self.assertIn("Stop work and report", reason)

        stop_response = checker.handle_hook_event(
            self.event("Stop"), self.data_path, retriever=lambda: self.fail()
        )
        self.assertEqual(stop_response["continue"], False)
        self.assertEqual(stop_response["stopReason"], reason)
        self.assertEqual(
            set(stop_response), {"continue", "stopReason", "systemMessage"}
        )

    def test_guard_outcome_labels_threshold_equality(self):
        outcome = checker.evaluate_guard_outcome(
            make_usage(remaining=20, checked_at_epoch=1000), 20
        )
        self.assertEqual(outcome["status"], "threshold_reached")
        self.assertEqual(outcome["remaining_threshold_percent"], 20)

    def test_guard_outcome_covers_zero_and_one_hundred_boundaries(self):
        cases = (
            (0, 0, "threshold_reached"),
            (0.1, 0, "success"),
            (100, 100, "threshold_reached"),
        )
        for remaining, threshold, expected_status in cases:
            with self.subTest(remaining=remaining, threshold=threshold):
                outcome = checker.evaluate_guard_outcome(
                    make_usage(remaining=remaining, checked_at_epoch=1000),
                    threshold,
                )
                self.assertEqual(outcome["status"], expected_status)

    def test_session_start_stops_when_below_threshold(self):
        self.write_config(threshold=20)
        response = checker.handle_hook_event(
            self.event("SessionStart"),
            self.data_path,
            retriever=lambda: make_usage(remaining=19.9, checked_at_epoch=1000),
            now_fn=lambda: 1000,
        )
        self.assertEqual(response["continue"], False)
        self.assertIn("19.9% remains", response["stopReason"])

    def test_checker_failure_fails_closed_and_does_not_claim_success(self):
        self.write_config(threshold=25)

        def fail():
            raise checker.RetrievalError("app-server unavailable")

        response = checker.handle_hook_event(
            self.event("PreToolUse"),
            self.data_path,
            retriever=fail,
            now_fn=lambda: 1000,
        )
        specific = response["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")
        reason = specific["permissionDecisionReason"]
        self.assertIn("configured 25% remaining threshold", reason)
        self.assertIn("current usage check failed", reason)
        self.assertNotIn("current usage is", reason)

    def test_invalid_configuration_fails_closed_with_valid_event_json(self):
        self.write_config(threshold=101)
        response = checker.handle_hook_event(
            self.event("PreToolUse"), self.data_path
        )
        specific = response["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("threshold could not be validated", specific["permissionDecisionReason"])
        json.dumps(response)

    def test_hook_cli_emits_one_valid_json_object(self):
        self.write_config(enabled=False)
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = checker.main(
            ["--hook"],
            stdin=io.StringIO(json.dumps(self.event("PreToolUse"))),
            stdout=stdout,
            stderr=stderr,
            environ={"PLUGIN_DATA": self.data_path},
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout.getvalue()), {})
        self.assertEqual(stderr.getvalue(), "")


class CliOutputTests(unittest.TestCase):
    def test_human_output_is_friendly_and_concise(self):
        stdout = io.StringIO()
        exit_code = checker.main(
            [], stdout=stdout, retriever=lambda: make_usage(remaining=63)
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            stdout.getvalue().splitlines(),
            [
                "Codex weekly usage",
                "Used: 37%",
                "Remaining: 63%",
                "Resets: Aug 15, 2026 at 09:35 UTC",
            ],
        )

    def test_json_success_has_only_public_fields(self):
        stdout = io.StringIO()
        exit_code = checker.main(
            ["--json"], stdout=stdout, retriever=lambda: make_usage(remaining=63)
        )
        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["remaining_percent"], 63)
        self.assertNotIn("checked_at_epoch", payload)
        self.assertNotIn("source", payload)

    def test_json_error_is_machine_readable_and_differentiated(self):
        stdout = io.StringIO()

        def fail():
            raise checker.RetrievalError("not signed in")

        exit_code = checker.main(["--json"], stdout=stdout, retriever=fail)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 1)
        self.assertEqual(payload["status"], "retrieval_error")
        self.assertIn("not signed in", payload["error"])


if __name__ == "__main__":
    unittest.main()
