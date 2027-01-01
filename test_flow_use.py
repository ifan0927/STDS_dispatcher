"""What the first rehearsal asked for: how the flow talks to Ifan, and what it settles by itself."""

import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import flowsim
from flow import agent, chat, ctl, hub, mail, rules, spec
from flow.ctl import show
from flow.hub import Facts
from flowcase import HARD, TWO
from target import OWNER
from test_flow_audit import FINDING, Steps


class Use(Steps):
    def conflict(self, pr):
        with self.w.open() as w:
            w["prs"][str(pr)]["conflict"] = w["prs"][str(pr)]["sha"]

    def turns(self, text=""):
        return [m for m in self.mails(text) if m["key"].startswith("turn-")]

    def asked_for(self, pr):
        return [x for x in self.w.read()["log"] if x == f"review {pr}"]

    # A conflict

    def test_a_conflict_goes_back_to_the_implementer(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.conflict(pr)
        self.s.until(lambda: self.log("resume 99 PR"))
        self.assertIn("conflicts with the current base", self.log("resume 99")[0])
        self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        # Another merge can bring a new conflict while the owner has not looked yet.
        self.conflict(pr)
        self.s.until(lambda: len(self.log("resume 99")) == 2)
        self.assertTrue(self.w.read()["prs"][str(pr)]["draft"])
        self.assertFalse(self.alerts())

    def test_a_conflict_that_stays_is_asked_about(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.conflict(pr)
        self.s.until(lambda: self.log("resume 99"))
        r = self.running(99)
        with self.w.open() as w:
            reviewer = [k for k in w["sessions"] if k.startswith("rev")][-1]
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.s.until(lambda: self.mails("合併衝突解不開"))

    # An issue the owner edited while it waited

    def reread(self, text):
        self.s.until(lambda: self.log("resume 99 " + text))
        self.assertIn("read issue #99 again", self.log("resume 99 " + text)[-1])

    def update(self):
        self.edit(99, lambda b: b.replace("可用", "可用且可停用"), OWNER)

    def test_an_approved_checkpoint_says_to_read_the_issue_again(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: self.turns("需要測試先審"))
        self.update()
        self.settle()
        self.review(pr, "COMMENTED", "/tests-ok")
        self.reread("Owner approved tests")

    def test_requested_changes_say_to_read_the_issue_again(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: self.turns("需要測試先審"))
        self.update()
        self.settle()
        self.review(pr, "CHANGES_REQUESTED", "改一下")
        self.reread("Owner requested changes")

    def test_a_final_review_with_an_edited_issue_says_to_read_it_again(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.update()
        self.review(pr, "CHANGES_REQUESTED", "改一下")
        self.reread("Owner requested changes")

    def test_a_missing_report_does_not_ask_for_more_work(self):
        self.assertFalse({"missing", "errored"} & set(agent.REREADS))
        self.assertLessEqual(set(agent.REREADS), set(agent.RESUME))

    # Whose turn it is

    def test_each_turn_sends_one_mail_and_one_review_request(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.settle()
        (m,) = self.turns()
        self.assertIn("#99 需要測試先審：單 99", m["subject"])
        self.assertIn(f"/pull/{pr}/files", m["text"])
        self.assertIn("`/tests-ok`", m["text"])
        self.assertEqual(len(self.asked_for(pr)), 1)
        self.review(pr, "COMMENTED", "/tests-ok")
        self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.settle()
        self.assertEqual(len(self.turns("需要最終審查與合併")), 1)
        self.assertEqual(len(self.asked_for(pr)), 2)
        # Changes asked for and made: the owner is asked again.
        self.review(pr, "CHANGES_REQUESTED", "改")
        self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.settle()
        self.assertEqual(len(self.turns("需要最終審查與合併")), 2)
        self.assertEqual(len(self.asked_for(pr)), 3)

    def test_an_answer_without_effect_is_pointed_out_once(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.review(pr, "COMMENTED", "/test-ok")
        self.s.until(lambda: self.mails("還沒生效"))
        self.settle()
        self.assertEqual(len(self.mails("還沒生效")), 1)
        self.review(pr, "APPROVED")
        self.s.until(lambda: self.mails("先審不看 Approve"))
        self.review(pr, "COMMENTED", "/tests-ok")
        self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.review(pr, "COMMENTED", "請改名")
        self.s.until(lambda: self.mails("只認 `Approve`"))
        self.assertEqual(self.status(99)["state"], "等 Ifan")
        self.approve(pr, 99)
        self.assertEqual(len(self.mails("還沒生效")), 3)

    def test_a_decision_starts_the_planner_without_private_lines(self):
        self.issue(99)
        self.batch(99)
        self.go()
        r = self.running(99)
        with self.s.agent() as a:
            a.report(r["id"], "fail", reason="internal-detail")
        self.stop(99)
        self.s.until(lambda: self.log("rouse"))
        self.settle()
        (line,) = self.log("rouse")
        self.assertIn("#99 需要你決定", line)
        self.assertIn("/issues/99", line)
        self.assertNotIn("internal-detail", line)
        self.assertTrue(self.mails("internal-detail"))
        ticket, _ = self.ticket(99)
        for part in ("event: ask\n", "batch: #900\n", "issue: #99\n", f"ticket: {ticket}\n"):
            self.assertIn(part, line)

    def board_text(self):
        return "".join(self.board())

    def test_something_left_open_starts_the_planner_once(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", title="原型走查：頁面")
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "prototype")
        worker = self.leave_open(True)
        since = flowsim.clock()
        self.s.until(lambda: self.log("rouse"), 200)
        self.assertGreaterEqual(flowsim.clock() - since, 540)
        self.hours(0.1)
        (line,) = self.log("rouse")
        self.assertIn(f"event: busy\nbatch: #900\nissue: #99\npr: #{pr}\n", line)
        self.assertNotIn(worker, line)
        self.assertTrue(self.mails("Claude 會收到通知並追查"))

    def test_an_unreachable_host_starts_the_planner(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        with self.w.open() as w:
            w["down"] = ["ssh", "rouse"]
        self.s.until(lambda: "叫醒 Claude 失敗：連不到實作機" in self.board_text(), 200)
        with self.w.open() as w:
            w["down"] = []
        self.s.until(lambda: "叫醒 Claude 失敗" not in self.board_text())

    def test_a_step_that_keeps_failing_starts_the_planner(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        with patch.object(rules.Engine, "reports", side_effect=rules.StepFailed("secret-detail")):
            self.s.until(lambda: self.log("rouse"), 60)
        (line,) = self.log("rouse")
        self.assertIn("event: fault\nsubject: 讀取回報連續失敗\n", line)
        self.assertNotIn("secret-detail", line)
        self.assertNotIn("None", line)

    def test_only_a_reported_fault_says_when_it_is_over(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        with patch.object(rules.Engine, "reports", side_effect=rules.StepFailed("x")):
            self.settle(2)
        self.settle(3)
        self.assertFalse(self.mails("已恢復"))
        with patch.object(rules.Engine, "reports", side_effect=rules.StepFailed("x")):
            self.s.until(lambda: self.mails("讀取回報連續失敗"), 60)
        self.s.until(lambda: self.mails("已恢復：讀取回報正常了"))
        self.settle(3)
        self.assertEqual(len(self.mails("已恢復")), 1)

    # A flow that works but does nothing

    @patch.object(rules, "STILL", 200)
    def test_a_forgotten_pause_is_mailed_once_after_an_hour(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        self.running(99)
        self.s.request("control", {"op": "pause"})
        self.approve(self.deliver(99), 99)
        self.hours(0.04)
        self.assertFalse(self.mails("派工停住"))
        self.hours(0.1)
        (m,) = self.mails("派工停住")
        self.assertIn("停派原因：已暫停派工", m["text"])
        self.assertIn("單 100：排隊中", m["text"])
        self.assertTrue(m["alert"])

    @patch.object(rules, "STILL", 200)
    def test_waiting_for_the_owner_or_a_long_turn_is_not_a_standstill(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        self.hours(0.08)
        pr = self.deliver(99)
        self.green(pr)
        self.s.until(lambda: self.turns("需要最終審查與合併"))
        self.hours(0.08)
        self.assertFalse(self.mails("派工停住"))

    @patch.object(rules, "STILL", 200)
    def test_checks_that_never_end_are_a_standstill(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.deliver(99)
        self.hours(0.08)
        self.assertIn("等 CI", self.mails("派工停住")[0]["text"])

    def test_a_mail_arrives_after_a_long_outage(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        with self.w.open() as w:
            w["down"] = ["mail"]
        self.question(99)
        self.hours(0.1)
        self.assertFalse(self.mails())
        with self.w.open() as w:
            w["down"] = []
        self.s.until(lambda: self.mails("同名怎麼比"), 60)
        self.settle(20)
        self.assertEqual(len(self.mails("同名怎麼比")), 1)
        self.assertFalse(self.status()["faults"])

    def test_the_offline_mail_names_the_cause(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        with self.w.open() as w:
            w["down"] = ["ssh"]
        self.s.until(lambda: self.mails("連不到實作機"), 200)
        self.assertIn("原因：simulated outage: ssh", self.mails("連不到實作機")[0]["text"])

    def test_waiting_for_quota_assigns_once(self):
        self.issue(99)
        self.batch(99)
        self.script(99, claude=[{"quota": True}], codex=[{}])
        self.go()
        self.deliver(99)
        with patch.object(rules, "QUOTA_RETRY", 30), patch.object(rules, "QUOTA_NOTICE", 120):
            self.hours(0.1)
        self.assertEqual(len(self.mails("等額度超過 1 小時")), 1)
        self.assertEqual(len([x for x in self.log("assign") if x.startswith("assign 99")]), 1)

    def test_normal_work_and_reviews_do_not_start_the_planner(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        self.running(99)
        self.hours(0.3)
        self.assertFalse(self.log("rouse"))
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: self.turns("需要測試先審"))
        self.review(pr, "COMMENTED", "/tests-ok")
        self.deliver(99)
        self.green(pr)
        self.s.until(lambda: self.turns("需要最終審查與合併"))
        self.hours(0.3)
        self.assertEqual(len(self.turns()), 2)
        self.assertNotIn("初步看過", self.turns("需要最終審查與合併")[0]["text"])
        self.assertEqual(len(self.log("rouse")), 1)  # for the tests, not for the final review

    def test_every_submission_of_tests_starts_the_planner_once(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: self.log("rouse"))
        self.hours(1)
        (line,) = self.log("rouse")
        self.assertIn(f"event: tests\nbatch: #900\nissue: #99\npr: #{pr}\nsubject: ", line)
        (m,) = self.turns("需要測試先審")
        self.assertIn("Claude 會先初步看過", m["text"])
        self.review(pr, "CHANGES_REQUESTED", "改一下")
        self.s.until(lambda: self.log("resume 99"))
        self.checkpoint(99, "tests")
        self.s.until(lambda: len(self.log("rouse")) == 2)
        self.settle(5)
        self.assertEqual(len(self.log("rouse")), 2)

    def test_a_failed_first_look_shows_until_the_owner_answers(self):
        with self.w.open() as w:
            w["down"] = ["rouse"]
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: "叫醒 Claude 失敗：#99 測試先審" in self.board_text())
        self.settle(5)
        self.assertIn("叫醒 Claude 失敗：#99 測試先審", self.board_text())
        self.review(pr, "COMMENTED", "/tests-ok")
        self.s.until(lambda: "叫醒 Claude 失敗" not in self.board_text())

    def test_a_failed_start_shows_until_the_question_is_answered(self):
        with self.w.open() as w:
            w["down"] = ["rouse"]
        self.issue(99)
        self.batch(99)
        self.go()
        r = self.running(99)
        with self.s.agent() as a:
            a.report(r["id"], "fail", reason="x")
        self.stop(99)
        self.s.until(lambda: "叫醒 Claude 失敗：#99 提問" in self.board_text())
        self.assertIn("429", show(self.status()))
        (m,) = self.mails("需要你決定")
        self.assertIn("不用貼這則通知", m["text"])
        self.decide(99, self.ticket(99)[0])
        self.s.until(lambda: "叫醒 Claude 失敗" not in self.board_text())
        self.assertNotIn("叫醒 Claude 失敗", show(self.status()))

    def test_without_the_api_the_mail_still_asks_to_be_pasted(self):
        self.s.env.rouse = None
        self.issue(99)
        self.batch(99)
        self.go()
        r = self.running(99)
        with self.s.agent() as a:
            a.report(r["id"], "fail", reason="x")
        self.stop(99)
        self.s.until(lambda: self.mails("需要你決定"))
        self.settle()
        (m,) = self.mails("需要你決定")
        self.assertIn("把這則通知貼到 Claude 專案討論。", m["text"])
        self.assertIn("等 Ifan：#99", self.board_text())
        self.assertNotIn("叫醒", self.board_text())

    def ask_about(self, n, other):
        self.both(n, scores=TWO, affected=[{"issue": other, "sections": ["參考"], "reason": "x"}])

    def test_the_final_review_waits_for_the_answer(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.ask_about(99, 100)
        self.go()
        pr = self.deliver(99)
        ticket, keys = self.ticket(99)
        self.green(pr)
        self.s.until(lambda: self.status(99)["reason"] == "#99 的影響需要你決定")
        self.settle()
        self.assertEqual(self.status(99)["state"], "等 Ifan")
        self.assertTrue(self.w.read()["prs"][str(pr)]["draft"])
        self.assertFalse(self.turns())
        self.assertFalse(self.asked_for(pr))
        # An answer that keeps the hold on the other issue is still an answer.
        self.decide(99, ticket)
        self.s.until(lambda: self.turns("需要最終審查與合併"))
        self.assertFalse(self.w.read()["prs"][str(pr)]["draft"])
        self.settle()
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(len(self.asked_for(pr)), 1)

    def test_a_checkpoint_waits_for_the_answer(self):
        for gate, kind in (("tests", "需要測試先審"), ("prototype", "需要原型走查")):
            with self.subTest(gate=gate):
                if gate == "tests":
                    self.issue(99, level=HARD)
                else:
                    self.issue(99, "Resume-after: #100 merged", title="原型走查：頁面")
                self.issue(100, "Depends-on: #98 merged")
                self.issue(98, state="open")
                self.batch(99, 100)
                self.ask_about(99, 100)
                self.go()
                self.checkpoint(99, gate)
                ticket, keys = self.ticket(99)
                self.settle(15)
                self.assertEqual(self.status(99)["reason"], "#99 的影響需要你決定")
                self.assertFalse(self.turns())
                self.assertFalse(self.log("preview 99"))
                self.decide(99, ticket, release=keys)
                self.s.until(lambda: self.turns(kind))
                self.settle()
                self.assertEqual(len(self.turns()), 1)
                self.finish()
                self.setUp()

    def test_an_open_question_stays_visible_after_the_merge(self):
        self.issue(99)
        self.issue(100)
        self.batch(99)
        self.ask_about(99, 100)
        self.go()
        pr = self.deliver(99)
        ticket, keys = self.ticket(99)
        self.assertTrue(keys)
        self.decide(99, ticket)  # answered, but the hold on the other issue stays
        self.green(pr)
        self.s.until(lambda: self.turns("需要最終審查與合併"))
        self.review(pr, "APPROVED")
        self.merge(pr)
        self.wait(99, "已結案")
        self.settle()
        (text,) = self.board()
        self.assertIn("- 等 Ifan：#99", text)
        self.assertIn("提問或扣住還沒處理", text)
        self.assertIn(f"`{ticket}`", text)
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: self.w.read()["issues"]["900"]["state"] == "closed")

    # Something a worker left open

    def leave_open(self, on, name="imp"):
        with self.w.open() as w:
            key = [k for k in w["sessions"] if k.startswith(name)][-1]
            w["sessions"][key]["open"] = int(on)
        return key

    def hours(self, n):
        until = flowsim.clock() + n * 3600
        while flowsim.clock() < until:
            self.s.step()

    def test_a_report_is_refused_while_a_worker_left_something_open(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", title="原型走查：頁面")
        self.issue(100)
        self.batch(99)
        self.go()
        r = self.running(99)
        pr, _ = self.commit(r)
        worker = self.leave_open(True)
        with self.s.agent() as a, self.assertRaises(ValueError) as e:
            a.report(r["id"], "checkpoint", pr=pr, gate="prototype", findings=[])
        self.assertIn(worker, str(e.exception))
        self.assertIn("1 background process", str(e.exception))
        self.leave_open(False)
        with self.s.agent() as a:
            a.report(r["id"], "checkpoint", pr=pr, gate="prototype", findings=[])
        self.stop(99)
        self.s.until(lambda: self.turns("需要原型走查"))

    def test_empty_shells_are_ended_with_the_report(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        r = self.running(99)
        pr, reviewer = self.commit(r)
        worker = self.leave_open(True)
        with self.w.open() as w:
            w["sessions"][worker]["shell"] = True
        with self.s.agent() as a:
            with self.assertRaises(ValueError):
                a.report(r["id"], "pr", pr=pr, findings=[], reviewer=worker)
            self.assertFalse(self.log("archive"))  # a refused report changes nothing
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.assertEqual(self.log("archive"), [f"archive {worker}"])
        self.running(100)
        self.assertFalse(self.mails())

    def test_something_left_open_after_the_report_is_mailed_once(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", title="原型走查：頁面")
        self.batch(99)
        self.go()
        self.checkpoint(99, "prototype")
        worker = self.leave_open(True)
        since = flowsim.clock()
        self.s.until(lambda: self.mails("還有工作沒結束"), 200)
        self.assertGreaterEqual(flowsim.clock() - since, 540)
        self.assertLess(flowsim.clock() - since, 900)
        self.hours(0.1)
        (m,) = self.mails("還有工作沒結束")
        self.assertIn(worker, m["text"])
        self.assertFalse(self.log("preview 99"))
        self.leave_open(False)
        self.s.until(lambda: self.turns("需要原型走查"))
        self.assertEqual(len(self.mails("還有工作沒結束")), 1)

    def lingers(self, **left):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", title="原型走查：頁面")
        self.batch(99)
        self.go()
        self.checkpoint(99, "prototype")
        with self.w.open() as w:
            key = [k for k in w["sessions"] if k.startswith("imp")][-1]
            w["sessions"][key].update(left)
        self.s.until(lambda: self.mails("還有工作沒結束"), 200)
        (m,) = self.mails("還有工作沒結束")
        self.assertIn(key, m["text"])
        return m["text"]

    def test_the_alarm_names_an_empty_shell(self):
        text = self.lingers(open=1, shell=True)
        self.assertIn("PID 4242 bash（空的，沒有程式在跑）", text)
        self.assertNotIn("Dismiss", text)

    def test_the_alarm_names_an_open_question(self):
        text = self.lingers(asking=1)
        self.assertIn("1 個提問在等回答", text)
        self.assertIn("Dismiss", text)
        self.assertNotIn("可能是你自己", text)

    def test_an_older_implementation_host_still_gets_its_alarm(self):
        inspect = agent.Agent.inspect

        def old(a):
            got = inspect(a)
            for r in got["runs"].values():
                r.pop("left", None)
            return got

        with patch.object(agent.Agent, "inspect", old):
            self.assertNotIn("還留著：", self.lingers(open=1))

    def later(self, hours):
        """Jump instead of taking every look on the way."""
        self.skip(hours * 3600)
        self.settle()

    def test_long_work_is_not_mistaken_for_something_left_open(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        self.later(1.9)
        self.assertFalse(self.mails())

    def test_a_turn_without_a_report_is_mailed_once(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        self.later(5)
        (m,) = self.mails()
        self.assertIn("#99 這一輪超過 2 小時還沒回報", m["subject"])
        # The next turn has its own two hours, and work that was handed in is never overdue.
        pr = self.deliver(99)
        self.later(3)
        self.assertEqual(len(self.mails("還沒回報")), 1)
        self.red(pr)
        self.s.until(lambda: self.log("resume 99"))
        self.later(1.9)
        self.assertEqual(len(self.mails("還沒回報")), 1)
        self.later(0.3)
        self.assertEqual(len(self.mails("還沒回報")), 2)

    # An answer about delivered work says whether the pull request has to change

    def delivered(self, stage, free=False):
        """Issue 99 has handed in its work, everything is green, and its question waits for the answer."""
        self.issue(99, level=HARD if stage == "tests" else "standard。")
        if stage == "prototype":
            self.issue(99, "Resume-after: #98 merged", title="原型走查：頁面")
            self.issue(98)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99)
        first = {
            "scores": TWO,
            "affected": [{"issue": 100, "sections": ["參考"], "reason": "x"}] if free else [],
        }
        self.script(99, claude=[first, {}], codex=[first, {}])
        self.go()
        pr = self.deliver(99) if stage == "pr" else self.checkpoint(99, stage)
        self.green(pr)
        ticket, keys = self.ticket(99)
        self.assertEqual(bool(keys), free)
        self.settle(6)
        self.assertFalse(self.turns())
        return pr, ticket, keys

    def act(self, step, pr, ticket, keys):
        if step == "edit":
            with self.w.open() as w:
                w["issues"]["99"]["body"] += "\n新的說明。\n"
        elif step == "request":
            self.review(pr, "CHANGES_REQUESTED", "改")
        else:
            self.decide(99, ticket, result=step, release=keys)

    def test_revise_never_asks_for_a_review_whatever_the_order(self):
        orders = [
            ["revise"],
            ["edit", "revise"],
            ["revise", "edit"],
            ["request", "revise"],
            ["revise", "request"],
        ]
        for stage in ("pr", "tests", "prototype"):
            for free in (False, True):
                for steps in orders:
                    with self.subTest(stage=stage, free=free, steps=steps):
                        pr, *question = self.delivered(stage, free)
                        for step in steps:
                            self.act(step, pr, *question)
                            self.settle(3)
                        self.settle(8)
                        self.assertFalse(self.turns())
                        self.assertTrue(self.w.read()["prs"][str(pr)]["draft"])
                        (line,) = self.log("resume 99")
                        self.assertIn("has to change. Read issue #99 again", line)
                        self.finish()
                        self.setUp()

    def test_a_change_during_one_look_sends_no_early_review(self):
        """The issues are read first and the decisions last. Both changes land in between."""
        for free in (False, True):
            for steps in (["edit", "revise"], ["request", "revise"], ["revise", "edit"]):
                with self.subTest(free=free, steps=steps):
                    pr, *question = self.delivered("pr", free)
                    todo, read = list(steps), Facts.agent

                    def late(facts, *a):
                        found = read(facts, *a)
                        while todo:
                            self.act(todo.pop(0), pr, *question)
                        return found

                    with patch.object(Facts, "agent", late):
                        self.settle(2)
                    self.settle(8)
                    self.assertFalse(todo)
                    self.assertFalse(self.turns())
                    self.assertEqual(len(self.log("resume 99")), 1)
                    self.finish()
                    self.setUp()

    def test_an_answer_that_does_not_say_which_is_not_taken(self):
        for stage in ("pr", "tests"):
            with self.subTest(stage=stage):
                pr, ticket, keys = self.delivered(stage, free=True)
                self.decide(99, ticket, result="continue", release=keys)
                self.settle(8)
                self.assertFalse(self.turns())
                self.assertFalse(self.log("resume 99"))
                self.assertEqual(self.status(99)["state"], "等 Ifan")
                self.assertTrue(self.w.read()["prs"][str(pr)]["draft"])
                self.assertTrue(spec.holds(self.body(100)))
                self.assertEqual(len([c for c in self.comments(99) if "這則決議還沒採用" in c]), 1)
                self.assertEqual(len(self.mails("的決議還沒採用")), 1)
                self.decide(99, ticket, result="accept", release=keys)
                self.s.until(self.turns)
                self.settle()
                self.assertEqual(len(self.turns()), 1)
                self.assertFalse(spec.holds(self.body(100)))
                self.finish()
                self.setUp()

    def test_accept_after_an_edit_goes_to_the_implementer_first(self):
        for stage in ("pr", "tests"):
            for step in ("edit", "request"):
                with self.subTest(stage=stage, step=step):
                    pr, *question = self.delivered(stage)
                    self.act(step, pr, *question)
                    self.act("accept", pr, *question)
                    self.s.until(lambda: self.log("resume 99"))
                    self.settle()
                    self.assertFalse(self.turns())
                    self.finish()
                    self.setUp()

    def test_a_revision_without_any_change_is_asked_about(self):
        for change in (False, True):
            with self.subTest(change=change):
                pr, ticket, _ = self.delivered("pr")
                self.decide(99, ticket, result="revise")
                if change:
                    self.deliver(99)
                else:
                    r = self.running(99)
                    with self.w.open() as w:
                        reviewer = [k for k in w["sessions"] if k.startswith("rev")][-1]
                    with self.s.agent() as a:
                        a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
                    self.stop(99)
                self.green(pr)
                self.settle(12)
                self.assertEqual(bool(self.turns()), change)
                if not change:
                    self.assertIn("PR 和說明都沒有變", self.mails("需要你決定")[-1]["text"])
                    self.decide(99, self.ticket(99)[0], result="accept")
                    self.s.until(lambda: self.turns("需要最終審查與合併"))
                self.finish()
                self.setUp()

    def again(self, pr, commit=False):
        """The same session hands in the same PR again, with a new description and maybe a new commit."""
        r = self.running(99)
        if commit:
            _, reviewer = self.commit(r, body="新的說明")
        else:
            with self.w.open() as w:
                w["prs"][str(pr)]["body"] = "新的說明"
                reviewer = [k for k in w["sessions"] if k.startswith("rev")][-1]
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.green(pr)
        self.settle(12)

    OWN = {
        "scores": TWO,
        "needs": [{"kind": "change-acceptance", "evidence": "#99「驗收條件」補列舊測試"}],
    }

    def test_an_accepted_commit_is_not_asked_about_again(self):
        for steps in (["edit", "accept"], ["accept", "edit"]):
            with self.subTest(steps=steps):
                pr, *question = self.delivered("pr")
                self.script(99, claude=[self.OWN], codex=[self.OWN])
                for step in steps:
                    self.act(step, pr, *question)
                    self.settle(3)
                self.again(pr)
                self.assertEqual(self.ticket(99)[0], question[0])
                self.assertTrue(self.turns("需要最終審查與合併"))
                self.assertTrue([c for c in self.comments(900) if "不再詢問" in c])
                self.finish()
                self.setUp()

    def test_an_accepted_commit_is_asked_about_when_more_is_at_stake(self):
        cases = {
            "other issue": {"affected": [{"issue": 100, "sections": ["參考"], "reason": "x"}]},
            "permission": {"sensitive": [{"kind": "permission", "evidence": "#99「驗收條件」"}]},
            "new issue": {"needs": [{"kind": "add-issue", "evidence": "#99「驗收條件」"}]},
            "unclear": {"unclear": True},
            "three": {"scores": {"rework": 3}},
            "new commit": {},
        }
        for name, more in cases.items():
            with self.subTest(name):
                pr, *question = self.delivered("pr")
                answer = {**self.OWN, **more}
                self.script(99, claude=[answer], codex=[answer])
                self.act("edit", pr, *question)
                self.act("accept", pr, *question)
                self.again(pr, commit=name == "new commit")
                self.assertNotEqual(self.ticket(99)[0], question[0])
                self.assertFalse(self.turns())
                self.finish()
                self.setUp()

    def test_revise_takes_back_an_earlier_accept(self):
        pr, *question = self.delivered("pr")
        other = {**self.OWN, "affected": [{"issue": 100, "sections": ["參考"], "reason": "x"}]}
        self.script(99, claude=[other, self.OWN], codex=[other, self.OWN])
        self.act("edit", pr, *question)
        self.act("accept", pr, *question)
        self.again(pr)
        second, keys = self.ticket(99)
        self.decide(99, second, result="revise", release=keys)
        self.s.until(lambda: self.log("resume 99 Owner decided"))
        with self.w.open() as w:
            w["prs"][str(pr)]["body"] = "又改"
        r = self.running(99)
        with self.w.open() as w:
            reviewer = [k for k in w["sessions"] if k.startswith("rev")][-1]
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.settle(12)
        self.assertNotIn(self.ticket(99)[0], (question[0], second))
        self.assertFalse(self.turns())

    def test_revise_after_the_tests_were_approved_repeats_the_checkpoint(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.script(99, claude=[{}, {"scores": TWO}, {}], codex=[{}, {"scores": TWO}, {}])
        self.go()
        pr = self.checkpoint(99, "tests")
        self.s.until(lambda: self.turns("需要測試先審"))
        self.review(pr, "COMMENTED", "/tests-ok")
        self.decide(99, self.ticket(99)[0], result="revise")
        self.checkpoint(99, "tests")
        self.s.until(lambda: len(self.turns("需要測試先審")) == 2)
        self.assertFalse(self.log("resume 99 Owner approved"))

    def test_a_question_from_before_the_upgrade_still_takes_continue(self):
        _, ticket, _ = self.delivered("pr")
        project = json.loads(self.s.state["project"])
        project["tickets"][ticket].pop("choice")
        self.s.state["project"] = json.dumps(project)
        self.decide(99, ticket, result="continue")
        self.s.until(lambda: self.turns("需要最終審查與合併"))

    # The walkthrough

    def walk(self, *others):
        self.issue(98, "Resume-after: #97 merged", title="原型走查：頁面")
        self.issue(97, "Depends-on: #98 prototype-ok")
        self.batch(98, 97, *others)
        self.go()
        return self.checkpoint(98, "prototype")

    def test_the_preview_opens_and_closes_by_itself(self):
        pr = self.walk()
        self.s.until(lambda: self.turns("需要原型走查"))
        (m,) = self.turns()
        self.assertIn("http://preview.test:4200", m["text"])
        self.assertEqual(self.status(98)["state"], "等先審")
        self.settle()
        self.assertTrue(self.status()["preview"])
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.running(97)
        log = self.w.read()["log"]
        self.assertLess(log.index("preview stopped"), log.index("start 97"))
        self.assertEqual(len(self.log("preview 98")), 1)

    def test_a_prototype_others_wait_for_goes_before_new_work(self):
        self.issue(99)
        pr = self.walk(99)
        self.s.until(lambda: self.turns("需要原型走查"))
        self.settle()
        self.assertEqual(self.started(99), 0)
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.running(97)

    def test_new_work_goes_before_a_prototype_nobody_waits_for(self):
        self.issue(98, "Resume-after: #97 merged", title="原型走查：頁面")
        self.issue(97, "Depends-on: #99 merged")
        self.issue(99)
        self.batch(98, 97, 99)
        self.go()
        self.checkpoint(98, "prototype")
        self.running(99)
        self.settle()
        self.assertFalse(self.log("preview 98"))
        self.assertFalse(self.turns())
        self.assertFalse([x for x in self.w.read()["log"] if x.startswith("review ")])
        self.deliver(99)
        self.s.until(lambda: self.turns("需要原型走查"))

    def test_started_work_goes_before_the_preview(self):
        self.issue(99)
        self.issue(98, "Resume-after: #97 merged", title="原型走查：頁面")
        self.issue(97, "Depends-on: #98 prototype-ok")
        self.batch(99, 98, 97)
        self.go()
        first = self.deliver(99)
        self.running(98)
        self.review(first, "CHANGES_REQUESTED", "改")
        self.settle()
        self.checkpoint(98, "prototype")
        self.s.until(lambda: self.log("resume 99"))
        self.settle()
        self.assertFalse(self.log("preview 98"))
        self.deliver(99)
        self.s.until(lambda: self.turns("需要原型走查"))

    def test_an_unanswered_preview_gives_way_to_one_issue_and_comes_back(self):
        self.issue(99)
        self.issue(100)
        self.walk(99, 100)
        self.s.until(lambda: self.turns("需要原型走查"))
        self.settle(10)
        self.assertEqual(self.started(99), 0)
        self.skip(1800)
        self.running(99)
        self.deliver(99)
        self.s.until(lambda: len(self.log("preview 98")) == 2)
        self.settle()
        self.assertEqual(self.started(100), 0)
        self.assertEqual(len(self.turns("需要原型走查")), 1)
        (line,) = self.log("rouse")
        self.assertIn("event: prototype\n", line)

    def test_a_preview_that_does_not_start_still_tells_the_owner(self):
        self.set(preview="failed")
        self.walk()
        self.s.until(lambda: self.turns("需要原型走查"))
        self.assertNotIn("preview.test", self.turns()[0]["text"])
        self.settle(20)
        self.assertEqual(len(self.log("preview 98")), 1)

    def test_a_preview_that_cannot_open_does_not_hold_up_new_work(self):
        self.set(preview="busy")
        self.issue(99)
        self.walk(99)
        self.running(99)
        self.s.until(lambda: self.turns("需要原型走查"))
        self.assertFalse(self.log("preview 98"))
        self.settle()
        self.assertEqual(len(self.turns("需要原型走查")), 1)
        self.assertNotIn("preview.test", self.turns()[0]["text"])

    def test_a_stopped_preview_stays_closed(self):
        self.walk()
        self.s.until(lambda: self.turns("需要原型走查"))
        self.s.request("control", {"op": "preview", "issue": "stop"})
        self.s.until(lambda: self.log("preview stopped"))
        self.settle(20)
        self.assertEqual(len(self.log("preview 98")), 1)
        self.s.request("control", {"op": "preview", "issue": 98})
        self.s.until(lambda: len(self.log("preview 98")) == 2)

    # Findings

    def test_a_note_is_left_to_the_two_models(self):
        for kind, held in (("note", False), ("change", True)):
            with self.subTest(kind=kind):
                self.issue(99)
                self.issue(100, "Depends-on: #99 merged")
                self.batch(99, 100)
                self.go()
                self.deliver(99, findings=[{**FINDING, "kind": kind}])
                self.wait(99, "等 Ifan" if held else "等 CI")
                self.settle()
                self.assertEqual(bool(self.comments(99)), held)
                self.finish()
                self.setUp()

    def test_a_finding_about_an_issue_that_waits_anyway_is_no_alarm(self):
        for sections, held in ((["目標"], False), (["驗收條件"], True)):
            with self.subTest(sections=sections):
                pr = self.walk()
                self.s.until(lambda: self.turns("需要原型走查"))
                self.review(pr, "COMMENTED", "/prototype-ok")
                self.deliver(
                    97, findings=[{**FINDING, "targets": [98], "sections": sections, "kind": "change"}]
                )
                self.wait(97, "等 Ifan" if held else "等 CI")
                self.settle()
                self.assertEqual(bool(self.comments(97)), held)
                self.finish()
                self.setUp()

    def test_the_decision_mail_says_what_and_why(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.both(
            99,
            scores=TWO,
            affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}],
            summary="規則不同",
        )
        self.go()
        self.deliver(99)
        self.s.until(lambda: self.mails("需要你決定"))
        (m,) = self.mails("需要你決定")
        self.assertIn("#99 需要你決定：規則不同", m["subject"])
        self.assertIn("規則明確性 2 分（Claude）", m["text"])
        self.assertIn("已扣住：#100", m["text"])
        self.assertIn("#99 本身也在等這個決定", m["text"])
        self.assertIn("照現況（`accept`）還是要修改（`revise`）", m["text"])

    # The board

    def test_the_batch_shows_the_state_and_old_batches_fold_away(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 100)
        self.go()
        pr = self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.settle()
        (text,) = self.board()
        self.assertIn("- 等 Ifan：#99", text)
        self.assertIn("| #100 | 等相依 | #99 合併 |", text)
        edits = len(self.log("status"))
        self.settle()
        self.assertEqual(len(self.log("status")), edits)
        self.review(pr, "APPROVED")
        self.merge(pr)
        last = self.deliver(100)
        self.approve(last, 100)
        self.s.until(lambda: self.w.read()["issues"]["900"]["state"] == "closed")
        self.assertIn("| #100 | 已結案 |", self.board()[0])
        self.issue(101)
        self.batch(101, number=901)
        self.s.until(lambda: self.status(101)["state"])
        s = self.status()
        self.assertNotIn("#99", show(s))
        self.assertIn("已結束 1 批、2 張", show(s))
        self.assertIn("#99", show(s, True))

    # A point settled on another issue of the batch

    def settled_before(self, *said, **more):
        """#99 raises a limit and its answer also speaks about #100, where the limit shows up again."""
        scripted, seen = flowsim.SimEnv.score, []

        async def score(env, vendor, prompt, schema):
            approved = json.loads(prompt.partition("\nINPUT\n")[2]).get("approved", {})
            if approved.get("issue") == 100:
                seen.append([d["issue"] for d in approved.get("batch_decisions", [])])
                if seen[-1]:
                    return {"ok": flowsim.sheet(prompt, **more)}
            return await scripted(env, vendor, prompt, schema)

        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 100)
        for n in (99, 100):
            self.both(n, scores=TWO, **(more if n == 100 else {}))
        with patch.object(flowsim.SimEnv, "score", score):
            self.go()
            pr = self.deliver(99)
            ticket, keys = self.ticket(99)
            for author, text in said:
                self.decide(99, ticket, release=keys, author=author, text=text)
            self.approve(pr, 99)
            self.deliver(100)
            self.s.until(lambda: len(seen) == 2)
            self.settle()
        return seen[0], any("stds:question" in c for c in self.comments(100))

    def test_a_point_settled_on_another_issue_is_not_asked_again(self):
        self.assertEqual(self.settled_before((OWNER, "照現況，#100 不加逾時。")), ([99], False))

    def test_a_decision_that_does_not_name_the_issue_is_not_carried_over(self):
        self.assertEqual(self.settled_before((OWNER, "照現況，#1000 不加逾時。")), ([], True))

    def test_only_the_owner_settles_a_point_for_another_issue(self):
        said = ("someone", "#100 不加逾時。"), (OWNER, "照現況。")
        self.assertEqual(self.settled_before(*said), ([], True))

    def test_a_hard_rule_still_stops_when_a_point_was_settled(self):
        permission = [{"kind": "permission", "evidence": "#100「驗收條件」"}]
        said = (OWNER, "照現況，#100 不加逾時。")
        self.assertEqual(self.settled_before(said, sensitive=permission), ([99], True))

    def test_a_broken_batch_does_not_stop_the_scoring(self):
        gh = Mock(issue=Mock(return_value={"body": "<!-- stds:batch v=2 count=2 -->\n1. #99"}))
        self.assertEqual(hub.Hub.shared(Mock(gh=gh), 99, 900), [])
        gh.issue.return_value = None
        self.assertEqual(hub.Hub.shared(Mock(gh=gh), 99, 900), [])


class Heartbeat(unittest.TestCase):
    def watch(self, **state):
        now = int(time.time())
        s = {
            "last_ok": now,
            "last_tick": now,
            "tick_error": None,
            "recovering": None,
            "faults": {},
            **state,
        }
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "secrets").mkdir()
            (Path(folder) / "secrets/heartbeat-url").write_text("https://beat.test/secret-id\n")
            hub_ = Mock()
            with (
                patch.object(ctl, "CONFIG", f"{folder}/control.toml"),
                patch.object(ctl, "direct", return_value=hub_),
                patch.dict(os.environ, STATE_DIRECTORY=folder),
                patch.object(ctl.urllib.request, "urlopen", side_effect=self.answer) as sent,
            ):
                try:
                    ctl.watch(lambda *_: s)
                    error = None
                except RuntimeError as exc:
                    error = str(exc)
        return sent.call_count, error

    def setUp(self):
        self.answer = None

    def test_it_beats_only_while_the_flow_and_the_mail_work(self):
        self.answer = [MagicMock()]
        self.assertEqual(self.watch(), (1, None))
        self.assertEqual(self.watch(last_ok=int(time.time()) - 900)[0], 0)
        self.assertEqual(self.watch(faults={"mail ask-1": {}})[0], 0)

    def test_the_end_of_a_standstill_is_mailed_once(self):
        self.answer = [MagicMock(), MagicMock()]
        box = MagicMock()
        state = Mock(return_value=Mock(stdout="failed\n"))
        with patch.object(ctl, "direct", return_value=box), patch.object(ctl.subprocess, "run", state):
            with tempfile.TemporaryDirectory() as folder, patch.object(ctl, "beat"):
                with patch.dict(os.environ, STATE_DIRECTORY=folder):
                    now = int(time.time())
                    s = {
                        "last_ok": now - 900,
                        "last_tick": 1,
                        "tick_error": None,
                        "recovering": None,
                        "faults": {},
                    }
                    with self.assertRaises(RuntimeError):
                        ctl.watch(lambda *_: s)
                    s["last_ok"] = now
                    ctl.watch(lambda *_: s)
                    ctl.watch(lambda *_: s)
        lines = "\n".join(box.send_mail.call_args_list[0][0][3])
        self.assertIn("服務 stds-flow：failed", lines)
        self.assertIn("檢查：正常　實作機", lines)
        self.assertEqual(
            [x[0][2] for x in box.send_mail.call_args_list],
            ["派工流程沒有進展", "已恢復：派工流程有進展了"],
        )

    def test_checks_that_break_do_not_hold_the_alarm_back(self):
        with (
            patch.object(ctl.subprocess, "run", side_effect=OSError),
            patch.object(ctl, "doctor", side_effect=RuntimeError("壞了")),
        ):
            self.assertEqual(ctl.checks(None)[-1], "檢查：做不完，壞了")

    def test_a_failed_beat_does_not_show_its_address(self):
        self.answer = OSError("https://beat.test/secret-id")
        count, error = self.watch()
        self.assertEqual(count, 1)
        self.assertNotIn("secret-id", error)


class Chat(Steps):
    def setUp(self):
        super().setUp()
        self.s.env.hub.chat = flowsim.SimDiscord(self.w)

    def posts(self):
        return [(x["name"], x["sent"]) for x in (self.w.read()["discord"] or {}).values()]

    def reviewed(self):
        self.issue(99, title="名稱")
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.settle(3)
        return pr

    def again(self, pr):
        self.review(pr, "CHANGES_REQUESTED", "改")
        self.wait(99, "實作中")
        self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.settle(3)

    def down(self, *what):
        with self.w.open() as w:
            w["down"] = list(what)

    def test_one_issue_stays_in_one_post_and_is_not_mailed(self):
        self.again(self.reviewed())
        ((name, sent),) = self.posts()
        self.assertEqual(name, "#99 名稱")
        self.assertEqual(len(sent), 2)
        for body in sent:
            self.assertTrue(body["content"].startswith("<@42> #99 需要最終審查與合併"))
            self.assertEqual(body["allowed_mentions"], {"users": ["42"]})
        self.assertFalse(self.mails())

    def test_what_discord_does_not_take_is_mailed_instead(self):
        self.down("discord")
        pr = self.reviewed()
        self.assertEqual((len(self.mails("需要最終審查")), self.posts()), (1, []))
        self.assertIn("discord", self.status()["faults"])
        self.down()
        self.again(pr)
        self.assertEqual((len(self.mails()), len(self.posts())), (1, 1))
        self.assertNotIn("discord", self.status()["faults"])

    def test_a_lost_answer_shows_it_twice_but_never_repeats(self):
        self.down("discord-receipt")
        self.reviewed()
        self.settle(20)
        self.assertEqual((len(self.mails()), [len(sent) for _, sent in self.posts()]), (1, [1]))

    def test_a_deleted_post_is_opened_again(self):
        pr = self.reviewed()
        with self.w.open() as w:
            w["discord"].clear()
        self.again(pr)
        self.assertEqual([len(sent) for _, sent in self.posts()], [1])
        self.assertFalse(self.mails())

    def test_an_alarm_goes_both_ways_and_its_end_does_not_ring(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        self.down("ssh", "mail")
        self.s.until(lambda: self.posts(), 200)
        self.settle(20)  # the mail is tried again, the message is not
        self.assertEqual([len(sent) for _, sent in self.posts()], [1])
        self.down()
        self.s.until(lambda: self.mails("已恢復"), 60)
        self.settle(10)
        ((name, sent),) = self.posts()
        self.assertEqual(name, "警報")
        self.assertEqual([x["content"][:5] for x in sent], ["<@42>", "已恢復：連"])
        self.assertEqual(len(self.mails("連不到實作機")), 1)


class ChatMessage(unittest.TestCase):
    def test_a_long_notice_fits_the_limits_of_discord(self):
        lines = ["說明" * 2000] + [f"第 {i} 項：" + "長" * 3000 for i in range(40)]
        m = {"key": "ask-1", "n": 5, "title": "長" * 300, "subject": "#5 " + "長" * 3000, "lines": lines,
             "steps": ["做" * 5000]}  # fmt: skip
        body = chat.message(m, "42")
        (e,) = body["embeds"]
        self.assertLessEqual(len(body["content"]), 2000)
        self.assertLessEqual(len(e["fields"]), 25)
        self.assertTrue(all(0 < len(f["value"]) <= 1024 and len(f["name"]) <= 256 for f in e["fields"]))
        total = len(e["description"]) + sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
        self.assertLessEqual(total, 6000)

    def test_the_address_never_shows_in_an_error(self):
        for answer in (OSError("https://discord.test/secret"), urllib.error.HTTPError("https://discord.test/secret", 429, "x", {}, None)):  # fmt: skip
            with patch.object(chat.urllib.request, "urlopen", side_effect=answer):
                with self.assertRaises(RuntimeError) as e:
                    chat.Discord("https://discord.test/secret", 1).check()
            self.assertNotIn("secret", str(e.exception))

    def test_the_configured_alarm_post_is_used_until_it_is_deleted(self):
        calls = []

        def answer(method, query, body=None):
            calls.append(query)
            return None if "7" in query else {"channel_id": "8"}

        d = chat.Discord("https://discord.test/secret", 1, "7")
        with patch.object(d, "_call", side_effect=answer):
            m = {"key": "offline-1", "n": None, "subject": "x", "lines": []}
            self.assertEqual(d.send(m), ["alarm", "8"])
            self.assertEqual(d.send(m, {"alarm": "8"}), ["alarm", "8"])
        self.assertEqual(calls, ["?wait=true&thread_id=7", "?wait=true", "?wait=true&thread_id=8"])

    def test_an_alarm_without_restate_needs_only_one_way_to_work(self):
        box = MagicMock()
        with patch.object(ctl, "direct", return_value=box):
            box.send_mail.side_effect = RuntimeError("mail")
            ctl.tell(ctl.notice("watch", "x", []))
            box.chat.send.assert_called_once()
            box.chat.send.side_effect = RuntimeError("discord")
            with self.assertRaises(RuntimeError):
                ctl.tell(ctl.notice("watch", "x", []))


class Mail(unittest.TestCase):
    def test_the_html_escapes_and_marks_up(self):
        text, html = mail.render(
            "#5 <b>", ["貼 `/tests-ok`", "開 https://a.test/x?a=1&b=2 ，看"], ["問題：`Wifi` <script>"], 5
        )
        self.assertIn("1. 貼 `/tests-ok`", text)
        self.assertNotIn("<script>", html)
        self.assertIn("#5 &lt;b&gt;", html)
        self.assertIn(">/tests-ok</code>", html)
        self.assertIn('href="https://a.test/x?a=1&amp;b=2"', html)
        self.assertIn(">問題</td>", html)

    def test_alarms_and_requests_look_different_and_go_to_their_own_mailbox(self):
        sent = []
        h = hub.Hub(None, None, lambda *a: sent.append(a))
        h.send_mail("offline-1", None, "連不到實作機", ["原因：timed out"], ["看 `paseo ls`"])
        h.send_mail(
            "ask-1", 5, "#5 需要你決定：排序", ["影響 5 分（閾值 4）"], mail.ask("https://a.test")
        )
        self.assertEqual(
            [(x[0], x[-1]) for x in sent],
            [("[STDS 警報] 連不到實作機", True), ("[STDS] #5 需要你決定：排序", False)],
        )
        self.assertNotEqual(*("#b42318" in x[2] for x in sent))
        c = {"host": "h", "port": 1, "tls": "none", "from": "f@a.test", "to": "to@a.test"}
        for extra, alert, to in (
            ({"alert_to": "alert@a.test"}, True, "alert@a.test"),
            ({"alert_to": "alert@a.test"}, False, "to@a.test"),
            ({}, True, "to@a.test"),
        ):
            with patch.object(hub.smtplib, "SMTP") as server:
                hub.smtp({**c, **extra})("s", "t", "<p>", "k", alert)
            m = server.return_value.__enter__.return_value.send_message.call_args[0][0]
            self.assertEqual(m["To"], to)

    def test_facts_become_rows_and_addresses_become_buttons(self):
        pull = f"{mail.LINK}/pull/7/files"
        _, html = mail.render(
            "#5 需要你決定：排序",
            [f"打開 {pull}"],
            ["規則明確性 2 分（Claude）：沒寫", "一句話，沒有欄位：真的"],
            5,
        )
        self.assertIn(">規則明確性 2 分（Claude）</td>", html)
        self.assertIn("一句話，沒有欄位：真的</p>", html)
        self.assertIn(">打開 PR</a>", html)
        self.assertIn(">PR #7</a>", html)
        self.assertIn(">打開 #5</a>", html)

    def test_every_alarm_says_what_to_do(self):
        own = {"busy", "long"}  # their steps are written where they are found
        silent = {"back", "alert"}  # nothing to do, and the job writes its own text
        self.assertEqual(mail.ALARMS - own - silent, mail.ALARMS & mail.HELP.keys())

    def test_the_wake_call_hides_its_token_on_failure(self):
        call = hub.rouser("http://127.0.0.1:9/fire", "secret-token")
        with self.assertRaises(RuntimeError) as e:
            call("x")
        self.assertNotIn("secret-token", str(e.exception))


if __name__ == "__main__":
    unittest.main()
