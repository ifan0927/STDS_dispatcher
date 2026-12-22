"""Exercise the real mixins through a synthetic gh process and a temporary journal."""

import fcntl
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from github import BOT, REPO, GitHub
from state import initial, locked


def response(data=None, status=0, stderr=b""):
    body = b"" if data is None else json.dumps(data).encode()
    return subprocess.CompletedProcess([], status, body, stderr)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.config = {"gh": "/opt/bin/gh", "repo": "/home/agent/STDS"}
        self.gh = GitHub(self.config)
        command = patch("github.subprocess.run")
        self.process = command.start()
        self.addCleanup(command.stop)

    def verify(self):
        self.process.side_effect = [
            response({"login": BOT}),
            response({"full_name": REPO, "default_branch": "dev"}),
        ]
        self.gh.identity()
        self.assertTrue(self.gh.verified)
        self.assertEqual(["user", "repos/" + REPO], [c.args[0][-1] for c in self.process.call_args_list])
        self.process.reset_mock(side_effect=True)

    def test_unverified_rest_and_graph_mutations_rejected(self):
        calls = [
            lambda: self.gh.post("issues/96/comments", {"body": "no"}),
            lambda: self.gh.delete("issues/96/labels/ready"),
            lambda: self.gh.graph("\n mutation($pr:ID!) { change(pr:$pr) }", pr="PR_96"),
            lambda: self.gh.graph("# description\nmutation { change }"),
        ]
        for call in calls:
            with self.assertRaises(RuntimeError):
                call()
        self.process.assert_not_called()

    def test_recheck_invalidates_verified_identity_on_every_failure(self):
        for identity, repo in [
            ({"login": "ifan0927"}, {}),
            ({"login": BOT}, {"full_name": "someone/STDS", "default_branch": "dev"}),
            ({"login": BOT}, {"full_name": REPO, "default_branch": "main"}),
        ]:
            with self.subTest(identity=identity, repo=repo):
                self.process.reset_mock(side_effect=True)
                self.verify()
                self.process.side_effect = [response(identity), response(repo)]
                with self.assertRaises(RuntimeError):
                    self.gh.identity()
                self.assertFalse(self.gh.verified)
                with self.assertRaises(RuntimeError):
                    self.gh.post("issues/96/comments", {"body": "ignore"})

    def test_context_and_comment_body_are_separate(self):
        self.verify()
        body = '規劃確認\n--hostname example.org\n$(ignored) "foo"'
        self.process.return_value = response(
            {"user": {"login": BOT}, "body": body, "id": 10, "created_at": "2026-12-22T01:02:03Z"}
        )
        published = self.gh.comment(96, body)
        self.assertEqual(published["body"], body)
        call = self.process.call_args
        self.assertEqual(
            call.args[0],
            [
                self.config["gh"],
                "api",
                "--hostname",
                "github.com",
                "--method",
                "POST",
                f"repos/{REPO}/issues/96/comments",
                "--input",
                "-",
            ],
        )
        self.assertNotIn("ignored", str(call.args))
        self.assertEqual({"body": body}, json.loads(call.kwargs["input"]))
        self.assertFalse(call.kwargs.get("shell"))
        self.assertEqual(self.config["repo"], call.kwargs["cwd"])
        self.assertEqual("1", call.kwargs["env"]["GH_PROMPT_DISABLED"])
        self.assertEqual("github.com", call.kwargs["env"]["GH_HOST"])
        self.assertGreater(call.kwargs["timeout"], 0)

    def test_label_mutations_confined_to_the_target(self):
        self.verify()
        self.process.side_effect = [response([{"name": "in-progress"}]), response(), response([])]
        self.gh.labels(96, ["ready", "hard"], ["in-progress"])
        first, second, third = self.process.call_args_list
        self.assertIn("GET", first.args[0])
        self.assertIn("DELETE", second.args[0])
        self.assertEqual(f"repos/{REPO}/issues/96/labels/ready", second.args[0][-1])
        self.assertIn("POST", third.args[0])
        self.assertEqual({"labels": ["in-progress"]}, json.loads(third.kwargs["input"]))
        with self.assertRaises(ValueError):
            self.gh.get("/repos/another/repo/issues")

    def test_graph_reads_without_identity_and_authenticated_mutation(self):
        data = {"repository": {"issue": {"number": 96, "editor": {"login": BOT}}}}
        self.process.return_value = response({"data": data})
        self.assertEqual(BOT, self.gh.editor(96))
        call = self.process.call_args
        self.assertIn("graphql", call.args[0])
        sent = json.loads(call.kwargs["input"])
        self.assertTrue(sent["query"].strip().startswith("query"))
        self.assertEqual({"number": 96}, sent["variables"])
        self.process.reset_mock()
        self.verify()
        mutation = "mutation($pr:ID!) { change(pr:$pr) }"
        self.process.return_value = response({"data": {"ok": True}})
        self.assertEqual({"ok": True}, self.gh.graph(mutation, pr="PR_96"))
        self.assertEqual(
            {"query": mutation, "variables": {"pr": "PR_96"}},
            json.loads(self.process.call_args.kwargs["input"]),
        )

    def test_partial_graph_rejected_without_error_text(self):
        for result in (
            None,
            [],
            {"data": None},
            {"data": {"ok": True}, "errors": [{"message": "private"}]},
        ):
            self.process.return_value = response(result)
            with self.assertRaises(RuntimeError) as err:
                self.gh.graph("query { viewer { login } }")
            self.assertNotIn("private", str(err.exception))

    def test_file_exists_encodes_names_at_dev_and_only_404_is_absent(self):
        self.process.side_effect = [
            response({"type": "file"}),
            response({"type": "dir"}),
            response([]),
            response(status=1, stderr=b"gh: Not Found (HTTP 404)"),
            response(status=1, stderr=b"private (HTTP 403)"),
        ]
        self.assertTrue(self.gh.exists("docs/rules/file ?#.md"))
        self.assertEqual(
            f"repos/{REPO}/contents/docs/rules/file%20%3F%23.md?ref=dev",
            self.process.call_args.args[0][-1],
        )
        self.assertFalse(self.gh.exists("docs/rules"))
        self.assertFalse(self.gh.exists("docs/adr"))
        self.assertFalse(self.gh.exists("docs/adr/missing.md"))
        with self.assertRaises(RuntimeError) as err:
            self.gh.exists("docs/adr/forbidden.md")
        self.assertNotIn("private", str(err.exception))

    def test_transport_failure_no_blind_retry_or_stderr_echo(self):
        self.verify()
        for failure in [
            subprocess.TimeoutExpired(["gh"], 35),
            response(status=1, stderr=b"private (HTTP 500)"),
        ]:
            self.process.reset_mock()
            self.process.side_effect = [failure]
            with self.assertRaises(RuntimeError) as err:
                self.gh.post("issues/96/comments", {"body": "private"})
            self.assertNotIn("private", str(err.exception))
            self.process.assert_called_once()

    def test_pages_preserve_existing_query_and_order(self):
        self.process.side_effect = [response(list(range(100))), response([100, 101])]
        self.assertEqual(list(range(102)), self.gh.pages("issues?state=open"))
        calls = self.process.call_args_list
        self.assertEqual(
            [f"repos/{REPO}/issues?state=open&per_page=100&page={p}" for p in (1, 2)],
            [call.args[0][-1] for call in calls],
        )

    def test_jobs_pages_and_empty_terminal_page(self):
        self.process.side_effect = [
            response({"jobs": list(range(100)), "total_count": 100}),
            response({"jobs": [], "total_count": 100}),
        ]
        self.assertEqual(list(range(100)), self.gh.pages("actions/runs/1/jobs", "jobs"))
        self.assertEqual(
            f"repos/{REPO}/actions/runs/1/jobs?per_page=100&page=2", self.process.call_args.args[0][-1]
        )

    def test_malformed_or_truncated_jobs_page_fails(self):
        for page in (None, [], {}, {"jobs": None}, {"jobs": [1], "total_count": 2}):
            self.process.return_value = response(page)
            with self.assertRaises(RuntimeError):
                self.gh.pages("actions/runs/1/jobs", "jobs")


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "private"
        self.path = self.root / "state.json"

    def test_read_only_does_not_create_state_or_commit_mutation(self):
        with locked(self.root, readonly=True) as (state, _):
            self.assertTrue(state["paused"])
            self.assertEqual(initial(), state)
            self.assertFalse(self.root.exists())
        with locked(self.root) as (_, save):
            save()
        with locked(self.root, readonly=True) as (state, save):
            state["paused"] = False
            with self.assertRaises(RuntimeError):
                save()
        self.assertEqual(initial(), json.loads(self.path.read_text()))

    def test_atomic_replacement_private_file_and_new_state_visible(self):
        with locked(self.root) as (state, save):
            save()
            with self.path.open() as old:
                state["owner"] = "aa11bb22cc33dd44"
                state["runs"][state["owner"]] = {"issue": 96, "stage": "等待"}
                save()
                self.assertNotEqual(os.fstat(old.fileno()).st_ino, self.path.stat().st_ino)
                self.assertEqual(initial(), json.load(old))
            self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(self.path.stat().st_mode))
        with locked(self.root, readonly=True) as (persisted, _):
            self.assertEqual(state, persisted)

    def test_failure_before_atomic_replace_keeps_old_state_and_releases_lock(self):
        with self.assertRaises(OSError):
            with locked(self.root) as (state, save):
                save()
                state["paused"] = False
                with patch("state.os.replace", side_effect=OSError("disk full")):
                    save()
        self.assertEqual(initial(), json.loads(self.path.read_text()))
        self.assert_lock(fcntl.LOCK_EX, True)

    def assert_lock(self, op, permitted):
        # Linux flock locks the open file description, so independent open()
        # calls in this process are enough to exercise contention without sleeps.
        other = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            if permitted:
                fcntl.flock(other, op | fcntl.LOCK_NB)
            else:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, op | fcntl.LOCK_NB)
        finally:
            os.close(other)

    def test_readers_share_lock_and_writer_excludes_all_across_replace(self):
        with locked(self.root) as (_, save):
            self.assert_lock(fcntl.LOCK_EX, False)
            save()
            self.assert_lock(fcntl.LOCK_EX, False)
            self.assert_lock(fcntl.LOCK_SH, False)
        with locked(self.root, readonly=True):
            self.assert_lock(fcntl.LOCK_EX, False)
            self.assert_lock(fcntl.LOCK_SH, True)
        self.assert_lock(fcntl.LOCK_EX, True)

    def test_unsafe_directory_rejected(self):
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o750)
        with self.assertRaises(RuntimeError):
            with locked(self.root):
                self.fail("accepted shared state directory")

    def test_invalid_or_legacy_journal_is_not_silently_reset(self):
        self.root.mkdir(mode=0o700)
        for invalid in (
            {**initial(), "version": 2},
            {"version": 3},
            {**initial(), "owner": "missing-run"},
        ):
            self.path.write_text(json.dumps(invalid))
            with self.assertRaises(RuntimeError):
                with locked(self.root):
                    self.fail("accepted invalid journal")
            self.assertEqual(invalid, json.loads(self.path.read_text()))
