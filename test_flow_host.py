"""The implementation host with real git, the real Paseo adapter and the real command line."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from checkout import RULES, Checkout
from flow.agent import Agent, blank, remote
from paseo import Paseo
from state import locked

ROOT = Path(__file__).resolve().parent
# Just enough of the Paseo 0.21.6 command line, with its state in one file.
PASEO = """#!{python}
import json, os, sys
path = {store!r}
rows = json.load(open(path))
verb, args = sys.argv[1], sys.argv[2:]
if verb == "ls":
    print(json.dumps(rows))
elif verb == "inspect":
    a = next(r for r in rows if r["id"] == args[0])
    print(json.dumps(dict(Id=a["id"], Cwd=a["cwd"], Status=a["status"], PendingPermissions=[])))
elif verb == "run":
    labels = dict(args[i + 1].split("=", 1) for i, x in enumerate(args) if x == "--label")
    row = dict(id="00000000-0000-4000-8000-%012d" % len(rows), cwd=os.getcwd(), labels=labels, status="running", waitingOn=0, said=[args[-1]])
    rows.append(row)
    print(json.dumps(dict(agentId=row["id"], status="created", cwd=row["cwd"])))
elif verb == "send":
    row = next(r for r in rows if r["id"] == args[0])
    row["said"].append(open(args[args.index("--prompt-file") + 1]).read())
    row["status"] = "running"
    print(json.dumps(dict(agentId=row["id"], status="sent")))
