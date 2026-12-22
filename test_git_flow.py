"""End-to-end dispatch with a real Git remote and persisted per-command state.

Only GitHub and Paseo are simulated. Each tick/report reopens the on-disk
journal, as separate invocations of the systemd service and Q would do.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import state
from board import LABELS
from checkout import RULES, Checkout
from dispatcher import Dispatcher
from github import BOT, OWNER


class Host:
    def __init__(self):
        self.now = 1800000000
        self.rows = {}
        self.messages = {}
        self.pulls = {}
        self.reviews_by_pr = {}
        self.proofs = set()
        self.assigned = []

    def assign(self, n, on):
        self.assigned.append((n, on))

    def add(self, n, title="Example", ready=True):
        self.rows[n] = dict(
            number=n,
            state="open",
            author=OWNER,
            title=title,
            body="## 相依\n",
            labels=["ready"] if ready else [],
        )

    def identity(self):
        return None

    def exists(self, path):
        return path == RULES

    def board(self):
        return {n: deepcopy(row) for n, row in self.rows.items() if row["state"] == "open"}

    def issue(self, n):
        return deepcopy(self.rows.get(n))

    def label_names(self):
        return LABELS

    def labels(self, n, old, new):
        row = self.rows[n]
        assert set(row["labels"]) & LABELS == old
        row["labels"] = sorted((set(row["labels"]) - old) | new)

    def native(self, n):
        return []

    def ticket(self, n):
        return n + 500 if "ready" in self.rows[n]["labels"] else None

    def linked(self, n):
        return [k for k, p in self.pulls.items() if n in p["linked"]]

    def comment(self, n, body, author=BOT):
        records = self.messages.setdefault(n, [])
        entry = dict(body=body, author=author, id=len(records) + 1, edited=False, created=self.now)
        records.append(entry)
        return deepcopy(entry)

    def comments(self, n):
        return deepcopy(self.messages.get(n, []))

    def editor(self, n):
        return OWNER

    def pr(self, number):
        return deepcopy(self.pulls[number])

    def reviews(self, number):
        return deepcopy(self.reviews_by_pr.get(number, []))

    def merged(self, n):
        return n in self.proofs


class Sessions:
    def __init__(self, checkout):
        self.checkout = checkout
        self.opened = {}
        self.resumed = []
        self.busy = None
        self.errors = set()

    def start(self, run):
        key = run["id"]
        assert self.busy is None and key not in self.opened
        # Validate the pushed ref at the instant the coordinator is launched.
        snap = self.checkout.snapshot()
        assert run["branch"] == snap["branch"] and snap["clean"]
        assert run["base"] == snap["head"] == self.checkout.remote(run["branch"])
        self.opened[key] = "coordinator-" + key
        self.busy = key
        return self.opened[key]

    def find(self, run):
        return [self.opened[run["id"]]]

    def quiet(self, run=None):
        return self.busy is None

    def errored(self, run):
        return run["id"] in self.errors

    def send(self, run, reason):
        assert self.busy is None
        assert self.opened[run["id"]] == run["agent"]
        self.busy = run["id"]
        self.resumed.append((deepcopy(run), reason, self.checkout.snapshot()))


class GitFlowTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            [self.config["git"], *args], cwd=self.work, stderr=subprocess.PIPE, text=True
        ).strip()

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.work = root / "repo"
        self.work.mkdir()
        self.journal = root / "journal"
        self.tracked = self.work / "case"
        self.extra = self.work / "scratch" / "notes.txt"
        self.config = dict(
            git=shutil.which("git"),
            repo=str(self.work),
            origin=str(root / "origin.git"),
            idle_grace=30,
            ci_timeout=900,
            preview_timeout=180,
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(root), XDG_CONFIG_HOME=str(root))
        isolate = patch.dict(os.environ, env, clear=True)
        isolate.start()
        self.addCleanup(isolate.stop)
        self.git("init", "-b", "dev")
        self.git("init", "--bare", "-b", "dev", self.config["origin"])
        self.git("remote", "add", "origin", self.config["origin"])
        self.git("config", "user.name", "Integration")
        self.git("config", "user.email", "dispatch@example.invalid")
        self.tracked.write_text("base")
        (self.work / RULES).parent.mkdir(parents=True)
        (self.work / RULES).write_text("Test coordinator rules")
        self.git("add", ".")
        self.commit("start")
        self.git("push", "-u", "origin", "dev")
        self.checkout = Checkout(self.config)
        self.host = Host()
        self.agents = Sessions(self.checkout)
        with state.locked(self.journal) as (s, save):
            self.assertEqual(s, state.initial())
            s["paused"] = False
            save()

    def commit(self, message):
        self.git("commit", "-am", message)
        return self.git("rev-parse", "HEAD")

    def invoke(self, command="tick", *args, **kwargs):
        self.host.now += 60
        with state.locked(self.journal) as (s, save):
            d = Dispatcher(
                s, save, self.host, self.checkout, self.agents, None, self.config, now=self.host.now
            )
            result = getattr(d, command)(*args, **kwargs)
            save()
        self.s = json.loads((self.journal / "state.json").read_text())
        return result

    def ask(self, key):
        payload = dict(
            issue=self.s["runs"][key]["issue"],
            run=key,
            revision=self.git("rev-parse", "HEAD"),
            kind="decision",
            question="如何處理退款？",
            evidence="規格未定義退款。",
            impact="會影響驗收。",
            suggested="本期不退款。",
        )
        receipt = self.invoke("report", key, "ask", data=payload)
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(self.s["runs"][key]["phase"], "reported")
        self.agents.busy = None
        self.invoke()
        return receipt["ticket"]

    def decide(self, n, ticket):
        self.host.now += 2
        self.host.comment(
            n, f"<!-- stds:decision ticket={ticket} result=continue -->\n照原範圍繼續。", OWNER
        )

    def retain(self):
        self.host.add(106)
        self.host.add(107)
        self.invoke()
        key = self.s["owner"]
        self.tracked.write_text("index version A")
        self.git("add", "case")
        self.tracked.write_text("working version A")
        self.extra.parent.mkdir()
        self.extra.write_text("new version A")
        ticket = self.ask(key)
        snap = self.checkout.snapshot()
        self.assertEqual(self.s["runs"][key]["frozen"], snap)
        self.assertEqual(set(self.host.rows[106]["labels"]), {"needs-planning", "blocking"})
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(len(self.agents.opened), 1)
        return key, ticket, snap

    def test_retain_exact_checkout_and_resume_original_session(self):
        key, ticket, snap = self.retain()
        self.decide(106, ticket)
        self.invoke()
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(self.s["runs"][key]["phase"], "running")
        self.assertFalse(self.s["runs"][key]["blocking"])
        self.assertEqual(self.host.rows[106]["labels"], ["in-progress"])
        self.assertEqual(self.host.rows[107]["labels"], ["ready"])
        self.assertEqual(len(self.agents.resumed), 1)
        run, text, at_send = self.agents.resumed[0]
        self.assertEqual(run["id"], key)
        self.assertEqual(snap, at_send)
        for path in snap["files"]:
            self.assertIn(path, text)
        self.assertNotIn("working version A", text)
        self.assertNotIn("new version A", text)

    def changed(self, kind):
        key, ticket, saved = self.retain()
        if kind == "index":
            self.tracked.write_text("index version B")
            self.git("add", "case")
            self.tracked.write_text("working version A")
        elif kind == "working":
            self.tracked.write_text("working version B")
        else:
            self.extra.write_text("new version B")
        changed = self.checkout.snapshot()
        self.assertEqual(changed["files"], saved["files"])
        self.assertEqual(changed["head"], saved["head"])
        self.assertNotEqual(changed["fingerprint"], saved["fingerprint"])
        self.decide(106, ticket)
        self.invoke()
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(set(self.host.rows[106]["labels"]), {"failed", "blocking"})
        self.assertEqual(self.host.rows[107]["labels"], ["ready"])
        self.assertEqual(self.agents.resumed, [])
        self.assertEqual(self.checkout.snapshot(), changed)

    def test_staged_drift(self):
        self.changed("index")

    def test_unstaged_drift(self):
        self.changed("working")

    def test_nested_untracked_drift(self):
        self.changed("untracked")

    def test_fail_while_worker_active_then_preserve_dirty_tree(self):
        self.host.add(106)
        self.host.add(107)
        self.invoke()
        key = self.s["owner"]
        self.tracked.write_text("reviewer left an unexpected change")
        saved = self.checkout.snapshot()
        self.invoke("report", key, "fail", reason="Unexpected reviewer edit")
        self.invoke()  # Paseo still reports activity, so even fail is deferred.
        self.assertEqual(self.s["runs"][key]["phase"], "reported")
        self.assertEqual(self.s["owner"], key)
        self.agents.busy = None
        self.invoke()
        self.assertEqual(set(self.host.rows[106]["labels"]), {"failed", "blocking"})
        with self.assertRaises(ValueError):
            self.invoke("rescue", key, False)
        self.invoke()
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(self.host.rows[107]["labels"], ["ready"])
        self.assertEqual(saved, self.checkout.snapshot())

    def test_question_holds_new_issues_and_checkout_returns_to_waiting_work(self):
        self.host.add(98, title="原型走查")
        self.host.add(106)
        self.host.add(107)
        self.invoke()
        first = self.s["owner"]
        self.tracked.write_text("prototype")
        saved = self.commit("prototype for 98")
        self.git("push")
        self.host.pulls[200] = dict(
            number=200,
            author=BOT,
            state="open",
            linked=[98],
            draft=True,
            sha=saved,
            branch=self.s["runs"][first]["branch"],
        )
        self.invoke("report", first, "checkpoint", gate="prototype", pr=200)
        self.agents.busy = None
        self.invoke()
        self.invoke()
        second = self.s["owner"]
        self.assertEqual(self.s["runs"][second]["issue"], 106)
        self.assertEqual(self.tracked.read_text(), "base")
        self.ask(second)
        self.invoke()
        # The open question holds the next new issue, not work that has already started.
        self.assertIsNone(self.s["owner"])
        self.assertEqual(self.host.rows[107]["labels"], ["ready"])
        self.host.reviews_by_pr[200] = [
            dict(
                author=OWNER,
                state="CHANGES_REQUESTED",
                sha=saved,
                edited=False,
                id=201,
                body="fix",
                submitted=self.host.now,
            )
        ]
        self.invoke()
        if self.s["owner"] is None:
            self.invoke()
        self.assertEqual(self.s["owner"], first)
        self.assertEqual(len(self.agents.resumed), 1)
        run, _, snap = self.agents.resumed[0]
        self.assertEqual((run["id"], snap["head"]), (first, saved))
        self.assertEqual(snap["branch"], self.s["runs"][first]["branch"])
        self.assertEqual(self.tracked.read_text(), "prototype")
        self.assertEqual(self.host.rows[107]["labels"], ["ready"])

    def test_prototype_waits_for_explicit_dependencies_and_merge_proof(self):
        self.host.add(98, title="原型走查")
        self.host.add(100, ready=False)
        self.invoke()
        key = self.s["owner"]
        self.tracked.write_text("fixed sample data")
        sha = self.commit("prototype")
        self.git("push")
        self.host.pulls[200] = dict(
            number=200,
            author=BOT,
            state="open",
            linked=[98],
            draft=True,
            sha=sha,
            branch=self.s["runs"][key]["branch"],
        )
        self.invoke("report", key, "checkpoint", gate="prototype", pr=200)
        self.agents.busy = None
        self.invoke()
        self.assertEqual(self.host.rows[98]["labels"], ["needs-owner"])
        self.host.reviews_by_pr[200] = [
            dict(
                author=OWNER,
                state="COMMENTED",
                sha=sha,
                edited=False,
                id=201,
                body="/prototype-ok",
                submitted=self.host.now,
            )
        ]
        self.invoke()
        self.assertEqual(self.host.rows[98]["labels"], ["waiting-deps"])
        self.assertIsNone(self.s["owner"])
        self.host.rows[98]["body"] += "Resume-after: #100 merged\n"
        self.invoke()
        self.host.rows[100]["state"] = "closed"
        self.invoke()
        self.assertEqual(self.host.rows[98]["labels"], ["waiting-deps"])
        self.assertFalse(self.agents.resumed)
        self.host.proofs.add(100)
        self.invoke()
        self.assertEqual(self.s["owner"], key)
        self.assertEqual(len(self.agents.resumed), 1)
        run, _, snap = self.agents.resumed[0]
        self.assertEqual((run["id"], run["pr"], snap["head"]), (key, 200, sha))
