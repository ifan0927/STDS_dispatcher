"""Offline tests based on @getpaseo/cli 0.21.6 JSON serializers.

The cli/src/commands/agent/ls.test.ts fixture in getpaseo/paseo at
eed4cb7b0d5343afc1d6ece1a7b78b4a1cf60510 distinguishes missing backgroundWork
from a daemon too old to supply waitingOn. No daemon or real agent is used.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from paseo import Paseo, _terminals

ROOT, CHILD, GRAND, OTHER = [f"{n:08d}-0000-4000-8000-000000000000" for n in range(1, 5)]


def row(key=ROOT, path="~/STDS", parent=None, **extra):
    labels = {"stds_issue": "96", "stds_run": "aa11bb22cc33dd44"} if key == ROOT else {}
    if parent:
        labels["paseo.parent-agent-id"] = parent
    return {
        "id": key,
        "shortId": key[:7],
        "cwd": path,
        "labels": labels,
        "status": "idle",
        "waitingOn": 0,
        "archivedAt": None,
        **extra,
    }


class PaseoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "STDS"
        self.repo.mkdir()
        home = patch.dict(
            os.environ, HOME=self.tmp.name, PASEO_AGENT_ID=OTHER, PASEO_WORKSPACE_ID="unrelated"
        )
        home.start()
        self.addCleanup(home.stop)
        self.cfg = dict(
            command="/opt/dispatcher/Q",
            repo=str(self.repo),
            paseo="/opt/bin/paseo",
            provider="claude/claude-opus-5-5",
            thinking="high",
            mode="bypassPermissions",
        )
        self.client = Paseo(self.cfg)
        self.run_data = dict(
            id="aa11bb22cc33dd44",
            issue=96,
            branch="issue/96-aa11bb22",
            agent=ROOT,
            base="a" * 40,
            sha="a" * 40,
        )
        self.rows = [row()]
        self.inspections = {}
        self.calls = []
        self.prompt_path = None
        self.responses = {
            "send": {"agentId": ROOT, "status": "queued"},
            "run": {"agentId": ROOT, "status": "created", "cwd": str(self.repo)},
            "logs": {"agentId": ROOT, "items": [{"body": "private data"}]},
        }
        process = patch("paseo.subprocess.run", side_effect=self.fake_cli)
        self.mock = process.start()
        self.addCleanup(process.stop)

    def fake_cli(self, args, **kwargs):
        self.assertEqual(self.cfg["paseo"], args[0])
        self.assertNotIn("PASEO_AGENT_ID", kwargs["env"])
        self.assertNotIn("PASEO_WORKSPACE_ID", kwargs["env"])
        self.assertFalse(kwargs.get("shell"))
        self.assertIn("--json", args)
        self.assertEqual(self.repo, kwargs["cwd"])
        self.calls.append(args)
        verb = args[1]
        if verb == "ls":
            self.assertEqual(["-a", "-g", "--json"], args[2:])
            result = self.rows
        elif verb == "inspect":
            item = next(a for a in self.rows if a["id"] == args[2])
            result = {
                "Id": args[2],
                "Cwd": os.path.expanduser(item["cwd"]),
                "Status": item["status"],
                "Archived": False,
                "PendingPermissions": [],
            }
            result.update(self.inspections.get(args[2], {}))
        else:
            if verb == "send":
                self.prompt_path = Path(args[args.index("--prompt-file") + 1])
                self.assertEqual(0o600, stat.S_IMODE(self.prompt_path.stat().st_mode))
                self.prompt = self.prompt_path.read_text()
            result = self.responses[verb]
        return subprocess.CompletedProcess(args, 0, json.dumps(result).encode(), b"")

    def test_start_contains_only_verified_context(self):
        run = {**self.run_data, "title": "payload from issue"}
        self.assertEqual(ROOT, self.client.start(run))
        args = self.calls[-1]
        self.assertIn("--no-wait", args)
        self.assertNotIn("--output-schema", args)
        self.assertIn("stds_issue=96", args)
        self.assertIn("stds_run=" + run["id"], args)
        for flag in ("provider", "thinking", "mode"):
            self.assertEqual(self.cfg[flag], args[args.index("--" + flag) + 1])
        for value in (
            "#96",
            run["id"],
            self.cfg["command"],
            run["branch"],
            run["base"],
            "docs/agents/coordinator.md",
        ):
            self.assertIn(value, args[-1])
        self.assertNotIn(run["title"], args[-1])

    def test_start_rejects_untrusted_identifiers_and_mismatched_branch(self):
        for field, value in (
            ("issue", True),
            ("id", "a\nb"),
            ("branch", "dev"),
            ("sha", "b" * 40),
            ("base", "abc"),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                self.client.start({**self.run_data, field: value})
        self.assertFalse(self.calls)

    def test_unknown_delivery_must_not_retry_or_leak(self):
        for outcome in (
            subprocess.TimeoutExpired(["paseo"], 2),
            subprocess.CompletedProcess([], 1, b"private", b"private"),
            subprocess.CompletedProcess([], 0, b"private", b""),
        ):
            self.mock.reset_mock()
            self.mock.side_effect = (outcome,)
            with self.assertRaises(RuntimeError) as exc:
                self.client.start(self.run_data)
            self.assertNotIn("private", str(exc.exception))
            self.assertEqual(1, self.mock.call_count)

    def test_start_rejects_truncated_id_or_wrong_cwd(self):
        for mismatch in (dict(agentId=ROOT[:7]), dict(cwd="/elsewhere"), dict(status="error")):
            self.responses["run"] = {
                **self.responses["run"],
                "agentId": ROOT,
                "cwd": str(self.repo),
                **mismatch,
            }
            with self.assertRaises(RuntimeError):
                self.client.start(self.run_data)

    def test_queue_only_send_private_prompt_and_cleanup(self):
        run = {**self.run_data, "dirty": "f" * 64, "sha": "b" * 40}
        note = '[" M file"]\n$(ignored)'
        self.assertEqual("queued", self.client.send(run, note))
        args = self.calls[-1]
        self.assertEqual("queue", args[args.index("--behavior") + 1])
        self.assertIn("--no-wait", args)
        self.assertEqual(ROOT, args[2])
        self.assertNotIn(note, " ".join(args))
        for word in (run["sha"], run["branch"], "kept uncommitted work", note):
            self.assertIn(word, self.prompt)
        self.assertFalse(self.prompt_path.exists())
        self.responses["send"] = {"agentId": GRAND, "status": "sent"}
        with self.assertRaises(RuntimeError):
            self.client.send(run, note)
        self.assertFalse(self.prompt_path.exists())

    def test_find_matches_cwd_and_both_labels(self):
        self.rows += [row(CHILD), row(OTHER, "/other", labels=row()["labels"])]
        self.assertEqual([ROOT], self.client.find(self.run_data))
        self.assertEqual([], self.client.find({**self.run_data, "issue": 95}))
        self.assertEqual([], self.client.find({**self.run_data, "id": "f" * 16}))
        self.rows.append(row(GRAND, labels=row()["labels"]))
        self.assertEqual([ROOT, GRAND], self.client.find(self.run_data))
        with self.assertRaises(RuntimeError):
            self.client.quiet(self.run_data)
        with self.assertRaises(RuntimeError):
            self.client.send(self.run_data, "do not send")
        self.assertNotIn("send", [a[1] for a in self.calls])

    def test_missing_or_mismatched_identity(self):
        self.rows = []
        self.assertTrue(self.client.quiet())
        for rows in ([], [row(CHILD, labels=row()["labels"])], [row(archivedAt="2026-12-22T10:10:00Z")]):
            self.rows = rows
            with self.assertRaises(RuntimeError):
                self.client.quiet(self.run_data)

    def test_recursive_child_outside_checkout_and_other_local_agent(self):
        self.rows += [
            row(CHILD, "/tmp/worker", ROOT),
            row(GRAND, "/tmp/reviewer", CHILD, status="running"),
        ]
        self.assertFalse(self.client.quiet(self.run_data))
        self.rows[-1]["status"] = "closed"
        self.rows.append(row(OTHER, "/tmp/unrelated", status="running"))
        self.assertTrue(self.client.quiet(self.run_data))
        self.rows[-1]["cwd"] = "~/STDS/frontend"
        self.assertFalse(self.client.quiet())
        self.assertFalse(self.client.quiet(self.run_data))

    def test_busy_activity_and_inconsistent_inspection(self):
        for updates in (
            dict(waitingOn=1),
            dict(backgroundWork={"count": 1, "runningCount": 0}),
            dict(backgroundWork={"count": 0, "runningCount": 1}),
        ):
            self.rows = [row(**updates)]
            self.assertFalse(self.client.quiet(self.run_data))
        self.rows = [row(backgroundWork={"count": 0, "runningCount": 0})]
        self.assertTrue(self.client.quiet(self.run_data))
        for updated in ({"PendingPermissions": [{"id": "x"}]}, {"Status": "running"}):
            self.inspections = {ROOT: updated}
            self.assertFalse(self.client.quiet(self.run_data))
        for updated in ({"Id": CHILD}, {"PendingPermissions": None}, {"Cwd": "/elsewhere"}):
            self.inspections = {ROOT: updated}
            with self.assertRaises(RuntimeError):
                self.client.quiet(self.run_data)

    def test_failed_turn_is_stopped_but_its_background_work_is_not(self):
        self.assertFalse(self.client.errored(self.run_data))
        self.rows += [row(CHILD, parent=ROOT, status="error")]
        self.assertTrue(self.client.quiet(self.run_data))
        self.assertTrue(self.client.quiet())
        self.assertFalse(self.client.errored(self.run_data))  # only the coordinator counts
        self.rows[0]["status"] = "error"
        self.assertTrue(self.client.quiet(self.run_data))
        self.assertTrue(self.client.errored(self.run_data))
        self.rows[1]["backgroundWork"] = {"count": 1, "runningCount": 1}
        self.assertFalse(self.client.quiet(self.run_data))
        self.rows = [row(status="initializing")]
        self.assertFalse(self.client.quiet(self.run_data))

    def test_shape_changes_do_not_free_checkout(self):
        old = row()
        del old["waitingOn"]
        for rows in (
            [old],
            [row(waitingOn=False)],
            [row(backgroundWork={})],
            [row(), row()],
            [row(labels=None)],
            [row(status=None)],
        ):
            self.rows = rows
            with self.assertRaises(RuntimeError):
                self.client.quiet()
        self.rows = [{**old, "archivedAt": "2026-12-22T10:10:00Z", "status": "closed"}]
        self.assertTrue(self.client.quiet())

    def test_logs_return_count_only(self):
        self.assertEqual(1, self.client.logs(self.run_data))
        self.assertEqual(["logs", ROOT, "--tail", "20", "--json"], self.calls[-1][1:])

    def test_worker_appears_while_parent_is_inspected(self):
        def race(args, **kwargs):
            result = self.fake_cli(args, **kwargs)
            if args[1] == "inspect":
                self.rows.append(row(CHILD, "/elsewhere", ROOT, status="running"))
            return result

        self.mock.side_effect = race
        self.assertFalse(self.client.quiet(self.run_data))

    def left(self, *commands):
        """What a Codex session with these terminals looks like, made of real processes."""
        script = (
            "import subprocess, sys\n"
            "p = [subprocess.Popen(c, stdin=subprocess.PIPE, stdout=subprocess.PIPE) for c in eval(sys.argv[1])]\n"
            "print(flush=True)\n"
            "sys.stdin.read()\n"
            "[x.kill() for x in p]\n"
        )
        codex = subprocess.Popen(
            ["/opt/bin/codex", "-c", script, repr(commands)],
            executable=sys.executable,
            env={**os.environ, "PASEO_AGENT_ID": CHILD},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(codex.communicate)
        codex.stdout.readline()
        until = time.time() + 5
        while time.time() < until and not all(
            used or argv == ["bash", "--norc", "--noprofile"] for _, argv, used in _terminals(CHILD)
        ):
            time.sleep(0.02)

    def empty(self, count, pending=(), **extra):
        agent = row(CHILD, backgroundWork={"count": count}, **{"waitingOn": count, **extra})
        with patch.object(self.client, "_call", return_value={"PendingPermissions": list(pending)}):
            return self.client.only_empty_shells(CHILD, agent)

    @unittest.skipUnless(Path("/proc/self/environ").exists(), "needs /proc")
    def test_empty_shells_are_told_from_shells_in_use(self):
        shell = ["bash", "--norc", "--noprofile"]
        self.assertFalse(self.empty(1))  # nothing found, so nothing is known
        self.left(shell, shell)
        self.assertTrue(self.empty(2))
        self.assertFalse(self.empty(3))  # one of them is something else
        self.assertFalse(self.empty(2, pending=[{"id": "x"}]))
        self.assertFalse(self.empty(2, waitingOn=3))
        for status in ("running", "error", "closed"):
            self.assertFalse(self.empty(2, status=status), status)

    @unittest.skipUnless(Path("/proc/self/environ").exists(), "needs /proc")
    def test_a_shell_with_a_program_in_it_is_not_empty(self):
        self.left(["bash", "-c", "sleep 60; true"])
        self.assertFalse(self.empty(1))

    def left_by(self, inspection, **extra):
        with patch.object(self.client, "_call", side_effect=[inspection]):
            return self.client.leftover(CHILD, row(CHILD, **extra))

    @unittest.skipUnless(Path("/proc/self/environ").exists(), "needs /proc")
    def test_what_is_left_is_named_without_its_content(self):
        nothing = {"PendingPermissions": []}
        self.assertIsNone(self.left_by(nothing))
        got = self.left_by({"PendingPermissions": [{"question": "private data"}]})
        self.assertEqual((got["questions"], got["terminals"]), (1, []))
        self.assertNotIn("private data", str(got))
        self.left(["bash", "--norc", "--noprofile"])
        got = self.left_by(nothing, backgroundWork={"count": 1}, waitingOn=1)
        self.assertEqual([x[1:] for x in got["terminals"]], [["bash", False]])
        # A look that fails leaves out the questions and nothing else.
        self.assertEqual(self.left_by(RuntimeError("down"), waitingOn=1)["waiting"], 1)


if __name__ == "__main__":
    unittest.main()
