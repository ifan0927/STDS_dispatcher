"""Exercise actual Git, with no remote access beyond a temporary bare repo."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from checkout import RULES, Checkout


class CheckoutTests(unittest.TestCase):
    branch = "issue/106-0123cdef"
    git = shutil.which("git")

    def run_git(self, *args, root=None):
        return subprocess.check_output(
            [self.git, *args],
            cwd=root or self.root,
            stderr=subprocess.PIPE,
            text=True,
        ).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "work")
        self.root.mkdir()
        self.remote = str(Path(tmp.name, "origin.git"))
        # Ignore the machine's Git config, hook templates, credentials, etc.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["HOME"] = tmp.name
        env["XDG_CONFIG_HOME"] = tmp.name
        self.isolate = patch.dict(os.environ, env, clear=True)
        self.isolate.start()
        self.addCleanup(self.isolate.stop)
        self.run_git("init", "--bare", "-b", "dev", self.remote)
        self.run_git("init", "-b", "dev")
        self.run_git("config", "user.name", "Integration Test")
        self.run_git("config", "user.email", "tester@example.invalid")
        self.run_git("remote", "add", "origin", self.remote)
        self.file = self.root / "tracked"
        self.file.write_text("initial")
        (self.root / RULES).parent.mkdir(parents=True)
        (self.root / RULES).write_text("Sample policy")
        (self.root / ".gitignore").write_text("*.cache\n")
        self.run_git("add", ".")
        self.run_git("commit", "-m", "initial")
        self.run_git("push", "-u", "origin", "dev")
        self.initial = self.run_git("rev-parse", "HEAD")
        self.c = Checkout({"repo": str(self.root), "origin": self.remote, "git": self.git})

    def advance_remote(self, branch):
        clone = self.root.parent / "other-work"
        self.run_git("clone", "-b", branch, self.remote, str(clone))
        self.run_git(
            "-c",
            "user.name=Other",
            "-c",
            "user.email=other@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "remote advance",
            root=clone,
        )
        self.run_git("push", root=clone)
        return self.run_git("rev-parse", "HEAD", root=clone)

    def test_start_from_fresh_dev_then_resume(self):
        tip = self.advance_remote("dev")
        self.run_git("switch", "-c", "old-branch", self.initial)
        self.assertTrue(self.c.has_rules(readonly=True))
        self.assertEqual(self.initial, self.run_git("rev-parse", "origin/dev"))
        self.assertIsNone(self.c.remote(self.branch))
        self.assertEqual(tip, self.c.start(self.branch))
        self.assertEqual(tip, self.run_git("rev-parse", "dev"))
        self.assertEqual(tip, self.c.remote(self.branch))
        self.assertEqual(
            "origin/" + self.branch, self.run_git("rev-parse", "--abbrev-ref", "@{upstream}")
        )
        self.assertEqual(tip, self.c.remote("dev"))
        self.run_git("switch", "dev")
        self.c.switch(self.branch, tip)
        state = self.c.snapshot()
        self.assertEqual((self.branch, tip), (state["branch"], state["head"]))
        self.assertTrue(state["clean"])
        self.assertFalse(state["operation"])
        self.assertEqual([], state["files"])

    def test_unpublished_dev_refuses_to_start_without_moving_checkout(self):
        self.run_git("commit", "--allow-empty", "-m", "unpublished dev")
        self.run_git("switch", "-c", "other", self.initial)
        with self.assertRaisesRegex(RuntimeError, "divergent"):
            self.c.start(self.branch)
        self.assertIsNone(self.c.remote(self.branch))
        self.assertEqual("other", self.c.snapshot()["branch"])

    def test_owner_can_adopt_only_the_requested_fast_forward(self):
        self.c.start(self.branch)
        self.run_git("switch", "dev")
        tip = self.advance_remote(self.branch)
        with self.assertRaises(RuntimeError):
            self.c.adopt(self.branch, self.initial)
        self.assertEqual("dev", self.c.snapshot()["branch"])
        self.assertEqual(tip, self.c.adopt(self.branch, tip))
        self.assertEqual(self.branch, self.c.snapshot()["branch"])
        self.assertEqual(tip, self.c.snapshot()["head"])

    def test_reject_unsafe_adoption(self):
        self.c.start(self.branch)
        self.run_git("commit", "--allow-empty", "-m", "local changes")
        tip = self.advance_remote(self.branch)
        local = self.run_git("rev-parse", "HEAD")
        self.run_git("switch", "dev")
        with self.assertRaisesRegex(RuntimeError, "divergent"):
            self.c.adopt(self.branch, tip)
        self.assertEqual(local, self.run_git("rev-parse", self.branch))
        self.assertEqual("dev", self.c.snapshot()["branch"])
        self.file.write_text("work in progress")
        with self.assertRaisesRegex(RuntimeError, "dirty"):
            self.c.adopt(self.branch, tip)
        self.assertEqual("work in progress", self.file.read_text())

    def test_missing_rules_fails_before_branch_creation(self):
        self.run_git("rm", RULES)
        self.run_git("commit", "-m", "remove policy")
        self.run_git("push")
        self.assertFalse(self.c.has_rules())
        with self.assertRaisesRegex(RuntimeError, "coordinator.md"):
            self.c.start(self.branch)
        self.assertIsNone(self.c.remote(self.branch))
        self.assertEqual("dev", self.c.snapshot()["branch"])

    def test_dirty_preserved_including_untracked(self):
        self.c.start(self.branch)
        self.run_git("switch", "dev")
        self.file.write_text("new")
        other = self.root / "new" / "untracked"
        other.parent.mkdir()
        other.write_text("do not delete")
        state = self.c.snapshot()
        self.assertFalse(state["clean"])
        self.assertEqual([" M tracked", "?? new/"], state["files"])
        with self.assertRaises(RuntimeError):
            self.c.switch(self.branch, self.initial)
        with self.assertRaises(RuntimeError):
            self.c.start("issue/107-12345678")
        self.assertEqual(state, self.c.snapshot())
        self.assertEqual("do not delete", other.read_text())

    def test_fingerprint_distinguishes_index_worktree_untracked_and_links(self):
        def fp():
            return self.c.snapshot()["fingerprint"]

        self.file.write_text("staged implementation A")
        self.run_git("add", "tracked")
        self.file.write_text("unstaged")
        first = fp()
        self.file.write_text("staged implementation B")
        self.run_git("add", "tracked")
        self.file.write_text("unstaged")
        second = fp()
        self.file.write_text("unstage2")
        third = fp()
        nested = self.root / "subdir" / "multi\nline"
        nested.parent.mkdir()
        nested.write_bytes(b"\0A")
        fourth = fp()
        nested.write_bytes(b"\0B")
        fifth = fp()
        nested.chmod(0o755)
        sixth = fp()
        nested.unlink()
        nested.symlink_to("missing-target-A")
        seventh = fp()
        nested.unlink()
        nested.symlink_to("missing-target-B")
        eighth = fp()
        (self.root / "ignored.cache").write_text("cache changed")
        self.assertEqual(eighth, fp())
        self.assertEqual(8, len({first, second, third, fourth, fifth, sixth, seventh, eighth}))
        self.assertNotIn("staged implementation", repr(self.c.snapshot()))

    def test_incomplete_git_operation_and_detached_head(self):
        marker = self.root / ".git" / "MERGE_HEAD"
        marker.write_text(self.initial + "\n")
        self.assertTrue(self.c.snapshot()["operation"])
        with self.assertRaises(RuntimeError):
            self.c.start(self.branch)
        marker.unlink()
        self.run_git("switch", "--detach")
        self.assertEqual("", self.c.snapshot()["branch"])
        with self.assertRaises(RuntimeError):
            self.c.start(self.branch)

    def test_directory_replaced_by_symlink_does_not_read_outside_the_repo(self):
        rules_dir = (self.root / RULES).parent
        external = self.root.parent / "outside"
        rules_dir.rename(external)
        rules_dir.symlink_to(external, target_is_directory=True)
        saved = self.c.snapshot()
        (external / "coordinator.md").write_text("new external content")
        self.assertFalse(saved["clean"])
        self.assertEqual(saved, self.c.snapshot())

    def test_reject_wrong_fetch_or_secondary_push_url(self):
        self.c.check_origin()
        self.run_git("remote", "set-url", "--add", "--push", "origin", self.remote)
        self.run_git("remote", "set-url", "--add", "--push", "origin", self.remote + "-extra")
        with self.assertRaises(RuntimeError):
            self.c.check_origin()
        self.run_git("remote", "set-url", "origin", self.remote + "-other")
        with self.assertRaises(RuntimeError):
            self.c.check_origin()
        live = Checkout({"repo": str(self.root), "git": self.git})
        with self.assertRaises(RuntimeError):
            live.check_origin()

    def test_local_or_remote_drift_refuses_switch(self):
        self.c.start(self.branch)
        self.run_git("commit", "--allow-empty", "-m", "unpublished")
        local = self.run_git("rev-parse", "HEAD")
        self.run_git("switch", "dev")
        for expected in (self.initial, local):
            with self.assertRaises(RuntimeError):
                self.c.switch(self.branch, expected)
            self.assertEqual("dev", self.c.snapshot()["branch"])
        self.assertEqual(local, self.run_git("rev-parse", self.branch))
        self.assertEqual(self.initial, self.c.remote(self.branch))

    def test_no_overwrite_existing_local_branch_or_invalid_branch(self):
        self.run_git("branch", self.branch)
        for name in [self.branch, "dev", "issue/1-a", "--force", "issue/0-12345678"]:
            with self.assertRaises(RuntimeError):
                self.c.start(name)
        self.assertEqual("dev", self.c.snapshot()["branch"])
        self.assertIsNone(self.c.remote(self.branch))

    def test_create_only_push_rejects_even_fast_forward_race(self):
        self.run_git("commit", "--allow-empty", "-m", "new-dev")
        self.run_git("push")
        original = self.c._git

        def inject(*args, **kwargs):
            if args[0] == "push":
                self.run_git("update-ref", "refs/heads/" + self.branch, self.initial, root=self.remote)
            return original(*args, **kwargs)

        with patch.object(self.c, "_git", side_effect=inject):
            with self.assertRaises(RuntimeError):
                self.c.start(self.branch)
        self.assertEqual(self.initial, self.c.remote(self.branch))

    def test_prevents_overwriting_ignored_local_file_on_switch(self):
        self.c.start(self.branch)
        cache = self.root / "ignored.cache"
        cache.write_text("branch data")
        self.run_git("add", "-f", "ignored.cache")
        self.run_git("commit", "-m", "add previously ignored artifact")
        self.run_git("push")
        expected = self.run_git("rev-parse", "HEAD")
        self.run_git("switch", "dev")
        cache.write_text("local data")
        with self.assertRaises(RuntimeError):
            self.c.switch(self.branch, expected)
        self.assertEqual("local data", cache.read_text())
