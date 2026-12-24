"""What the first rehearsal asked for: how the flow talks to Ifan, and what it settles by itself."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from flow import agent, ctl, hub, mail
from flow.ctl import show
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
        self.wait(99, "等先審")
        self.update()
        self.settle()
        self.review(pr, "COMMENTED", "/tests-ok")
        self.reread("Owner approved tests")

    def test_requested_changes_say_to_read_the_issue_again(self):
        self.issue(99, level=HARD)
        self.batch(99)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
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
        self.s.until(lambda: self.status(99)["reason"] == "先回答提問，再審查")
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
                self.assertEqual(self.status(99)["reason"], "先回答提問，再審查")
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
        self.green(pr)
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
                self.wait(99, "等 CI")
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
                self.wait(97, "等 CI")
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
        self.assertIn("#99 本身不受影響", m["text"])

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

    def test_a_failed_beat_does_not_show_its_address(self):
        self.answer = OSError("https://beat.test/secret-id")
        count, error = self.watch()
        self.assertEqual(count, 1)
        self.assertNotIn("secret-id", error)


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
        self.assertIn("<b>問題</b>：", html)

    def test_the_wake_call_hides_its_token_on_failure(self):
        call = hub.rouser("http://127.0.0.1:9/fire", "secret-token")
        with self.assertRaises(RuntimeError) as e:
            call("x")
        self.assertNotIn("secret-token", str(e.exception))


if __name__ == "__main__":
    unittest.main()
