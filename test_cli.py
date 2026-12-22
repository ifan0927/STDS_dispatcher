"""CLI entry points use the installed layout but never contact live services."""

import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import gate
import state


class CommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.config = self.base / "config.toml"
        self.journal = self.base / "state"
        self.config.write_text(f'state = "{self.journal}"\nrepo = "{self.base}/STDS"\n')
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        self.mocks.enter_context(patch.object(gate, "CONFIG", self.config))
        self.gh = self.mocks.enter_context(patch.object(gate, "GitHub")).return_value
        self.gh.board.return_value = {}
        self.git = self.mocks.enter_context(patch.object(gate, "Checkout")).return_value
        self.agents = self.mocks.enter_context(patch.object(gate, "Paseo")).return_value
        self.pv = self.mocks.enter_context(patch.object(gate, "Preview")).return_value

    def invoke(self, *args, stdin=""):
        with patch("sys.argv", ["Q", *args]), patch("sys.stdin", io.StringIO(stdin)):
            return gate.run(gate.cli())

    def test_status_readonly_then_pause(self):
        self.assertTrue(self.invoke("status")["paused"])
        self.assertFalse(self.journal.exists())
        self.invoke("unpause")
        self.assertFalse(self.invoke("status")["paused"])
        self.invoke("pause")
        self.assertTrue(self.invoke("status")["paused"])

    def test_config_does_not_override_origin(self):
        self.config.write_text('origin="https://example.invalid"')
        with self.assertRaises(ValueError):
            self.invoke("tick")

    def test_guard_missing_config(self):
        self.config.unlink()
        with self.assertRaises(ValueError):
            self.invoke("unpause")

    def test_doctor_uses_no_state_writes(self):
        from board import LABELS

        self.gh.label_names.return_value = LABELS
        self.gh.exists.return_value = True
        self.agents.quiet.return_value = True
        self.git.snapshot.return_value = {"clean": True, "operation": False}
        self.assertTrue(self.invoke("doctor")["quiet"])
        self.assertFalse(self.journal.exists())
        self.gh.identity.assert_called_once()
        self.gh.label_names.return_value = set()
        with self.assertRaises(ValueError):
            self.invoke("doctor")

    def test_input_over_stdin_and_file(self):
        runner = Mock()
        with patch.object(gate, "Dispatcher", return_value=runner):
            key = "ab" * 8
            data = {"run": key, "question": "中文"}
            self.invoke("ask", stdin=json.dumps(data))
            runner.report.assert_called_with(key, "ask", data=data)
            path = self.base / "failure"
            path.write_text("reviewer wrote a file")
            self.invoke("fail", key, "--file", str(path))
            runner.report.assert_called_with(key, "fail", reason=path.read_text())
            self.invoke("checkpoint", key, "tests", "12")
            runner.report.assert_called_with(key, "checkpoint", pr=12, gate="tests")
            self.invoke("pr", key, "12")
            runner.report.assert_called_with(key, "pr", pr=12, gate=None)
            with self.assertRaises(ValueError):
                self.invoke("fail", key, stdin="")
            with self.assertRaises(ValueError):
                self.invoke("drop", "other")

    def test_preview_wait_releases_lock(self):
        key = "ab" * 8
        with state.locked(self.journal) as (s, save):
            s["runs"][key] = {"id": key, "sha": "1" * 40}
            s["preview"] = {"id": key, "status": "starting"}
            save()
        self.pv.status.side_effect = ["starting", "ready"]
        with patch("gate.time.sleep") as sleeper:
            self.assertEqual(gate.wait_preview(key)["url"], "http://localhost:4200")
            sleeper.assert_called_once()
        with state.locked(self.journal, readonly=True) as (s, _):
            self.assertEqual(s["preview"]["status"], "ready")
