"""The people and agents around the flow, as test steps. Used with a real Restate or in process."""

import json
import time
import unittest

import flowsim
from flow import recover, spec
from target import APP, BOT, OWNER

DEPS = "## 目標\n\n做 {n}。\n\n## 驗收條件\n\n- [ ] 可用\n\n## 參考\n\n舊說明。\n\n## 相依\n\n{deps}\n\n## 等級\n\n{level}\n"
HARD = "hard（domain）。backend/\n\n## 規則編號\n\nLEASE-001"
TWO = {"clarity": 2, "change": 2, "breadth": 1}


class Acceptance(unittest.TestCase):
    driver = None

    def setUp(self):
        self.s = self.driver()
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
                      + self.tail())  # fmt: skip

    def settle(self, looks=8):
        """Give the flow time to do something it should not do."""
        if isinstance(self.s, flowsim.Local):
            for _ in range(looks):
                self.s.step()
        else:
            time.sleep(2.5)

    def recover(self):
        claim = self.s.request("control", {"op": "recover"})["recovering"]
        order, report = recover.rebuild(flowsim.SimEnv(self.s.folder).hub, int(flowsim.clock()), claim)
        return order, report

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

    def tail(self):
        path = self.s.folder / "app.log"
        return path.read_text()[-3000:] if path.exists() else ""

    def describe(self):
        dump = json.dumps(self.s.request("dump"), ensure_ascii=False)
        return "\n".join([dump, str(self.w.read()["log"]), self.tail()])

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
            for name, vendor in (("imp", "codex/y"), ("rev", "claude/x")):
                w["sessions"][f"{name}{w['serial']}"] = {
                    "run": r["id"], "issue": r["issue"], "busy": False, "reviewer": True, "provider": vendor,
                    "created": f"{w['serial']}{name}", "labels": {"paseo.parent-agent-id": r["agent"]},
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

    def question(self, n, evidence="LEASE-001"):
        r = self.running(n)
        with self.w.open() as w:
            head = w["branches"][r["branch"]]
        data = dict(issue=n, run=r["id"], revision=head, kind="decision",
                    question="同名怎麼比", evidence=evidence, impact="驗收", suggested="不分大小寫")  # fmt: skip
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
                                 "submitted": int(flowsim.clock()) + 1, "edited": False})  # fmt: skip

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
        rows = [c["body"] for c in self.w.read()["issues"][str(n)]["comments"] if c["author"] == author]
        return [c for c in rows if not c.startswith(spec.STATUS)]

    def board(self, n=900):
        rows = [c["body"] for c in self.w.read()["issues"][str(n)]["comments"]]
        return [c for c in rows if c.startswith(spec.STATUS)]

    def alerts(self):
        """Mails about anything except a normal turn to review."""
        return [m for m in self.mails() if not m["key"].startswith("turn-")]

    def ticket(self, n):
        self.s.until(lambda: any("stds:question" in c for c in self.comments(n)))
        text = [c for c in self.comments(n) if "stds:question" in c][-1]
        return text.split("ticket=")[1][:10], [
            k for k in text.split("keys=")[1].split(" ")[0].split(",") if k != "-"
        ]

    def decide(self, n, ticket, result=None, release=(), author=OWNER, text="照建議處理。"):
        """Without a result: go on as things are, in the word that this question offers for it."""
        if not result:
            offered = any(f"ticket={ticket} result=accept" in c for c in self.comments(n))
            result = "accept" if offered else "continue"
        tail = f" release={','.join(release)}" if release else ""
        with self.w.open() as w:
            w["serial"] += 1
            w["issues"][str(n)]["comments"].append({
                "id": w["serial"], "author": author, "created": int(flowsim.clock()) + 1, "edited": False,
                "body": f"<!-- stds:decision ticket={ticket} result={result}{tail} -->\n{text}",
            })  # fmt: skip