json.dump(rows, open(path, "w"))
"""


class HostTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.work, self.origin = self.root / "work", self.root / "origin.git"
        self.git("init", "-q", "--bare", "-b", "dev", str(self.origin), cwd=self.root)
        self.git("clone", "-q", str(self.origin), str(self.work), cwd=self.root)
        for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
            self.git("config", k, v)
        self.git("switch", "-q", "-c", "dev")
        Path(self.work, RULES).parent.mkdir(parents=True)
        self.commit("start", RULES)
        self.git("push", "-q", "-u", "origin", "dev")
        self.store = self.root / "paseo.json"
        self.store.write_text("[]")
        cli = self.root / "paseo"
        cli.write_text(PASEO.format(python=sys.executable, store=str(self.store)))
        cli.chmod(0o700)
        self.c = {"repo": str(self.work), "git": "/usr/bin/git", "origin": str(self.origin), "paseo": str(cli),
                  "command": "/bin/q", "provider": "p", "thinking": "high", "mode": "m"}  # fmt: skip
        self.gh = Mock()

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.work, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, text, name="a.txt"):
        Path(self.work, name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", text)
        return self.git("rev-parse", "HEAD")

    def call(self, op, **data):
        if op in ("start", "resume"):
            data = {"until": 9e9, **data}
        with locked(self.root / "state", blank=blank) as (s, save):
            return remote(Agent(s, save, self.gh, Checkout(self.c), Paseo(self.c), Mock()), op, data)

    def report(self, *a, **k):
        with locked(self.root / "state", blank=blank) as (s, save):
            return Agent(s, save, self.gh, Checkout(self.c), Paseo(self.c), Mock()).report(*a, **k)

    def finish(self):
        rows = json.loads(self.store.read_text())
        for r in rows:
            r["status"] = "idle"
        self.store.write_text(json.dumps(rows))
        return rows

    def test_ask_with_unpushed_work_then_hand_over(self):
        run = "a" * 16
        got = self.call("start", issue=99, run=run, required=None)
        self.assertEqual(self.git("branch", "--show-current"), got["branch"])
        self.assertEqual(self.git("ls-remote", "origin", got["branch"]).split()[0], got["base"])
        self.assertIn("Run ID " + run, self.finish()[0]["said"][0])
        head = self.commit("local only")
        Path(self.work, "a.txt").write_text("unfinished")
        data = dict(
            issue=99,
            run=run,
            revision=head,
            kind="decision",
            question="q",
            evidence="e",
            impact="i",
            suggested="s",
        )
        self.report(run, "ask", data=data)
        seen = self.call("inspect")
        self.assertEqual((seen["checkout"]["clean"], seen["checkout"]["pushed"]), (False, False))
        self.assertIn("refused", self.call("start", issue=100, run="b" * 16, required=None))
        self.call("ack", id=run + "-1")
        Path(self.work, "a.txt").write_text("somebody else")
        self.assertIn("unsure", self.call("resume", run=run, turn=2, kind="decision", comment=5))
        Path(self.work, "a.txt").write_text("unfinished")
        self.assertEqual(self.call("resume", run=run, turn=2, kind="decision", comment=5), {"turn": 2})
        said = self.finish()[0]["said"][-1]
        self.assertIn("comment ID 5", said)
        self.assertIn("a.txt", said)
        # Pushed and clean: another issue may start, and the first can come back later.
        self.commit("done")
        self.git("push", "-q", "origin", "HEAD")
        self.report(run, "fail", reason="x")
        self.assertTrue(self.call("inspect")["checkout"]["pushed"])
        self.call("ack", id=run + "-2")
        other = self.call("start", issue=100, run="b" * 16, required="tests")
        self.assertEqual(self.git("branch", "--show-current"), other["branch"])
        self.finish()
        self.assertIn("refused", self.call("resume", run=run, turn=3, kind="missing"))
        self.report("b" * 16, "fail", reason="x")
        self.call("ack", id="b" * 16 + "-1")
        self.assertEqual(self.call("resume", run=run, turn=3, kind="missing"), {"turn": 3})
        self.assertEqual(self.git("branch", "--show-current"), got["branch"])

    def test_branch_updated_on_github_is_taken_over(self):
        run = "a" * 16
        got = self.call("start", issue=99, run=run, required=None)
        self.finish()
        self.report(run, "fail", reason="x")
        self.call("ack", id=run + "-1")
        elsewhere = self.root / "elsewhere"
        self.git("clone", "-q", "-b", got["branch"], str(self.origin), str(elsewhere), cwd=self.root)
        self.git(
            "-c",
            "user.name=o",
            "-c",
            "user.email=o@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "update",
            cwd=elsewhere,
        )
        self.git("push", "-q", cwd=elsewhere)
        head = self.git("rev-parse", "HEAD", cwd=elsewhere)
        self.assertEqual(self.call("resume", run=run, turn=2, kind="moved", head=head), {"turn": 2})
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_remote_entrance_ignores_everything_but_the_operation(self):
        config = self.root / "agent.toml"
        keys = ("repo", "git", "paseo", "command")
        config.write_text(
            "\n".join(f"{k} = {json.dumps(self.c[k])}" for k in keys) + f'\nstate = "{self.root}/state"\n'
        )

        def ssh(op, text):
            env = {**os.environ, "STDS_AGENT_CONFIG": str(config), "SSH_ORIGINAL_COMMAND": op}
            return subprocess.run([sys.executable, "-B", str(ROOT / "flow/agent.py"), "remote"], input=text, env=env,
                                  capture_output=True, text=True, cwd=self.root)  # fmt: skip

        good = ssh("collect", "{}")
        self.assertEqual((good.returncode, json.loads(good.stdout)), (0, {"reports": []}))
        for op, text in (
            ("collect; id", "{}"),
            ("bash", "{}"),
            ("", "{}"),
            ("collect", '{"x":1}'),
            ("collect", "[]"),
            ("save", "{}"),
        ):
            bad = ssh(op, text)
            self.assertEqual((bad.returncode, list(json.loads(bad.stdout))), (1, ["error"]), op)

    def test_branch_setup_failure_leaves_no_reservation(self):
        with patch.object(Checkout, "start", side_effect=RuntimeError("fetch failed")):
            self.assertIn("refused", self.call("start", issue=99, run="a" * 16, required=None))
        self.assertIn("agent", self.call("start", issue=99, run="a" * 16, required=None))


if __name__ == "__main__":
    unittest.main()
