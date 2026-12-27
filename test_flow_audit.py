"""Regression tests for the review findings, named after them, on the real handlers.

They run in process with a clock that jumps. Recovery by Restate itself is in test_flow_restate.py.
"""

import unittest

import flowsim
from flow import agent, hub, spec
from flowcase import HARD, TWO, Acceptance
from target import OWNER

STRANGER = "someone"
FINDING = {
    "ref": "docs/deferred.md#D-044",
    "targets": [100],
    "sections": ["驗收條件"],
    "kind": "decision",
}


class Steps(Acceptance):
    driver = flowsim.Local

    def set(self, **values):
        with self.w.open() as w:
            w.update(values)

    def edit(self, n, change, who=STRANGER):
        with self.w.open() as w:
            i = w["issues"][str(n)]
            i["body"] = change(i["body"])
            i["edits"].append({"by": who, "at": flowsim.stamp()})

    def close(self, n, pr=None, issue=False):
        with self.w.open() as w:
            if pr:
                w["prs"][str(pr)]["state"] = "closed"
            if issue:
                w["issues"][str(n)]["state"] = "closed"

    def skip(self, seconds):
        flowsim.SKEW[0] += seconds

    def state(self, n):
        return self.s.request("dump")["items"][str(n)]

    def counted(self, name):
        return self.s.request("dump")["project"]["stats"].get(name, [0])[0]

    def lose(self):
        self.s.state.clear()
        self.s.queue.clear()

    def rebuild(self):
        order, report = self.recover()
        self.s.request("control", order)
        return report


