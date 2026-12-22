"""Acceptance on a real Restate server (design 2.1, section 10). GitHub, Paseo, models and mail are simulated.

Set RESTATE_SERVER or put restate-server on PATH. Item 12 needs the real hosts and accounts.
"""

import json
import time
import unittest

import flowsim
from flow import spec
from target import APP, BOT, OWNER

DEPS = "## 目標\n\n做 {n}。\n\n## 驗收條件\n\n- [ ] 可用\n\n## 參考\n\n舊說明。\n\n## 相依\n\n{deps}\n\n## 等級\n\n{level}\n"
HARD = "hard（domain）。backend/\n\n## 規則編號\n\nLEASE-001"
TWO = {"clarity": 2, "change": 2, "breadth": 1}


@unittest.skipUnless(flowsim.SERVER, "restate-server not found")
class Acceptance(unittest.TestCase):
    def setUp(self):
        self.s = flowsim.Stack()
        self.w = self.s.world
        self.addCleanup(self.finish)

    def finish(self):
        self.s.close()

    # The outside world

    def issue(self, n, *deps, title=None, level="standard。", state="open"):
        with self.w.open() as w:
            w["issues"][str(n)] = {
                "number": n, "title": title or f"單 {n}", "author": OWNER, "state": state, "labels": [],
                "body": DEPS.format(n=n, deps="\n".join(deps), level=level), "comments": [], "edits": [],
            }  # fmt: skip

    def batch(self, *members, number=900):
        body = f"<!-- stds:batch v=2 count={len(members)} -->\n" + "\n".join(
            f"{i}. #{n}" for i, n in enumerate(members, 1)
        )
        with self.w.open() as w:
            w["issues"][str(number)] = {
                "number": number, "title": "批次", "author": OWNER, "state": "open", "labels": [],
                "body": body, "edits": [], "comments": (w["issues"].get(str(number)) or {"comments": []})["comments"],
            }  # fmt: skip

    def script(self, n, **vendors):
        with self.w.open() as w:
            w["scores"][str(n)] = vendors

    def both(self, n, **answer):
        self.script(n, claude=[answer], codex=[answer])

    def go(self):
        self.s.request("control", {"op": "unpause"})

    def status(self, n=None):
        s = self.s.request("status")
        return (
            s
            if n is None
            else next((i for i in s["issues"] if i["issue"] == n), {"state": None, "reason": None})
        )

    def wait(self, n, state, limit=30):
        try:
            self.s.until(lambda: self.status(n)["state"] == state, limit)
        except AssertionError:
            self.fail(f"#{n} never reached {state}: {json.dumps(self.status(), ensure_ascii=False, indent=1)}\n"
                      + (self.s.folder / "app.log").read_text()[-3000:])  # fmt: skip

    def settle(self, seconds=2.5):
        time.sleep(seconds)

    def started(self, n):
        return self.w.read()["log"].count(f"start {n}")

    def log(self, text):
        return [x for x in self.w.read()["log"] if text in x]

    def mails(self, text=""):
        return [m for m in self.w.read()["mails"] if text in m["subject"] + m["text"]]

    def body(self, n):
        return self.w.read()["issues"][str(n)]["body"]

    # The coordinator agent

    def running(self, n):
        self.wait(n, "實作中")
        try:
            self.s.until(lambda: self._run(n))
        except AssertionError:
            self.fail(f"#{n} has no session: {self.describe()}")
        return self._run(n)

    def describe(self):
        dump = json.dumps(self.s.request("dump"), ensure_ascii=False)
        return "\n".join(
            [dump, str(self.w.read()["log"]), (self.s.folder / "app.log").read_text()[-4000:]]
        )

    def _run(self, n):
        with self.s.agent() as a:
            rows = [r for r in a.s["runs"].values() if r["issue"] == n and r["phase"] == "running"]
        return rows[-1] if rows else None

    def commit(self, r, files=(), body="說明", n=None):
        """Push a commit and open or update the draft PR."""
        with self.w.open() as w:
            w["serial"] += 1
            sha = f"{w['serial']:040x}"
            w["branches"][r["branch"]] = sha
            number = n or r["pr"] or w["serial"]
            p = w["prs"].setdefault(str(number), {
                "number": number, "state": "open", "draft": True, "by": None, "branch": r["branch"], "author": BOT,
                "linked": [r["issue"]], "reviews": [], "checks": {}, "files": [], "body": body,
            })  # fmt: skip
            p.update(sha=sha, body=body)
            p["files"] = [
                {"filename": f, "status": "modified", "changes": 1, "patch": t} for f, t in files
            ]
            w["sessions"][f"rev{w['serial']}"] = {
                "run": r["id"], "issue": r["issue"], "busy": False, "reviewer": True,
                "labels": {"paseo.parent-agent-id": r["agent"]},
            }  # fmt: skip
            return number, f"rev{w['serial']}"

    def stop(self, n):
        with self.w.open() as w:
            for x in w["sessions"].values():
                if x["issue"] == n:
                    x["busy"] = False

    def deliver(self, n, findings=(), files=(), body="說明"):
        r = self.running(n)
        pr, reviewer = self.commit(r, files, body)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=list(findings), reviewer=reviewer)
        self.stop(n)
        return pr

    def checkpoint(self, n, gate):
        r = self.running(n)
        pr, _ = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "checkpoint", pr=pr, gate=gate, findings=[])
        self.stop(n)
        return pr

    def question(self, n):
        r = self.running(n)
        with self.w.open() as w:
            head = w["branches"][r["branch"]]
        data = dict(issue=n, run=r["id"], revision=head, kind="decision",
                    question="同名怎麼比", evidence="LEASE-001", impact="驗收", suggested="不分大小寫")  # fmt: skip
        with self.s.agent() as a:
            a.report(r["id"], "ask", data=data)
        self.stop(n)

    # The owner and CI

    def green(self, pr):
        with self.w.open() as w:
            p = w["prs"][str(pr)]
            p["checks"][p["sha"]] = {"status": "green", "failed": [], "key": ""}

    def red(self, pr):
        with self.w.open() as w:
            p = w["prs"][str(pr)]
            p["checks"][p["sha"]] = {"status": "failed", "failed": ["快段"], "key": p["sha"]}

    def review(self, pr, state, body=""):
        with self.w.open() as w:
            w["serial"] += 1
            p = w["prs"][str(pr)]
            p["reviews"].append({"id": w["serial"], "author": OWNER, "sha": p["sha"], "state": state, "body": body,
                                 "submitted": int(time.time()) + 1, "edited": False})  # fmt: skip

    def merge(self, pr, close=True):
        with self.w.open() as w:
            p = w["prs"][str(pr)]
            p.update(state="merged", by=OWNER, draft=False)
            if close:
                for n in p["linked"]:
                    w["issues"][str(n)].update(state="closed", closed_by=pr)

    def approve(self, pr, n):
        self.green(pr)
        self.wait(n, "等 Ifan")
        self.review(pr, "APPROVED")
        self.merge(pr)
        self.wait(n, "已結案")

    def comments(self, n, author=APP):
        return [c["body"] for c in self.w.read()["issues"][str(n)]["comments"] if c["author"] == author]

    def ticket(self, n):
        self.s.until(lambda: any("stds:question" in c for c in self.comments(n)))
        text = [c for c in self.comments(n) if "stds:question" in c][-1]
        return text.split("ticket=")[1][:10], [
            k for k in text.split("keys=")[1].split(" ")[0].split(",") if k != "-"
        ]

    def decide(self, n, ticket, result="continue", release=(), author=OWNER):
        tail = f" release={','.join(release)}" if release else ""
        with self.w.open() as w:
            w["serial"] += 1
            w["issues"][str(n)]["comments"].append({
                "id": w["serial"], "author": author, "created": int(time.time()) + 1, "edited": False,
                "body": f"<!-- stds:decision ticket={ticket} result={result}{tail} -->\n照建議處理。",
            })  # fmt: skip


