"""Replay scheduler boundaries with a clock, fake services, and live issue excerpts."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from dispatcher import Dispatcher
from github import BOT, OWNER
from state import initial
from test_git_flow import Host, Sessions

DEPS = json.loads(Path(__file__).with_name("fixtures").joinpath("dependencies.json").read_text())


class Repo:
    def __init__(self):
        self.branch = "dev"
        self.branches = {"dev": "0" * 40}
        self.clean = True

    def check_origin(self):
        pass

    def start(self, branch):
        self.branch = branch
        self.branches[branch] = self.branches["dev"]
        return self.branches[branch]

    def snapshot(self):
        return dict(
            branch=self.branch,
            head=self.branches[self.branch],
            clean=self.clean,
            operation=False,
            files=[],
            fingerprint="abc",
        )

    def switch(self, branch, sha):
        if self.branches[branch] != sha:
            raise RuntimeError("drift")
        self.branch = branch

    def adopt(self, branch, sha):
        self.branch = branch
        self.branches[branch] = sha

    def remote(self, branch):
        return self.branches.get(branch)


class GitHub(Host):
    def __init__(self):
        super().__init__()
        self.check = {"status": "pending"}
        self.promoted = []
        self.fake_ready = set()

    def merged(self, n, expected=None):
        return n in self.proofs and (not expected or n in self.pulls[expected]["linked"])

    def checks(self, n, sha):
        assert self.pulls[n]["sha"] == sha
        return self.check

    def ready(self, n, sha):
        assert self.check["status"] == "green" and self.pulls[n]["sha"] == sha
        self.promoted.append(n)
        self.pulls[n]["draft"] = False

    def ticket(self, n):
        return None if n in self.fake_ready else super().ticket(n)

    def by_branch(self, branch):
        return [k for k, p in self.pulls.items() if p["branch"] == branch]


class Flow(unittest.TestCase):
    def setUp(self):
        self.s = initial()
        self.s["paused"] = False
        self.g = GitHub()
        self.git = Repo()
        self.a = Sessions(self.git)
        self.a.logs = Mock(return_value=1)
        self.preview = Mock()
        self.preview.status.return_value = "ready"
        self.c = dict(idle_grace=1, preview_timeout=160, ci_timeout=180)
        self.make()

    def make(self):
        self.d = Dispatcher(
            self.s, lambda: None, self.g, self.git, self.a, self.preview, self.c, self.g.now
        )

    def tick(self):
        self.g.now += 60
        self.make()
        self.d.tick()
        self.assertLessEqual(sum(r["phase"] == "running" for r in self.s["runs"].values()), 1)
        return self.s["owner"]

    def start(self, n=103, title="Example", body="## 相依\n"):
        self.g.add(n, title)
        self.g.rows[n]["body"] = body
        key = self.tick()
        self.assertIsNotNone(key)
        return self.s["runs"][key]

    def pr(self, r, gate=None):
        n = r["issue"] + 500
        self.git.branches[r["branch"]] = f"{self.g.now:040x}"
        self.g.pulls[n] = dict(
            number=n,
            author=BOT,
            linked=[r["issue"]],
            state="open",
            draft=not r.get("green"),
            branch=r["branch"],
            sha=self.git.remote(r["branch"]),
        )
        self.d.report(r["id"], "checkpoint" if gate else "pr", pr=n, gate=gate)
        self.a.busy = None
        self.tick()
        return n

    def approve(self, n, text="/prototype-ok", **overrides):
        reviews = self.g.reviews_by_pr.setdefault(n, [])
        x = dict(
            id=len(reviews) + 1,
            body=text,
            state="COMMENTED",
            author=OWNER,
            edited=False,
            sha=self.g.pulls[n]["sha"],
            submitted=self.g.now,
        )
        reviews.append(dict(x, **overrides))

    def ask(self, r):
        data = dict(
            issue=r["issue"],
            run=r["id"],
            revision=r["sha"],
            kind="decision",
            question="規則？",
            evidence="未定",
            impact="驗收",
            suggested="維持原規格",
        )
        ticket = self.d.report(r["id"], "ask", data=data)["ticket"]
        self.assertEqual(self.d.report(r["id"], "ask", data=data)["ticket"], ticket)
        self.a.busy = None
        self.tick()
        return ticket

    def decide(self, r, result="continue", child=None):
        n = r["issue"]
        self.g.now += 5
        suffix = f" child={child}" if child else ""
        self.g.comment(
            n, f"<!-- stds:decision ticket={r['ticket']} result={result}{suffix} -->\n照辦", OWNER
        )

    def test_actual_stage_dependency_pair(self):
        self.g.add(93, ready=False)
        self.g.rows[93]["state"] = "closed"
        self.g.proofs.add(93)
        self.g.add(99)
        self.g.rows[99]["body"] = DEPS["99"]
        r = self.start(97, "清單（原型走查）", DEPS["97"])
        n = self.pr(r, "prototype")
        self.assertIsNone(self.tick())
        self.approve(n)
        second = self.tick()
        self.assertEqual(self.s["runs"][second]["issue"], 99)
        self.assertEqual(r["pending"], ["#99 merged"])
        self.assertEqual(r["phase"], "deps")

    def test_actual_eight_no_backend_yet(self):
        for i in range(104, 112):
            with self.subTest(issue=i):
                self.setUp()
                self.g.add(i, "原型走查")
                self.g.rows[i]["body"] = DEPS[str(i)]
                import deps

                for ref in deps.parse(DEPS[str(i)])["merged"]:
                    self.g.add(ref, ready=False)
                    self.g.rows[ref]["state"] = "closed"
                    self.g.proofs.add(ref)
                r = self.s["runs"][self.tick()]
                self.approve(self.pr(r, "prototype"))
                self.assertIsNone(self.tick())
                self.assertEqual(r["pending"], ["missing Resume-after"])
                self.assertFalse(self.a.resumed)

    def test_test_approval_without_resume_after(self):
        r = self.start(body="## 等級\nhard（domain）\n## 規則編號\nABC-123")
        self.assertEqual(r["required"], "tests")
        with self.assertRaises(ValueError):
            self.pr(r)
        n = self.pr(r, "tests")
        for kw in (
            dict(author=BOT),
            dict(sha="9" * 40),
            dict(edited=True),
            dict(state="PENDING"),
            dict(state="APPROVED"),
            dict(state="DISMISSED"),
            dict(submitted=1),
        ):
            self.approve(n, "/tests-ok", **kw)
        self.approve(n)
        self.assertIsNone(self.tick())
        self.approve(n, "/tests-ok")
        self.assertEqual(self.tick(), r["id"])
        self.assertEqual(len(self.a.resumed), 1)
        self.pr(r)
        self.g.check = {"status": "green"}
        self.tick()
        self.assertEqual(r["phase"], "review")

    def test_approval_does_not_override_later_rejection(self):
        r = self.start(title="原型走查")
        n = self.pr(r, "prototype")
        self.approve(n)
        self.approve(n, "fix", state="CHANGES_REQUESTED")
        self.tick()
        self.assertNotIn("prototype", r)
        self.assertEqual(self.s["owner"], r["id"])
        self.assertIn("requested changes", self.a.resumed[-1][1])
        self.pr(r, "prototype")
        self.assertIsNone(self.tick())
        self.assertEqual(r["phase"], "owner")

    def test_owner_is_assigned_only_on_their_turn(self):
        r = self.start(title="原型走查")
        self.assertEqual(self.g.assigned, [])
        n = self.pr(r, "prototype")
        self.tick()
        self.assertEqual(self.g.assigned, [(103, True)])
        self.approve(n, "fix", state="CHANGES_REQUESTED")
        self.tick()
        self.assertEqual(self.g.assigned[1:], [(103, False)])
        self.pr(r, "prototype")
        self.assertEqual(self.g.assigned[2:], [(103, True)])

    def test_review_failure_notifies_again_and_merge_clears(self):
        for merged_by, expected in ((OWNER, [False]), (BOT, [False, True])):
            self.setUp()
            r = self.start()
            n = self.pr(r)
            self.assertEqual(self.g.assigned, [])
            self.g.check = {"status": "green"}
            self.tick()
            self.assertEqual(self.g.assigned, [(103, True)])
            self.approve(n, "", state="APPROVED")
            self.g.pulls[n].update(state="merged", by=merged_by)
            self.g.rows[103]["state"] = "closed"
            self.g.proofs.add(103)
            self.tick()
            self.tick()
            self.assertEqual([on for _, on in self.g.assigned[1:]], expected)

    def test_planning_question_does_not_assign(self):
        self.ask(self.start())
        self.tick()
        self.assertEqual(self.g.assigned, [])

    def test_failed_assignment_never_stops_the_run_and_is_retried(self):
        works, self.g.assign = self.g.assign, Mock(side_effect=RuntimeError("down"))
        r = self.start(title="原型走查")
        self.pr(r, "prototype")
        self.assertEqual(r["phase"], "owner")
        self.assertIn("needs-owner", self.g.rows[103]["labels"])
        self.g.assign = works
        self.tick()
        self.assertEqual(self.g.assigned, [(103, True)])

    def test_failed_unassignment_is_retried_after_the_merge(self):
        r = self.start()
        n = self.pr(r)
        self.g.check = {"status": "green"}
        self.tick()
        self.approve(n, "", state="APPROVED")
        self.g.pulls[n].update(state="merged", by=OWNER)
        self.g.rows[103]["state"] = "closed"
        self.g.proofs.add(103)
        works, self.g.assign = self.g.assign, Mock(side_effect=RuntimeError("down"))
        self.tick()
        self.assertEqual(r["phase"], "done")
        self.g.assign = works
        self.tick()
        self.assertEqual(self.g.assigned[-1], (103, False))

    def test_open_question_holds_new_issues_but_not_started_work(self):
        first = self.start(101)
        self.g.add(102)
        self.ask(first)
        self.assertEqual(first["phase"], "planning")
        self.assertIsNone(self.tick())
        self.assertIn("a planning question is open", self.d.probe(102)["reasons"])
        self.decide(first)
        self.assertEqual(self.tick(), first["id"])
        self.pr(first)
        self.assertEqual(self.s["runs"][self.tick()]["issue"], 102)

    def test_open_question_still_lets_a_waiting_run_resume(self):
        waiting = self.start(101, "原型走查")
        n = self.pr(waiting, "prototype")
        asking = self.start(102)
        self.ask(asking)
        self.approve(n, "fix", state="CHANGES_REQUESTED")
        self.assertEqual(self.tick(), waiting["id"])

    def test_before_decision_frees_its_prerequisite_despite_the_hold(self):
        parent = self.start(101)
        self.ask(parent)
        self.g.add(105)
        self.assertIsNone(self.tick())
        self.decide(parent, "before", 105)
        child = self.s["runs"][self.tick()]
        self.assertEqual((child["issue"], parent["phase"]), (105, "deps"))

    def test_blocked_question_keeps_the_checkout_from_waiting_work(self):
        waiting = self.start(101, "原型走查")
        n = self.pr(waiting, "prototype")
        asking = self.start(102)
        self.git.clean = False
        self.ask(asking)
        self.assertTrue(asking["blocking"])
        self.approve(n, "fix", state="CHANGES_REQUESTED")
        self.assertEqual(self.tick(), asking["id"])
        self.assertFalse(self.a.resumed)

    def test_preview_is_not_held_by_an_open_question(self):
        waiting = self.start(101, "原型走查")
        self.pr(waiting, "prototype")
        self.ask(self.start(102))
        self.d.preview_request(waiting["id"])
        self.tick()
        self.preview.start.assert_called_once()

    def test_cap_two_ci_and_review(self):
        first = self.start(101)
        self.pr(first)
        second = self.start(102)
        self.pr(second)
        self.g.add(103)
        self.assertIsNone(self.tick())
        self.g.check = {"status": "green"}
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.g.promoted), 2)
        self.approve(first["pr"], "", state="CHANGES_REQUESTED")
        self.assertEqual(self.tick(), first["id"])

    def test_missing_ci_has_grace_period(self):
        r = self.start()
        self.pr(r)
        self.g.check = {"status": "skipped"}
        self.tick()
        self.assertEqual(r["phase"], "ci")
        self.g.now += 200
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertFalse(self.g.promoted)

    def test_slow_job_three_repairs(self):
        r = self.start()
        self.pr(r)
        for i in range(4):
            self.g.check = dict(status="failed", failed=["慢段"], key=f"failure {i}")
            self.tick()
            if i < 3:
                self.assertEqual(r["phase"], "running")
                self.pr(r)
        self.assertEqual(r["phase"], "failed")
        self.assertEqual(r["repairs"], {"慢段": 3})
        self.assertFalse(self.g.promoted)

    def test_green_after_scope_change_never_promotes(self):
        r = self.start()
        self.pr(r)
        self.g.rows[103]["title"] = "changed"
        self.g.check = {"status": "green"}
        self.tick()
        self.assertFalse(self.g.promoted)
        self.assertEqual(r["phase"], "failed")

    def test_owner_merge_proof(self):
        for approved, by, expected in [
            (True, OWNER, "done"),
            (False, OWNER, "failed"),
            (True, BOT, "failed"),
        ]:
            self.setUp()
            r = self.start()
            n = self.pr(r)
            self.g.check = {"status": "green"}
            self.tick()
            self.assertEqual(len(self.g.promoted), 1)
            if approved:
                self.approve(n, "", state="APPROVED")
            self.g.pulls[n].update(state="merged", by=by)
            self.g.rows[103]["state"] = "closed"
            self.g.add(104)
            self.g.proofs.add(103)
            self.tick()
            self.assertEqual(r["phase"], expected)
            self.assertEqual(bool(self.s["halt"]), expected == "failed")
            if expected == "failed":
                self.assertIsNone(self.s["owner"])

    def merged_before_issue_closes(self):
        r = self.start()
        n = self.pr(r)
        self.g.check = {"status": "green"}
        self.tick()
        self.approve(n, "", state="APPROVED")
        self.g.pulls[n].update(state="merged", by=OWNER)
        self.tick()
        self.assertEqual(r["phase"], "review")
        self.assertFalse(self.s["halt"])
        return r

    def test_merge_seen_before_issue_closes(self):
        r = self.merged_before_issue_closes()
        self.g.rows[103]["state"] = "closed"  # closed, but its closing event still lags
        self.tick()
        self.assertEqual(r["phase"], "review")
        self.g.proofs.add(103)
        self.g.add(104)
        self.tick()
        self.assertEqual(r["phase"], "done")
        self.assertFalse(self.s["halt"])
        self.assertEqual(self.s["runs"][self.tick()]["issue"], 104)

    def test_merge_without_closing_proof_still_halts(self):
        r = self.merged_before_issue_closes()
        for _ in range(4):
            self.tick()
            self.assertEqual(r["phase"], "review")
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertEqual(self.s["halt"], [r["id"]])

    def test_failed_turn_continues_once_then_reports_failure(self):
        r = self.start()
        self.a.errors.add(r["id"])
        self.a.busy = None
        self.tick()
        self.assertEqual(r["phase"], "running")
        self.assertIn("ended with an error", self.a.resumed[0][1])
        self.a.busy = None
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertIn("coordinator turn failed", r["error"])
        self.assertFalse(r["blocking"])
        self.assertIn("failed", self.g.rows[103]["labels"])
        self.assertEqual(len(self.a.resumed), 1)

    def test_failed_turn_with_unsaved_work_keeps_checkout(self):
        r = self.start()
        self.a.errors.add(r["id"])
        self.a.busy = None
        self.git.clean = False
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertTrue(r["blocking"])
        self.assertEqual(self.s["owner"], r["id"])
        self.assertFalse(self.a.resumed)

    def test_missing_report_once_no_false_delivery(self):
        r = self.start()
        self.a.busy = None
        self.tick()
        self.a.busy = None
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertEqual(len(self.a.resumed), 1)

    def test_no_repeated_launch_on_uncertain_response(self):
        self.g.add(102)
        real = self.a.start

        def timeout(r):
            real(r)
            raise RuntimeError("timeout")

        self.a.start = timeout
        with self.assertRaises(RuntimeError):
            self.tick()
        self.tick()
        self.assertEqual(len(self.a.opened), 1)
        self.assertEqual(self.s["runs"][self.s["owner"]]["phase"], "running")

    def test_two_tickets_no_replay_and_invalid_once(self):
        r = self.start()
        first = self.ask(r)
        self.decide(r)
        self.g.messages[103][-1]["edited"] = True
        self.tick()
        self.tick()
        self.assertEqual(len(self.g.messages[103]), 3)
        self.decide(r)
        self.tick()
        next_ticket = self.ask(r)
        self.assertNotEqual(first, next_ticket)
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.a.resumed), 1)

    def test_before_child_must_have_separate_ready(self):
        r = self.start()
        self.ask(r)
        self.g.add(104, ready=False)
        self.decide(r, "before", 104)
        self.tick()
        self.assertIsNone(self.tick())
        self.g.rows[104]["labels"] = ["ready"]
        other = self.tick()
        self.assertNotEqual(other, r["id"])
        self.assertEqual(self.s["runs"][other]["issue"], 104)
        self.assertFalse(self.a.resumed)

    def test_paused_decision_rechecked(self):
        r = self.start()
        self.ask(r)
        self.decide(r)
        self.s["paused"] = True
        self.tick()
        self.assertIn("decision", r)
        self.g.messages[103][-1]["body"] += "後來改的內容"
        self.s["paused"] = False
        self.assertIsNone(self.tick())
        self.assertEqual(r["phase"], "failed")

    def test_preview_holds_until_review(self):
        r = self.start(title="原型走查")
        n = self.pr(r, "prototype")
        self.g.add(104)
        self.d.preview_request(r["id"])
        self.tick()
        self.preview.start.assert_called_once()
        self.tick()
        self.assertEqual(self.s["preview"]["status"], "ready")
        self.assertEqual(len(self.a.opened), 1)
        self.approve(n)
        self.tick()
        self.preview.stop.assert_called_once()
        self.assertIsNone(self.s["preview"])
        self.assertEqual(r["phase"], "deps")
        self.assertEqual(len(self.a.opened), 2)

    def test_preview_timeout_dirty(self):
        r = self.start(title="原型走查")
        self.pr(r, "prototype")
        self.d.preview_request(r["id"])
        self.tick()
        self.git.clean = False
        self.g.now += 7200
        self.tick()
        self.assertTrue(r["blocking"])
        self.assertEqual(r["phase"], "failed")
        self.assertEqual(self.s["owner"], r["id"])
        self.preview.stop.assert_called_once()

    def test_pause_no_new_issue_or_preview(self):
        self.s["paused"] = True
        self.g.add(102)
        self.assertIsNone(self.tick())
        self.assertFalse(self.a.opened)

    def test_invalid_ready_and_cycle_do_not_block_independent(self):
        self.g.add(95)
        self.g.fake_ready.add(95)
        for i in (96, 97):
            self.g.add(i)
            self.g.rows[i]["body"] += f"Depends-on: #{193 - i} merged"
        r = self.start(98)
        self.assertEqual(r["issue"], 98)
        self.assertEqual(self.g.rows[95]["labels"], ["ready"])
        self.assertEqual(self.g.rows[96]["labels"], ["failed"])

    def test_adopt_after_update_requires_new_review(self):
        r = self.start(title="原型走查")
        n = self.pr(r, "prototype")
        self.approve(n)
        self.tick()
        self.g.pulls[n]["sha"] = "7" * 40
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.d.rescue(r["id"], True)
        self.assertIsNone(self.tick())
        self.assertEqual(r["phase"], "owner")
        self.assertNotIn("prototype", r)

    def test_probe_has_no_side_effects(self):
        self.g.add(103)
        saved = deepcopy(self.s)
        self.assertTrue(self.d.probe(103)["eligible"])
        self.assertEqual(saved, self.s)
        self.assertFalse(self.a.opened)
        self.assertEqual(self.g.rows[103]["labels"], ["ready"])

    def test_before_waits_for_parent_proof_and_resumes_original(self):
        r = self.start()
        self.ask(r)
        self.g.add(105, ready=False)
        self.decide(r, "before", 105)
        self.assertIsNone(self.tick())
        self.g.rows[105]["state"] = "closed"
        self.assertIsNone(self.tick())
        self.g.proofs.add(105)
        self.assertEqual(self.tick(), r["id"])
        self.assertIn("Prerequisite merged", self.a.resumed[-1][1])

    def test_followup_child_never_inherits_ready(self):
        r = self.start()
        self.ask(r)
        self.g.add(109, ready=False)
        self.decide(r, "followup", 109)
        self.assertEqual(self.tick(), r["id"])
        self.assertEqual(self.g.rows[109]["labels"], [])

    def test_ready_label_is_single_use_across_drop(self):
        r = self.start()
        self.a.busy = None
        self.d.rescue(r["id"], False)
        self.g.rows[103]["labels"] = ["ready"]
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.a.opened), 1)

    def test_real_pair_waits_for_both_backends(self):
        self.g.add(97, ready=False)
        self.g.rows[97]["state"] = "closed"
        self.g.proofs.add(97)
        for n in (100, 101):
            self.g.add(n, ready=False)
        r = self.start(98, "原型走查", DEPS["98"])
        self.approve(self.pr(r, "prototype"))
        self.assertIsNone(self.tick())
        for n in (100, 101):
            self.g.rows[n]["state"] = "closed"
            self.g.proofs.add(n)
            self.assertEqual(self.tick(), None if n == 100 else r["id"])

    def test_wrong_stage_and_same_owner_comment_retreat(self):
        r = self.start(title="原型走查")
        n = self.pr(r, "prototype")
        self.approve(n, "/tests-ok")
        self.assertIsNone(self.tick())
        self.approve(n, "這版還要調整")
        self.assertEqual(self.tick(), r["id"])
        with self.assertRaises(ValueError):
            self.d.report(r["id"], "pr", pr=n)

    def test_preview_fail_clean_checkout_is_released(self):
        r = self.start(title="原型走查")
        self.pr(r, "prototype")
        self.d.preview_request(r["id"])
        self.preview.start.side_effect = RuntimeError("launch failed")
        self.assertIsNone(self.tick())
        self.assertIsNone(self.s["preview"])
        self.assertEqual(r["phase"], "owner")
        self.preview.stop.assert_called_once()

    def test_missing_report_with_draft_requires_agent_confirmation(self):
        r = self.start()
        self.g.pulls[603] = dict(
            number=603,
            author=BOT,
            state="open",
            linked=[103],
            draft=True,
            sha=r["sha"],
            branch=r["branch"],
        )
        self.g.check = {"status": "green"}
        self.a.busy = None
        self.tick()
        self.assertFalse(self.g.promoted)
        self.assertEqual(len(self.a.resumed), 1)
        self.assertIn("Report missing", self.a.resumed[0][1])

    def test_prototype_cannot_edit_scope_while_adding_resume(self):
        r = self.start(title="原型走查")
        self.approve(self.pr(r, "prototype"))
        self.tick()
        self.g.add(120, ready=False)
        self.g.rows[103]["body"] = "## 新條件\n替換全部規格\n## 相依\nResume-after: #120 merged"
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertFalse(self.a.resumed)

    def test_tampered_label_does_not_release_occupied_checkout(self):
        r = self.start()
        self.g.rows[103]["labels"] = ["ready", "unrelated"]
        self.tick()
        self.assertEqual(r["phase"], "failed")
        self.assertTrue(r["blocking"])
        self.assertIn("unrelated", self.g.rows[103]["labels"])
        self.assertEqual(self.s["owner"], r["id"])

    def test_unknown_writer_prevents_overlap(self):
        self.g.add(102)
        self.a.busy = "manual"
        self.assertIsNone(self.tick())
        self.assertFalse(self.a.opened)

    def test_lost_reply_is_not_replayed(self):
        r = self.start()
        self.ask(r)
        self.decide(r)
        self.a.send = Mock(side_effect=RuntimeError("lost reply"))
        with self.assertRaises(RuntimeError):
            self.tick()
        self.tick()
        self.a.send.assert_called_once()
        self.assertEqual(r["phase"], "failed")
        self.assertTrue(r["blocking"])

    def test_lost_comment_receipt_recovers_by_ticket(self):
        real = self.g.comment

        def fail(n, body):
            real(n, body)
            raise RuntimeError("response lost")

        r = self.start()
        self.g.comment = fail
        with self.assertRaises(RuntimeError):
            self.ask(r)
        self.g.comment = real
        self.tick()
        self.assertEqual(r["phase"], "planning")
        self.assertEqual(len(self.g.messages[103]), 1)
