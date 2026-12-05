#!/usr/bin/env python3
"""Unit tests for CineHarbor runtime-bridge."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parent / "runtime-bridge.py"
SPEC = importlib.util.spec_from_file_location("runtime_bridge", MODULE_PATH)
assert SPEC and SPEC.loader
runtime_bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime_bridge)


class RuntimeBridgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_write_status_creates_expected_fields(self) -> None:
        bridge = runtime_bridge.RuntimeBridge(self.root)
        bridge.write_status()

        status_file = self.root / ".runtime" / "status.json"
        self.assertTrue(status_file.exists())
        data = json.loads(status_file.read_text(encoding="utf-8"))
        for key in ("updated_at", "updated_local", "pid", "version", "services", "recent_logs"):
            self.assertIn(key, data)
        self.assertTrue(data["services"][0]["running"])

    def test_handle_reload_unlinks_trigger_and_keeps_running_on_build_failure(self) -> None:
        calls = []

        def fake_runner(cwd, argv, env):
            calls.append((cwd, argv))
            return 1, "simulated compile error"

        bridge = runtime_bridge.RuntimeBridge(self.root, command_runner=fake_runner)
        reload_file = self.root / ".runtime" / "RELOAD"
        reload_file.parent.mkdir(parents=True, exist_ok=True)
        reload_file.write_text(
            json.dumps({"build": True, "restart": True, "target": "core", "reason": "test-fail"}),
            encoding="utf-8",
        )

        result = bridge.handle_reload_trigger()
        self.assertIsNotNone(result)
        self.assertFalse(reload_file.exists())
        self.assertFalse(result["ok"])
        self.assertEqual(result["build_rc"], 1)
        self.assertFalse(result["restarting"])
        self.assertFalse(bridge.should_exit)
        self.assertIn("simulated compile error", result["build_output"])

        result_file = self.root / ".runtime" / "reload-result.json"
        self.assertTrue(result_file.exists())
        self.assertEqual(len(calls), 1)

    def test_handle_reload_sets_exit_flag_on_success_with_restart(self) -> None:
        calls = []

        def fake_runner(cwd, argv, env):
            calls.append((cwd, argv))
            return 0, "ok"

        bridge = runtime_bridge.RuntimeBridge(self.root, command_runner=fake_runner)
        reload_file = self.root / ".runtime" / "RELOAD"
        reload_file.parent.mkdir(parents=True, exist_ok=True)
        reload_file.write_text(
            json.dumps({"build": True, "restart": True, "target": "worker", "reason": "test-pass"}),
            encoding="utf-8",
        )

        result = bridge.handle_reload_trigger()
        self.assertIsNotNone(result)
        self.assertFalse(reload_file.exists())
        self.assertTrue(result["ok"])
        self.assertEqual(result["build_rc"], 0)
        self.assertTrue(result["restarting"])
        self.assertTrue(bridge.should_exit)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