class Audit(Steps):
    # Dispatch, reports and versions

    def test_s01_an_undelivered_call_is_withdrawn_and_checked_again(self):
        self.issue(100)
        self.batch(100)
        self.set(down=["ssh-start"])
        self.go()
        self.s.until(lambda: self.status(100)["state"] == "實作中")
        self.assertTrue(self.state(100)["call"])
        self.s.request("control", {"op": "pause"})
        self.edit(100, lambda b: spec.add_hold(b, "H99-abc123-100", 99, "0" * 10), OWNER)
        self.set(down=[])
        self.settle(20)
        self.assertEqual(self.started(100), 0)
        self.assertIsNone(self.state(100)["call"])
        self.go()
        self.settle(20)
        self.assertEqual(self.started(100), 0)

    def test_s02_a_late_report_is_analysed_not_acknowledged(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.issue(127)
        self.batch(99, 100, 127)
        self.go()
        r = self.running(99)
        self.stop(99)
        self.s.until(lambda: self.log("resume 99 Report missing"))
        self.stop(99)
        self.wait(99, "等 Ifan")
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[FINDING], reviewer=reviewer)
        self.s.until(lambda: self.mails("#99 的影響需要你決定"))
        self.assertTrue(spec.holds(self.body(100)))
        self.assertEqual(self.started(127), 0)

    def test_s02_a_waiting_report_is_not_wiped_by_a_resume(self):
        self.issue(99)
        self.batch(99)
        self.go()
        r = self.running(99)
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[FINDING], reviewer=reviewer)
        self.stop(99)
        got = self.s.call(
            "resume", {"run": r["id"], "turn": 2, "kind": "missing", "until": 9e9, "head": None}
        )
        self.assertIn("refused", got)
        self.assertEqual(len(self.s.call("collect", {})["reports"]), 1)

    def test_s03_a_description_changed_during_the_analysis(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        r = self.running(99)
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.wait(99, "分析中")
        self.s.until(lambda: self.state(99)["result"] or self.status(99)["state"] != "分析中")
        with self.w.open() as w:
            w["prs"][str(pr)]["body"] = "另外放寬權限"
        self.wait(99, "等 CI")
        asked = [x[2] for x in self.w.read()["asked"] if x[0] == "99"]
        self.assertGreaterEqual(len(asked), 4)
        first = self.w.read()["log"].index("start 100") if self.started(100) else 10**6
        self.assertGreater(first, 0)
        # Changed again and merged at once: a new analysis comes before anything counts as done.
        with self.w.open() as w:
            w["prs"][str(pr)]["body"] = "又改了一次"
        self.green(pr)
        self.review(pr, "APPROVED")
        self.merge(pr)
        self.wait(99, "已結案")
        self.assertIn("late", [x[2] for x in self.w.read()["asked"] if x[0] == "99"])

    def test_s04_an_answer_does_not_bypass_batch_and_hold(self):
        self.issue(98)
        self.issue(99)
        self.batch(98, 99)
        self.deliver_all = None
        self.go()
        self.deliver(98)
        self.question(99)
        self.wait(99, "等 Ifan")
        self.batch(98)
        self.decide(99, self.ticket(99)[0])
        self.settle(20)
        self.assertFalse(self.log("resume 99"))
        self.batch(98, 99)
        self.edit(99, lambda b: spec.add_hold(b, "H98-abc123-99", 98, "0" * 10), OWNER)
        self.settle(20)
        self.assertFalse(self.log("resume 99"))
        self.assertIn("扣住", self.status(99)["reason"])

    def test_s05_a_deleted_hold_comes_back(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        self.deliver(99, [FINDING])
        _, keys = self.ticket(99)
        self.settle(4)
        self.edit(100, lambda b: "\n".join(x for x in b.splitlines() if not x.startswith("Hold:")))
        self.s.until(lambda: [h["key"] for h in spec.holds(self.body(100))] == keys)
        self.assertEqual(self.started(100), 0)
        self.s.until(lambda: self.mails("扣住被移除"))

    def test_s06_a_hold_that_cannot_be_read_back_still_blocks(self):
        self.issue(99)
        self.issue(100)
        self.issue(127)
        with self.w.open() as w:
            w["issues"]["100"]["body"] = "## 目標\n\nx\n\n```\n沒有關閉的圍欄\n"
        self.batch(99, 100, 127)
        self.go()
        self.deliver(99, [FINDING])
        ticket, keys = self.ticket(99)
        self.settle(20)
        self.assertEqual((self.started(100), self.started(127)), (0, 0))
        self.assertTrue(any("無法在 #100 寫入扣住" in c for c in self.comments(99)))
        self.decide(99, ticket)
        self.running(127)
        self.assertEqual(self.started(100), 0)
        self.assertEqual(self.w.read()["issues"]["100"]["edits"], [])

    def test_s07_an_answer_counts_only_for_the_text_it_was_given_for(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 100)
        self.go()
        self.running(99)
        self.edit(100, lambda b: b.replace("可用", "版本 A"))
        self.wait(100, "等 Ifan")
        first = self.ticket(100)[0]
        self.decide(100, first)
        self.edit(100, lambda b: b.replace("版本 A", "版本 B"))
        self.s.until(lambda: self.ticket(100)[0] != first)
        self.settle(6)
        self.assertEqual(self.status(100)["state"], "等 Ifan")
        self.decide(100, self.ticket(100)[0])
        self.wait(100, "等相依")
        # An edit by the owner afterwards is an approval, although a stranger edited before.
        self.edit(100, lambda b: b.replace("版本 B", "版本 C"), OWNER)
        self.settle(6)
        self.assertEqual(self.status(100)["state"], "等相依")

    def test_s07_a_changed_source_keeps_the_hold(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        self.deliver(99, [FINDING])
        ticket, keys = self.ticket(99)
        self.edit(99, lambda b: b.replace("可用", "別的"))
        self.decide(99, ticket, release=keys)
        self.settle(20)
        self.assertTrue(spec.holds(self.body(100)))
        self.assertEqual(self.started(100), 0)

    def prototype(self):
        self.issue(98, "Resume-after: #97 merged", title="設施（原型走查）")
        self.issue(97)
        self.batch(98, 97)
        self.go()
        pr = self.checkpoint(98, "prototype")
        self.wait(98, "等先審")
        return pr

    def test_s08_approval_of_a_does_not_carry_b(self):
        pr = self.prototype()
        self.review(pr, "COMMENTED", "/prototype-ok" + " " * 250 + "但是還要改")
        self.settle(10)
        self.assertEqual(self.status(98)["state"], "等先審")
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.wait(98, "等相依")
        run = self.state(98)
        self.running(97)
        with self.w.open() as w:
            w["prs"][str(pr)]["sha"] = w["branches"][run["branch"]] = "b" * 40
        self.review(pr, "COMMENTED", "/prototype-ok")
        before = len([x for x in self.w.read()["asked"] if x[2] == "gate-ok"])
        self.s.until(lambda: len([x for x in self.w.read()["asked"] if x[2] == "gate-ok"]) >= before + 2)
        self.wait(98, "等相依")
        self.assertEqual(self.state(98)["resume"]["head"], "b" * 40)

    def test_s09_a_held_merge_is_no_milestone(self):
        self.issue(98)
        self.issue(99)
        self.issue(100, "Depends-on: #98 merged")
        self.batch(98, 99, 100)
        self.both(99, scores=TWO, affected=[{"issue": 98, "sections": ["參考"], "reason": "x"}])
        self.go()
        first = self.deliver(98)
        self.green(first)
        self.wait(98, "等 Ifan")
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.review(first, "APPROVED")
        self.merge(first)
        self.settle(20)
        self.assertEqual(self.started(100), 0)
        self.assertIn("已合併，扣住", self.status(98)["reason"])
        self.decide(99, ticket, release=keys)
        self.wait(98, "已結案")
        self.running(100)

    def test_s10_revoked_milestones(self):
        pr = self.prototype()
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.wait(98, "等相依")
        self.close(98, pr, issue=True)
        self.wait(98, "已結案")
        self.issue(100, "Depends-on: #98 prototype-ok")
        self.batch(98, 97, 100)
        self.approve(self.deliver(97), 97)
        self.settle(20)
        self.assertEqual(self.started(100), 0)
        self.issue(101, "Depends-on: #97 merged")
        with self.w.open() as w:
            w["issues"]["97"].update(state="open", closed_by=None)
        self.batch(98, 97, 100, 101)
        self.settle(20)
        self.assertEqual(self.started(101), 0)
        self.assertTrue(self.mails("#97 已結案，但工作單被重新開啟"))

    def test_s11_redo_waits_until_the_old_pr_is_closed(self):
        self.issue(99)
        self.batch(99)
        self.both(99, sensitive=[{"kind": "money", "evidence": "#99「驗收條件」"}])
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 Ifan")
        self.decide(99, self.ticket(99)[0], result="redo")
        self.settle(20)
        self.assertEqual(self.started(99), 1)
        self.assertIn(f"請先關閉 PR #{pr}", self.status(99)["reason"])
        self.close(99, pr)
        self.s.until(lambda: self.started(99) == 2)

    # Models and writes

    def test_s12_a_model_cannot_aim_at_the_batch_or_a_strangers_issue(self):
        self.issue(99)
        self.issue(100)
        self.issue(555)
        with self.w.open() as w:
            w["issues"]["555"]["author"] = STRANGER
        self.batch(99, 100)
        aim = [{"issue": n, "sections": ["參考"], "reason": "x"} for n in (900, 555)]
        self.both(99, affected=aim)
        text = {n: self.body(n) for n in (900, 555)}
        self.go()
        self.deliver(99)
        self.wait(99, "等 Ifan")
        self.assertEqual({n: self.body(n) for n in (900, 555)}, text)
        self.settle(10)
        self.assertEqual(self.started(100), 0)
        self.assertFalse(self.mails("批次 #900 無效"))
        self.decide(99, self.ticket(99)[0])
        self.running(100)

    def test_s14_a_lost_receipt_never_jams_the_record(self):
        for hidden in (1, 6):
            with self.subTest(hidden=hidden):
                self.s.close()
                self.setUp()
                self.issue(99)
                self.batch(99)
                self.go()
                self.running(99)
                self.set(lose_receipt=hidden)
                self.question(99)
                self.wait(99, "等 Ifan")
                # Unreadable for long, it may be posted again. The older one counts and nothing stops.
                asked = [c for c in self.comments(99) if "stds:question" in c]
                self.assertEqual(len(set(asked)), 1)
                self.assertLessEqual(len(asked), 1 if hidden == 1 else 2)
                self.decide(99, self.ticket(99)[0])
                self.s.until(lambda: self.log("resume 99"))
                self.assertEqual(len(self.comments(900)), 1)
                self.assertFalse(self.status()["faults"])

    # Recovery

    def test_s15_rebuild_needs_the_same_proofs(self):
        for n in (96, 97, 98, 100, 101):
            self.issue(n)
        self.issue(127, "Depends-on: #98 merged")
        self.batch(96, 97, 98, 100, 101, 127)
        self.go()
        weak = self.deliver(96)
        self.wait(96, "等 CI")
        done = self.deliver(97)
        self.approve(done, 97)
        bad = self.deliver(98)
        self.wait(98, "等 CI")
        self.s.request("control", {"op": "pause"})
        self.edit(100, lambda b: b.replace("可用", "免費"))
        self.merge(bad)  # no approval, no checks
        self.close(96, issue=True)  # its PR stays open
        self.lose()
        self.rebuild()
        self.go()
        self.settle(20)
        self.assertEqual(self.status(97)["state"], "已結案")
        self.assertEqual([self.status(n)["state"] for n in (96, 98, 100)], ["等 Ifan"] * 3)
        self.assertEqual([self.started(n) for n in (100, 127)], [0, 0])
        self.assertTrue(weak)

    def test_s16_rebuild_keeps_the_stop_on_started_work(self):
        self.issue(98)
        self.issue(99)
        self.batch(98, 99)
        self.both(99, scores=TWO, affected=[{"issue": 98, "sections": ["參考"], "reason": "x"}])
        self.go()
        first = self.deliver(98)
        self.wait(98, "等 CI")
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.wait(99, "等 Ifan")
        self.lose()
        self.rebuild()
        self.go()
        self.settle(4)
        self.decide(98, self.ticket(98)[0])
        self.settle(20)
        self.assertFalse(self.log("resume 98"))
        self.assertIn(keys[0], self.status(98)["reason"])
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: self.log("resume 98"))
        self.assertTrue(first)

    def test_s18_rebuild_after_a_first_look_and_twice(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.deliver(99)
        self.wait(99, "等 CI")
        self.lose()
        self.s.request("control", {"op": "wake"})
        self.settle(4)  # the first look created plain items
        claim = self.s.request("control", {"op": "recover"})["recovering"]
        self.settle(6)
        self.assertEqual(self.s.request("dump")["items"], {})
        self.recover()  # interrupted before its order was sent
        order, _ = self.recover()
        self.assertEqual(order["claim"], claim)
        self.s.request("control", order)
        self.assertEqual(len([c for c in self.comments(99) if "復原後" in c]), 1)
        with self.assertRaises(Exception):
            self.s.request("control", {"op": "recover"})

    # Standing still

    def test_s20_no_report_and_unfinished_files(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        self.running(99)
        self.set(dirty=True)
        self.stop(99)
        self.wait(99, "等 Ifan")
        self.s.until(lambda: self.mails("未提交或未推送"))
        self.assertIsNone(self.status()["tick_error"])
        self.assertEqual((self.status()["owner"], self.started(127)), (99, 0))
        self.decide(99, self.ticket(99)[0])
        self.s.until(lambda: self.log("Retained files"))

    def test_s21_a_failed_ending_is_repeated(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.set(down=["ssh-forget"])
        self.close(99, pr)
        self.s.until(lambda: self.state(99)["settle"])
        self.settle(10)
        self.assertEqual(self.started(99), 1)
        self.set(down=[])
        self.s.until(lambda: self.started(99) == 2)

    def test_s21_cancelling_a_silent_run_frees_the_other_host(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.red(pr)
        self.s.until(lambda: self.log("resume 99 CI failed"))
        self.close(99, pr, issue=True)
        self.stop(99)
        self.wait(99, "已結案")
        self.running(127)

    def test_s22_repeated_failure_is_not_success(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        ok = self.status()["last_ok"]
        self.set(down=["board"])
        self.settle(12)
        s = self.status()
        self.assertGreater(s["last_tick"], s["last_ok"])
        self.assertLess(s["last_ok"] - ok, 5)
        self.set(down=["ssh"])
        self.s.until(lambda: self.mails("連不到實作機"), 60)
        self.set(down=[])
        self.s.until(lambda: self.status()["offline"] is None)
        self.settle(3)
        self.assertEqual(len(self.mails("已恢復：連得到實作機")), 1)
        self.assertTrue(all(m["alert"] for m in self.mails("連得到實作機") + self.mails("連不到實作機")))

    # The smaller findings

    def test_r01_the_report_overtakes_the_launch_receipt(self):
        self.issue(99)
        self.batch(99)
        self.set(down=["ssh-start-receipt"])
        self.go()
        self.s.until(lambda: self.started(99))
        self.deliver(99)
        self.set(down=[])
        self.wait(99, "等 CI")
        self.assertTrue(self.state(99)["branch"] and self.state(99)["agent"])
        self.s.until(lambda: self.status()["owner"] is None)
        self.assertEqual(self.started(99), 1)

    def test_r03_the_wording_of_a_warning_does_not_decide(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        touch = [{"issue": 100, "sections": ["參考"], "reason": "x"}]
        self.both(
            99, affected=touch, sensitive=[{"kind": "permission", "evidence": "#99 新增權限，另見 #100"}]
        )
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 Ifan")
        self.green(pr)
        self.settle(20)
        self.assertFalse(self.log(f"ready {pr}"))

    def test_r05_only_the_missing_model_is_asked_again(self):
        self.issue(99)
        self.batch(99)
        self.script(99, claude=[{}], codex=[{"quota": True}, {"quota": True}, {}])
        self.go()
        self.deliver(99)
        self.wait(99, "等 CI")
        asked = [x[1] for x in self.w.read()["asked"]]
        self.assertEqual((asked.count("claude"), asked.count("codex")), (1, 3))

    def test_r07_a_preview_whose_answer_was_lost_can_be_stopped(self):
        self.prototype()
        self.s.request("control", {"op": "pause"})
        self.s.until(lambda: self.status()["owner"] is None)
        run = self.state(98)["run"]
        self.s.call("preview-start", {"run": run})
        self.s.until(lambda: self.status()["preview"])
        self.s.request("control", {"op": "preview", "issue": "stop"})
        self.s.until(lambda: self.log("preview stopped"))
        self.s.until(lambda: not self.status()["preview"])

    def test_r08_the_issue_is_assigned_although_mail_is_down(self):
        self.issue(99)
        self.batch(99)
        self.set(down=["mail"])
        self.go()
        r = self.running(99)
        pr, _ = self.commit(r)
        self.merge(pr)
        self.s.until(lambda: self.w.read()["issues"]["99"].get("assigned"))
        self.assertEqual(self.state(99)["assigned"], "late")

    def test_r12_the_batch_comment_names_the_affected_and_the_answer(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.both(99, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}])
        self.go()
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.assertIn("影響  #100「參考」", self.comments(900)[0])
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: f"決議 `{ticket}`" in self.comments(900)[0])
        self.assertIn("解除 " + keys[0], self.comments(900)[0])
        self.assertEqual(len(self.comments(900)), 1)


class Second(Steps):
    """The second review, limited to what Ifan, the bot and the App can really run into."""

    def body_of(self, pr, text):
        with self.w.open() as w:
            w["prs"][str(pr)]["body"] = text

    def pr_state(self, pr, state):
        with self.w.open() as w:
            w["prs"][str(pr)]["state"] = state

    def test_a01_acceptance_changed_after_the_analysis_then_merged(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        before = len(self.w.read()["asked"])
        self.edit(99, lambda b: b.replace("可用", "新的驗收"), OWNER)
        self.review(pr, "APPROVED")
        self.merge(pr)
        self.wait(99, "已結案")
        self.assertEqual([x[2] for x in self.w.read()["asked"][before:]], ["late", "late"])

    def test_a03_update_branch_is_taken_over_after_a_look(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.s.until(lambda: self.status()["owner"] is None)
        run = self.state(99)
        with self.w.open() as w:
            # The button moves the branch on GitHub. The checkout still has the older commit.
            w["remote"] = {run["branch"]: "c" * 40}
            w["prs"][str(pr)]["sha"] = "c" * 40
        self.s.call("inspect", {})
        self.s.until(lambda: self.log("resume 99 The PR changed"))
        self.assertEqual(self.w.read()["branches"][run["branch"]], "c" * 40)

    def test_a07_the_target_is_merged_while_the_analysis_runs(self):
        self.issue(98)
        self.issue(99)
        self.issue(100, "Depends-on: #98 merged")
        self.batch(98, 99, 100)
        self.go()
        first = self.deliver(98)
        self.green(first)
        self.wait(98, "等 Ifan")
        r = self.running(99)
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[{**FINDING, "targets": [98]}], reviewer=reviewer)
        self.stop(99)
        self.wait(99, "分析中")
        self.review(first, "APPROVED")
        self.merge(first)
        ticket, keys = self.ticket(99)
        self.settle(20)
        self.assertEqual(self.started(100), 0)
        self.decide(99, ticket, release=keys)
        self.running(100)

    def test_a18_description_changed_and_changed_back(self):
        self.issue(99)
        self.batch(99)
        self.go()
        r = self.running(99)
        pr, reviewer = self.commit(r, body="A")
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.wait(99, "分析中")
        first = self.state(99)["event"]["key"]
        self.body_of(pr, "B")
        self.s.until(lambda: self.state(99)["event"]["key"] != first)
        self.body_of(pr, "A")
        self.wait(99, "等 CI")

    def test_a19_pr_closed_by_mistake_and_reopened(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.pr_state(pr, "closed")
        self.wait(99, "分析中")
        self.pr_state(pr, "open")
        self.wait(99, "等 CI")
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.pr_state(pr, "closed")
        self.s.until(lambda: self.started(99) == 2)

    def test_b07_continue_first_and_release_later(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.both(99, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}])
        self.go()
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.decide(99, ticket)
        self.settle(10)
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: "解除 " + keys[0] in self.comments(900)[0])
        self.assertEqual(self.comments(900)[0].count(f"決議 `{ticket}`"), 1)

    def test_a05_an_approved_test_draft_waits_for_its_resume_after(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", level=HARD)
        self.batch(99, 98)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.review(pr, "COMMENTED", "/tests-ok")
        self.settle(20)
        self.assertEqual(self.log("resume 99"), [])

    def test_a25_an_issue_that_became_hard_needs_the_test_draft(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.question(99)
        ticket, _ = self.ticket(99)
        self.edit(99, lambda b: b.replace("standard。", HARD), OWNER)
        self.decide(99, ticket)
        self.s.until(lambda: self.log("resume 99"))
        with self.s.agent() as a:
            self.assertEqual(a.run(self.state(99)["run"])["required"], "tests")

    def test_a21_a_run_with_a_preview_is_not_forgotten(self):
        self.issue(99)
        self.batch(99)
        self.go()
        run = self.running(99)["id"]
        with self.s.agent() as a:
            a.s["preview"] = {"run": run, "since": 0}
            with self.assertRaisesRegex(ValueError, "preview"):
                a.forget(run)
            a.s["preview"] = None

    def test_b12_a_finished_issue_is_reopened_and_redone(self):
        self.issue(99)
        self.batch(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        self.approve(self.deliver(99), 99)
        with self.w.open() as w:
            w["issues"]["99"].update(state="open", closed_by=None)
        self.wait(99, "等 Ifan")
        self.decide(99, self.ticket(99)[0], result="redo")
        self.s.until(lambda: self.started(99) == 2)

    # One coincidence away, and cheap to rule out

    def test_a04_a_description_changed_after_the_approval_is_looked_at_again(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", level=HARD)
        self.batch(99, 98)
        self.go()
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.review(pr, "COMMENTED", "/tests-ok")
        self.s.until(lambda: self.state(99)["phase"] == "queued")
        before, old = len(self.w.read()["asked"]), self.state(99)["resume"]
        self.body_of(pr, "改過")
        self.s.until(lambda: len(self.w.read()["asked"]) > before and self.state(99)["phase"] == "queued")
        self.assertNotEqual(self.state(99)["resume"]["body"], old["body"])

    def test_a09_findings_of_a_replaced_version_are_settled_first(self):
        self.issue(98)
        self.issue(99)
        self.batch(98, 99)
        self.script(99, claude=[{}], codex=[{"quota": True}, {}])
        self.go()
        first = self.deliver(98)
        self.wait(98, "等 CI")
        r = self.running(99)
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[{**FINDING, "targets": [98]}], reviewer=reviewer)
        self.stop(99)
        self.s.until(lambda: self.state(99)["quota_since"] and self.status()["owner"] is None)
        self.red(first)
        self.commit(r, n=pr)
        self.stop(99)
        self.s.until(lambda: self.log("resume 99"))
        self.settle(10)
        self.assertEqual(self.log("resume 98"), [])

    def test_a17_an_errored_session_waits_for_an_unknown_impact(self):
        self.issue(98)
        self.issue(99)
        self.batch(98, 99)
        self.go()
        first = self.deliver(98)
        self.wait(98, "等 CI")
        r = self.running(99)
        self.commit(r)
        with self.w.open() as w:
            w["prs"][str(first)]["sha"] = "e" * 40
        self.merge(first)
        self.wait(98, "等 Ifan")
        self.stop(99)
        self.settle(40)
        self.assertEqual(self.log("resume 99"), [])
        self.decide(98, self.ticket(98)[0])
        self.s.until(lambda: self.log("resume 99"))

    def test_a20_an_unsure_delivery_is_asked_about_until_it_is_visible(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.question(99)
        ticket, _ = self.ticket(99)
        run = self.state(99)["run"]
        real = agent.Agent.resume
        self.addCleanup(setattr, agent.Agent, "resume", real)
        agent.Agent.resume = lambda a, *_, **k: {"unsure": "message delivery unknown"}
        hub.Hub.question, asked = self.failing(hub.Hub.question)
        self.decide(99, ticket)
        self.s.until(lambda: asked["n"] >= 3)
        asked["down"] = False
        self.wait(99, "等 Ifan")
        self.assertEqual(self.state(99)["run"], run)

    def failing(self, real):
        """The question cannot be posted for a while."""
        asked = {"n": 0, "down": True}
        self.addCleanup(setattr, hub.Hub, "question", real)

        def question(*args, **values):
            asked["n"] += 1
            if asked["down"]:
                raise RuntimeError("simulated outage: question")
            return real(*args, **values)

        return question, asked

    def test_a23_a_model_that_failed_twice_stays_missing(self):
        self.issue(99)
        self.batch(99)
        self.script(99, claude=[{"bad": "x"}, {"bad": "登入過期"}, {}], codex=[{"quota": True}, {}])
        self.go()
        self.deliver(99)
        self.wait(99, "等 Ifan")
        self.s.until(lambda: self.mails("缺評原因（claude）：登入過期"))
        self.assertNotIn("登入過期", "".join(self.comments(99) + self.comments(900)))  # both are public
        self.assertEqual([x[1] for x in self.w.read()["asked"]].count("claude"), 2)
        self.assertIn("缺評：claude", self.comments(99)[0])

    def test_a_question_about_a_file_is_scored_before_there_is_a_pr(self):
        named = "backend/internal/usecase/refused_test.go"
        self.issue(99)
        self.batch(99)
        self.both(99, scores={"clarity": 1}, evidence=f"{named} 斷言不留鍵")
        self.go()
        self.question(99, evidence=f"{named}:21")
        self.wait(99, "等 Ifan")
        self.assertNotIn("缺評", "".join(self.comments(99) + self.comments(900)))

    def test_a26_a_failed_draft_step_does_not_hide_a_new_version(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        pr = self.deliver(99)
        self.running(100)
        self.deliver(100)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.set(down=["ssh-draft"])
        with self.w.open() as w:
            w["prs"][str(pr)]["sha"] = "e" * 40
        self.settle(6)
        self.assertNotEqual(self.state(99)["phase"], "review")

    def test_a16_a_failed_start_is_not_repeated_blindly(self):
        self.issue(100)
        self.batch(100)
        self.set(down=["ssh-start"], tries=0)
        self.go()
        self.s.until(lambda: self.status(100)["state"] == "實作中")
        self.assertEqual(self.w.read()["tries"], 1)

    def test_a22_the_answer_arrives_before_the_result_is_settled(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.both(99, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}],
                  sensitive=[{"kind": "money", "evidence": "#99「驗收條件」"}])  # fmt: skip
        self.go()
        self.set(down=["ssh-ack"])
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.decide(99, ticket)
        self.settle(6)
        self.set(down=[])
        self.wait(99, "等 CI")
        self.assertTrue(spec.holds(self.body(100)))


class Third(Steps):
    """The third review, limited to a batch that runs while Ifan only reviews, merges and answers."""

    def test_t02_a_dependency_added_with_an_answer_counts_after_the_checkpoint(self):
        self.issue(98)
        self.issue(99, "Resume-after: #98 merged", level=HARD)
        self.issue(101)
        self.batch(98, 99, 101)
        self.go()
        self.approve(self.deliver(98), 98)
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.review(pr, "COMMENTED", "/tests-ok")
        self.s.until(lambda: self.log("resume 99"))
        self.question(99)
        ticket, _ = self.ticket(99)
        self.edit(99, lambda b: b.replace("#98 merged", "#98 merged\nResume-after: #101 merged"), OWNER)
        self.decide(99, ticket)
        self.settle(30)
        self.assertEqual(len(self.log("resume 99")), 1)
        self.approve(self.deliver(101), 101)
        self.s.until(lambda: len(self.log("resume 99")) == 2)

    def test_t06_a_merged_but_held_prototype_is_no_milestone(self):
        self.issue(97)
        self.issue(98, "Resume-after: #97 merged", title="原型走查：頁面")
        self.issue(99)
        self.issue(101, "Depends-on: #98 prototype-ok", "Depends-on: #99 merged")
        self.batch(97, 98, 99, 101)
        self.go()
        self.approve(self.deliver(97), 97)
        proto = self.checkpoint(98, "prototype")
        self.wait(98, "等先審")
        self.review(proto, "COMMENTED", "/prototype-ok")
        self.s.until(lambda: self.log("resume 98"))
        self.deliver(98)
        self.green(proto)
        self.wait(98, "等 Ifan")
        self.both(99, scores=TWO, affected=[{"issue": 98, "sections": ["參考"], "reason": "x"}])
        pr = self.deliver(99)
        ticket, keys = self.ticket(99)
        self.review(proto, "APPROVED")
        self.merge(proto)
        self.settle(4)
        self.decide(99, ticket)
        self.approve(pr, 99)
        self.settle(20)
        self.assertEqual(self.started(101), 0)
        self.decide(99, ticket, release=keys)
        self.running(101)

    def test_t11_redo_works_for_every_question_that_offers_it(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.both(99, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}])
        self.go()
        pr = self.deliver(99)
        ticket, keys = self.ticket(99)
        self.wait(99, "等 Ifan")
        self.decide(99, ticket, result="redo")
        self.settle(6)
        self.close(99, pr=pr)
        self.s.until(lambda: self.started(99) == 2)
        self.settle(20)
        self.assertEqual(self.started(99), 2)
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: not spec.holds(self.body(100)))
        self.assertEqual(self.started(99), 2)

    def test_t12_a_kept_checkout_that_waits_for_new_work_is_reported(self):
        self.issue(99)
        self.batch(99)
        self.go()
        self.running(99)
        self.set(dirty=True)
        self.question(99)
        ticket, _ = self.ticket(99)
        self.issue(100)
        self.batch(99, 100)
        self.edit(99, lambda b: b.replace("## 相依\n", "## 相依\n\nDepends-on: #100 merged"), OWNER)
        self.decide(99, ticket)
        self.s.until(lambda: self.mails("工作目錄"))
        self.assertEqual(self.started(100), 0)
        self.set(dirty=False)
        self.running(100)

    def test_t14_a_call_that_always_fails_is_reported(self):
        self.issue(100)
        self.batch(100)
        self.set(down=["ssh-start"])
        self.go()
        self.s.until(lambda: self.mails("連續失敗") or self.mails("無法開始"), 60)


if __name__ == "__main__":
    unittest.main()