class Flow(Acceptance):
    FINDING = {
        "ref": "docs/deferred.md#D-044",
        "targets": [100],
        "sections": ["驗收條件"],
        "kind": "decision",
    }

    def story(self):
        """#99 → #100 → #101 as in the real issues, and #127 behind #97."""
        self.issue(97)
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.issue(101, "Depends-on: #100 merged")
        self.issue(127, "Depends-on: #97 merged")
        self.batch(99, 100, 101, 97, 127)

    def test_01_finding_holds_the_next_issue_and_not_the_unrelated_one(self):
        self.story()
        self.script(99, claude=[{"scores": TWO, "wait": 2}], codex=[{"scores": TWO}])
        self.go()
        pr = self.deliver(99, [self.FINDING])
        # Merged at once, before the analysis is back.
        self.green(pr)
        self.review(pr, "APPROVED")
        self.merge(pr)
        self.wait(99, "分析中")
        self.assertEqual([self.started(n) for n in (97, 100, 101, 127)], [0, 0, 0, 0])
        self.wait(99, "已結案")
        ticket, keys = self.ticket(99)
        self.assertEqual([h["key"] for h in spec.holds(self.body(100))], keys)
        self.assertTrue(self.mails("#99 的影響需要你決定"))
        pr = self.deliver(97)
        self.approve(pr, 97)
        self.running(127)
        self.assertEqual((self.started(100), self.started(101)), (0, 0))
        self.assertEqual(self.status(100)["state"], "等相依")
        self.deliver(127)
        self.decide(99, ticket, release=keys)
        self.running(100)
        self.assertEqual(spec.holds(self.body(100)), [])
        self.assertEqual(self.started(101), 0)

    def test_02_two_holds_are_released_one_by_one(self):
        self.issue(98)
        self.issue(99)
        self.issue(100)
        self.batch(98, 99)
        self.both(98, scores=TWO)
        self.both(99, scores=TWO)
        self.go()
        self.deliver(98, [self.FINDING])
        first, a = self.ticket(98)
        self.deliver(99, [self.FINDING])
        second, b = self.ticket(99)
        self.batch(98, 99, 100)
        self.wait(100, "等相依")
        self.assertEqual(len(spec.holds(self.body(100))), 2)
        # A stranger, and the wrong ticket for the key, change nothing.
        self.decide(98, first, release=a, author="someone")
        self.decide(98, first, release=b)
        self.settle()
        self.assertEqual(len(spec.holds(self.body(100))), 2)
        for _ in range(2):
            self.decide(98, first, release=a)
        self.s.until(lambda: len(spec.holds(self.body(100))) == 1)
        self.settle()
        self.assertEqual([h["key"] for h in spec.holds(self.body(100))], b)
        self.assertEqual(self.started(100), 0)
        self.decide(99, second, release=b)
        self.s.until(lambda: spec.holds(self.body(100)) == [])

    def test_03_merged_without_a_report_starts_nothing(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.issue(127)
        self.batch(99, 100, 127)
        self.go()
        r = self.running(99)
        pr, reviewer = self.commit(r)
        self.green(pr)
        self.review(pr, "APPROVED")
        self.merge(pr)
        # Found by its branch, although no report has named it.
        self.s.until(lambda: self.mails("#99 已合併，但還沒有完成回報"))
        self.stop(99)
        self.s.until(lambda: self.log("resume 99 Report missing"))
        self.settle()
        self.assertEqual((self.started(100), self.started(127)), (0, 0))
        r = self._run(99)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.wait(99, "已結案")
        self.assertTrue([x for x in self.w.read()["asked"] if x[0] == "99"])
        # #127 is unrelated and may take the checkout first.
        if not self.started(100):
            self.deliver(127)
        self.running(100)

    def test_04_nothing_starts_before_the_batch_is_complete(self):
        self.issue(99)
        with self.w.open() as w:
            w["issues"]["99"]["labels"] = ["ready"]
        self.go()
        self.settle()
        self.assertEqual(self.started(99), 0)
        self.batch(99, 100)  # #100 does not exist yet
        self.s.until(lambda: self.mails("批次 #900 無效"))
        self.assertEqual(self.started(99), 0)
        with self.w.open() as w:  # anyone may open an issue in a public repository
            w["issues"]["901"] = {**w["issues"]["900"], "number": 901, "author": "someone",
                                  "body": "<!-- stds:batch v=2 count=1 -->\n1. #99"}  # fmt: skip
        self.settle()
        self.assertEqual(self.started(99), 0)
        self.issue(100)
        self.running(99)

    def test_05_new_head_and_new_description_need_a_new_analysis(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.green(pr)
        self.wait(99, "等 Ifan")
        self.review(pr, "CHANGES_REQUESTED", "請改")
        r = self.running(99)
        self.assertTrue(self.log(f"draft {pr}"))
        self.script(99, claude=[{"wait": 2}], codex=[{}])
        self.deliver(99)
        self.wait(99, "分析中")
        self.green(pr)
        self.assertEqual(len(self.log(f"ready {pr}")), 1)
        self.wait(99, "等 Ifan")
        self.assertEqual(len(self.log(f"ready {pr}")), 2)
        before = len(self.w.read()["asked"])
        with self.w.open() as w:
            w["prs"][str(pr)]["body"] = "說明改了：順便放寬權限"
        self.s.until(lambda: len(self.w.read()["asked"]) >= before + 2)
        self.assertIn("described", [x[2] for x in self.w.read()["asked"][before:]])
        self.wait(99, "等 Ifan")
        # A commit from outside the session sends it back to its coordinator.
        self.commit(r, n=pr)
        self.s.until(lambda: self.log("resume 99 The PR branch changed"))

    def test_06_one_model_fails_or_runs_out_of_quota(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.script(99, claude=[{}], codex=[{"bad": "逾時"}])
        self.go()
        self.deliver(99)
        self.wait(99, "等 Ifan")
        asked = [x[1] for x in self.w.read()["asked"]]
        self.assertEqual((asked.count("claude"), asked.count("codex")), (1, 2))
        self.assertIn("缺評，不給總分", self.comments(900)[0])
        with self.w.open() as w:
            w["scores"]["legacy"] = {"bad": "逾時"}
        self.settle()
        self.assertEqual(self.started(127), 0)
        self.script(127, claude=[{}], codex=[{"quota": True}, {}])
        self.decide(99, self.ticket(99)[0])
        self.wait(99, "等 CI")
        self.deliver(127)
        self.wait(127, "等 CI")
        self.assertEqual(len(self.mails("127")), 0)

    def test_07_a_patch_outside_the_list_writes_nothing(self):
        for n in (99, 97):
            self.issue(n)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 97, 100)
        touch = {
            "scores": {"change": 1},
            "affected": [{"issue": 100, "sections": ["參考", "大小"], "reason": "引用"}],
        }
        self.both(99, **touch)
        self.both(97, **touch)
        good = {"issue": 100, "section": "參考", "replacement": "見 `docs/rules/leasing.md`。"}
        bad = {"issue": 100, "section": "驗收條件", "replacement": "- [ ] 新增"}
        with self.w.open() as w:
            w["scores"]["revise"] = {"ok": {"patches": [good, bad]}}
        text = self.body(100)
        self.go()
        self.deliver(99)
        self.s.until(lambda: self.mails("#99 的影響需要你決定"))
        self.assertEqual(self.body(100).replace("Hold", "").count("leasing.md"), 0)
        self.assertEqual(spec.digest("", text), spec.digest("", self.body(100)))
        with self.w.open() as w:
            w["scores"]["revise"] = {"ok": {"patches": [good]}}
        self.deliver(97)
        self.s.until(lambda: "leasing.md" in self.body(100))
        self.wait(97, "等 CI")
        self.assertIn("已更新 #100「參考」", "".join(self.comments(900)))
        self.assertFalse(self.mails("#97"))

    def test_08_prototype_waits_for_every_backend(self):
        self.issue(98, "Resume-after: #100 merged", "Resume-after: #101 merged", title="設施（原型走查）")
        self.issue(100, "Depends-on: #98 prototype-ok")
        self.issue(101, "Depends-on: #100 merged")
        self.issue(104, title="當事人（原型走查）")
        self.batch(98, 100, 101)
        self.go()
        pr = self.checkpoint(98, "prototype")
        self.wait(98, "等先審")
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.wait(98, "等相依")
        self.assertIn("gate-ok", [x[2] for x in self.w.read()["asked"]])
        self.approve(self.deliver(100), 100)
        self.settle()
        self.assertFalse(self.log("resume 98"))
        self.approve(self.deliver(101), 101)
        self.s.until(lambda: self.log("resume 98 Owner approved prototype"))
        self.running(98)
        self.approve(self.deliver(98), 98)
        self.batch(98, 100, 101, 104)
        pr = self.checkpoint(104, "prototype")
        self.wait(104, "等先審")
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.s.until(lambda: self.mails("#104 原型已通過，但沒有後端單"))
        self.settle()
        self.assertFalse(self.log("resume 104"))

    def test_09_closed_pr_redoes_and_closed_issue_cancels(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.issue(127)
        self.batch(99, 100, 127)
        self.go()
        pr = self.deliver(99)
        self.deliver(127)
        self.wait(99, "等 CI")
        with self.w.open() as w:
            w["prs"][str(pr)]["state"] = "closed"
        self.s.until(lambda: self.started(99) == 2)
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        with self.w.open() as w:
            w["prs"][str(pr)]["state"] = "closed"
            w["issues"]["99"]["state"] = "closed"
        self.s.until(lambda: spec.holds(self.body(100)))
        self.wait(99, "已結案")
        self.assertEqual(self.started(100), 0)
        self.wait(127, "等 CI")

    def test_10_crash_right_after_an_effect(self):
        self.issue(99)
        self.issue(100)
        self.batch(99)
        self.both(99, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}])
        with self.w.open() as w:
            w["crash"] = "launch"
        self.go()
        for effect in ("launch", "comment"):
            self.s.app.wait(30)
            self.s.start_app()
            if effect == "launch":
                self.assertEqual(self.started(99), 1)
                with self.w.open() as w:
                    w["crash"] = "comment"
                self.deliver(99)
        self.wait(99, "等 CI", 60)
        self.assertEqual(self.started(99), 1)
        self.assertEqual(len([c for c in self.comments(99) if "stds:question" in c]), 1)
        self.assertEqual(len(self.comments(900)), 1)
        self.assertEqual(len(spec.holds(self.body(100))), 1)
        self.s.until(lambda: self.mails("#99 的影響需要你決定"))
        self.settle()
        self.assertEqual(len(self.mails("#99 的影響需要你決定")), 1)

    def test_10b_both_processes_killed_while_waiting(self):
        self.issue(99)
        self.batch(99)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.s.kill(self.s.server)
        self.s.kill(self.s.app)
        self.green(pr)
        self.s.start_app()
        self.s.start_server()
        self.wait(99, "等 Ifan", 60)
        self.assertEqual(self.started(99), 1)

    def test_11_state_lost_then_rebuilt_from_github(self):
        import shutil

        from flow import recover, service

        self.issue(97)
        self.issue(98)
        self.issue(99)
        self.issue(100)
        self.issue(127)
        self.batch(97, 98, 99, 100, 127)
        self.both(98, scores=TWO, affected=[{"issue": 100, "sections": ["參考"], "reason": "x"}])
        self.go()
        self.approve(self.deliver(97), 97)
        self.deliver(98)
        ticket, keys = self.ticket(98)
        self.running(99)
        # Everything Restate knew is gone, including the hold it had just written.
        self.s.kill(self.s.server)
        shutil.rmtree(self.s.folder / "r")
        self.s.start_server()
        from flow.ctl import http_json

        http_json(
            self.s.sock("admin"),
            "POST",
            "/deployments",
            {"uri": f"http://127.0.0.1:{self.s.port}", "force": True},
        )
        order, report = recover.rebuild(flowsim.SimEnv(self.s.folder).hub, int(time.time()))
        self.s.request("control", order)
        self.assertEqual(service.KEY, "STDS")
        self.wait(97, "已結案")
        self.wait(98, "等 Ifan")
        self.wait(99, "等 Ifan")
        self.assertEqual(len(report), 2)
        self.assertTrue(self.status()["paused"])
        self.stop(99)
        self.go()
        self.settle()
        # Nothing was sent twice and the hold still works.
        self.assertEqual([self.started(n) for n in (97, 98, 99, 100)], [1, 1, 1, 0])
        self.assertEqual([h["key"] for h in spec.holds(self.body(100))], keys)
        self.decide(98, ticket, release=keys)
        self.s.until(lambda: not spec.holds(self.body(100)))

    def test_14_tests_first_ci_repair_and_answer(self):
        self.issue(99, level=HARD)
        self.batch(99)
        clause = {"path": "docs/rules/leasing.md", "quote": "名稱比對不分大小寫，儲存時保留輸入的寫法。"}
        self.go()
        r = self.running(99)
        self.assertEqual(r["required"], "tests")
        with self.w.open() as w:
            w["scores"]["99/ask"] = {v: [{"answer": clause}] for v in ("claude", "codex")}
        self.question(99)
        self.s.until(lambda: self.log("resume 99 Planning decision accepted"))
        self.assertTrue(any("依文件作答" in c for c in self.comments(99)))
        self.assertFalse(self.mails())
        pr = self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.review(pr, "COMMENTED", "少了邊界案例")
        self.s.until(lambda: self.log("resume 99 Owner requested changes"))
        self.checkpoint(99, "tests")
        self.wait(99, "等先審")
        self.review(pr, "COMMENTED", "/tests-ok")
        self.s.until(lambda: self.log("resume 99 Owner approved tests"))
        for _ in range(3):
            self.deliver(99)
            self.wait(99, "等 CI")
            self.red(pr)
            self.s.until(lambda: self.status(99)["state"] == "實作中")
        self.deliver(99)
        self.wait(99, "等 CI")
        self.red(pr)
        self.wait(99, "等 Ifan")
        self.assertTrue(self.mails("CI 修不好"))

    def test_15_question_for_the_owner_continues_by_itself(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        self.question(99)
        self.wait(99, "等 Ifan")
        self.s.until(lambda: self.mails("舊系統不分大小寫（a.php:3）"))
        self.assertTrue(self.mails("同名怎麼比"))
        # The old system is private. Nothing about it reaches the public repository or a score.
        self.assertNotIn("a.php", json.dumps(self.w.read()["issues"]))
        self.assertTrue(self.w.read()["issues"]["99"]["assigned"])
        self.running(127)
        self.decide(99, self.ticket(99)[0])
        self.deliver(127)
        self.running(99)
        self.assertEqual(len(self.log("resume 99")), 1)

    def test_11b_older_backup_cannot_act_alone_or_forget_newer_holds(self):
        import shutil

        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 100)
        self.go()
        pr = self.deliver(99)
        self.wait(99, "等 CI")
        self.s.request("control", {"op": "pause"})
        self.s.kill(self.s.server)
        live, saved = self.s.folder / "r", self.s.folder / "saved"
        shutil.copytree(live, saved, ignore=shutil.ignore_patterns("*.sock"))
        self.s.start_server()
        self.go()
        self.approve(pr, 99)
        self.running(100)
        with self.w.open() as w:
            i = w["issues"]["100"]
            i["body"] = spec.add_hold(i["body"], "H99-later0-100", 99, "0" * 10)
            i["edits"].append({"by": APP, "at": flowsim.stamp()})
        self.s.kill(self.s.server)
        shutil.rmtree(live)
        shutil.copytree(saved, live)
        # Opened for inspection without the signing key: the live service refuses its old timers.
        before = self.w.read()["log"]
        self.s.start_server(signed=False)
        self.settle()
        self.assertEqual(self.w.read()["log"], before)
        self.s.kill(self.s.server)
        # Restored for real: paused, and the newer hold comes from GitHub.
        self.s.start_server()
        self.wait(99, "已結案")
        self.assertTrue(self.status()["paused"])
        self.stop(100)
        self.go()
        self.settle()
        self.assertEqual((self.started(99), self.started(100)), (1, 1))
        self.assertEqual(self.status(100)["state"], "等相依")

    def test_12a_only_our_restate_may_call_the_service(self):
        import urllib.error
        import urllib.request

        url = f"http://127.0.0.1:{self.s.port}"
        for path, data in (("/discover", None), ("/invoke/Project/control", b'{"op":"unpause"}')):
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(urllib.request.Request(url + path, data=data), timeout=5)
            self.assertEqual(e.exception.code, 401)

    def test_16_outages_change_nothing(self):
        self.issue(99)
        self.batch(99)
        with self.w.open() as w:
            w["down"] = ["ssh", "mail"]
        self.go()
        self.settle()
        self.assertEqual(self.status()["waiting"], "連不到實作機")
        with self.w.open() as w:
            w["down"] = ["mail"]
        self.question(99)
        self.wait(99, "等 Ifan")
        self.s.until(lambda: "mail" in self.status()["faults"])
        self.assertTrue(self.w.read()["issues"]["99"]["assigned"])
        with self.w.open() as w:
            w["down"] = []
        self.s.until(lambda: self.mails("同名怎麼比"), 20)
        with self.w.open() as w:
            w["down"] = ["board"]
        self.s.until(lambda: self.status()["tick_error"])
        with self.w.open() as w:
            w["down"] = []
        self.s.until(lambda: not self.status()["tick_error"], 20)

    def test_17_started_work_is_stopped_without_editing_it(self):
        self.issue(98)
        self.issue(99)
        self.batch(98, 99)
        self.both(99, scores=TWO, affected=[{"issue": 98, "sections": ["參考"], "reason": "x"}])
        self.go()
        first = self.deliver(98)
        self.wait(98, "等 CI")
        text = self.body(98)
        self.deliver(99)
        ticket, keys = self.ticket(99)
        self.green(first)
        self.settle()
        self.assertEqual(self.body(98), text)
        self.assertFalse(self.log(f"ready {first}"))
        self.assertIn("扣住", self.status(98)["reason"])
        self.decide(99, ticket, release=keys)
        self.s.until(lambda: self.log(f"ready {first}"))

    def test_18_edits_by_others_stop_and_owner_edits_continue(self):
        self.issue(99)
        self.issue(100, "Depends-on: #99 merged")
        self.batch(99, 100)
        self.go()
        self.running(99)
        self.wait(100, "等相依")

        def edit(who, text):
            with self.w.open() as w:
                i = w["issues"]["100"]
                i["body"] = i["body"].replace("可用", text)
                i["edits"].append({"by": who, "at": flowsim.stamp()})

        edit(OWNER, "可用而且快")
        self.settle()
        self.assertEqual(self.status(100)["state"], "等相依")
        edit("someone", "可用而且免費")
        self.wait(100, "等 Ifan")
        self.decide(100, self.ticket(100)[0])
        self.wait(100, "等相依")

    def test_19_question_with_unpushed_work_keeps_the_checkout(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        self.running(99)
        with self.w.open() as w:
            w["dirty"] = True
        self.question(99)
        self.wait(99, "等 Ifan")
        self.settle()
        self.assertEqual((self.status()["owner"], self.started(127)), (99, 0))
        self.decide(99, self.ticket(99)[0])
        self.s.until(lambda: self.log("Retained files"))
        self.assertEqual(self.started(127), 0)

    def test_20_unfinished_delivery_and_failure(self):
        self.issue(99)
        self.issue(127)
        self.batch(99, 127)
        self.go()
        self.running(99)
        with self.w.open() as w:
            w["pushed"] = False
        r = self._run(99)
        pr, reviewer = self.commit(r)
        with self.s.agent() as a:
            a.report(r["id"], "pr", pr=pr, findings=[], reviewer=reviewer)
        self.stop(99)
        self.s.until(lambda: self.mails("工作目錄無法交還"))
        self.assertEqual(self.started(127), 0)
        with self.w.open() as w:
            w["pushed"] = True
        r = self.running(127)
        with self.s.agent() as a:
            a.report(r["id"], "fail", reason="測試三次都失敗 internal-detail")
        self.stop(127)
        self.wait(127, "等 Ifan")
        self.s.until(lambda: self.mails("internal-detail"))
        self.assertNotIn("internal-detail", json.dumps(self.w.read()["issues"]))
        self.decide(127, self.ticket(127)[0], result="redo")
        self.s.until(lambda: self.started(127) == 2)

    def test_21_preview_takes_and_returns_the_checkout(self):
        self.issue(98, "Resume-after: #100 merged", title="設施（原型走查）")
        self.issue(100, "Depends-on: #98 prototype-ok")
        self.batch(98, 100)
        self.go()
        pr = self.checkpoint(98, "prototype")
        self.wait(98, "等先審")
        self.s.until(lambda: self.status()["owner"] is None)
        self.s.request("control", {"op": "preview", "issue": 98})
        self.s.until(lambda: self.log("preview 98"))
        self.review(pr, "COMMENTED", "/prototype-ok")
        self.running(100)
        log = self.w.read()["log"]
        self.assertLess(log.index("preview stopped"), log.index("start 100"))

    def test_22_pause_keeps_observing_and_removed_issues_leave(self):
        self.issue(99)
        self.issue(100)
        self.batch(99, 100)
        self.go()
        self.running(99)
        self.s.request("control", {"op": "pause"})
        self.deliver(99)
        self.wait(99, "等 CI")
        self.settle()
        self.assertEqual(self.started(100), 0)
        self.batch(99)
        self.s.until(lambda: self.status(100)["state"] is None)
        self.go()
        self.settle()
        self.assertEqual(self.started(100), 0)
        pr = str(self.status(99)["pr"])
        self.approve(int(pr), 99)
        self.s.until(lambda: self.w.read()["issues"]["900"]["state"] == "closed")

    def test_23_low_scores_are_summed_up_weekly(self):
        self.issue(99)
        self.batch(99)
        self.both(99, scores={"change": 1})
        self.go()
        self.deliver(99)
        self.wait(99, "等 CI")
        dump = self.s.request("dump")
        self.assertEqual(len(dump["project"]["weekly"]), 1)
        self.assertFalse(self.mails())


del Acceptance

if __name__ == "__main__":
    unittest.main()
