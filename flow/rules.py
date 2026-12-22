"""The state machine. Which event may move which issue, and what may run next.

Engine works on plain dictionaries that the Restate object loads and saves. Every outside effect goes
through self.fx(name, **arguments), which is a durable, repeatable step. A failed step raises StepFailed
and leaves the issue where it was, so the next wake-up tries again.
"""

import json
from datetime import datetime, timedelta, timezone

from flow import impact, spec, stats

TAIPEI = timezone(timedelta(hours=8))
TERMINAL = ("done", "cancelled")
MERGE_GRACE = 300
IDLE_GRACE = 60
CI_TIMEOUT = 1800
MAX_REPAIRS = 3
QUOTA_RETRY = 900
QUOTA_NOTICE = 6 * 3600
PREVIEW_LIMIT = 7200
STUCK = 2400
FAULTS = 5
PRIORITY = {"changes": 1, "ci": 1, "moved": 1, "respec": 1, "decision": 2, "approved": 3}


class StepFailed(Exception):
    """An outside step gave up for now. State is unchanged, the next tick retries."""


def project():
    return {
        "version": 2,
        "paused": True,
        "owner": None,
        "preview": None,
        "preview_request": None,
        "batches": {},
        "tickets": {},
        "proofs": [],
        "notices": {},
        "weekly": [],
        "week": None,
        "faults": {},
        "stats": {},
        "use": {},
        "use_now": None,
        "last_tick": 0,
        "tick_error": None,
    }


def new_item(n, batch, order, digest):
    return {
        "n": n, "batch": batch, "order": order, "spec": digest, "phase": "queued", "back": None,
        "why": None, "ticket": None, "asks": 0, "attempt": 0, "reason": None,
        "run": None, "turn": 0, "branch": None, "agent": None, "call": None, "reminded": False,
        "pr": None, "gate": None, "passed": None, "approval": None, "delivered": False, "analysed": None,
        "event": None, "event_at": 0, "result": None, "tries": 0, "quota_since": None, "seen": [],
        "resume": None, "stops": {}, "used": [], "repairs": {}, "last_repair": None,
        "since": 0, "missing_since": None, "merged_since": None, "respec": False, "assigned": None,
    }  # fmt: skip


def started(item):
    return bool(item["run"]) or item["phase"] in ("running", "analysing", "gate", "ci", "review")


def display(p, item, row):
    """One of eight states, with the current reason."""
    phase = item["phase"]
    if phase == "analysing":
        return "分析中", "額度用盡，稍後重評" if item["quota_since"] else "影響分析"
    if phase == "running":
        return "實作中", "等回報"
    if phase in ("owner", "review"):
        return "等 Ifan", "PR 審查與合併" if phase == "review" else item["reason"] or "需要決定"
    if phase == "gate":
        return "等先審", {"tests": "測試", "prototype": "原型走查"}[item["gate"]]
    if phase == "ci":
        return "等 CI", item["reason"] or ""
    if phase in TERMINAL:
        return "已結案", "已合併" if phase == "done" else "已取消"
    waits = blocked(item, row)
    return ("等相依", "、".join(waits)) if waits else ("排隊中", item["reason"] or "")


def blocked(item, row):
    """Why a queued issue cannot take the checkout yet, apart from its turn in the queue."""
    if not row:
        return ["讀不到工作單"]
    waits = [row["invalid"]] if row["invalid"] else []
    waits += [f"扣住 {k}" for k in item["stops"]]
    kind = (item["resume"] or {}).get("kind")
    if kind in (None, "decision", "approved"):
        waits += row["waits"]
    if kind is None:
        waits += [f"扣住 {h['key'] or '（格式錯誤）'}" for h in row["holds"]]
        waits += [f"已有開啟的 PR #{n}" for n in row["open_prs"]]
    if kind == "approved" and item["gate"] == "prototype":
        waits += row["resume_waits"] or ([] if row["resume_after"] else ["缺少後端單（Resume-after）"])
    return waits


class Engine:
    def __init__(self, p, items, facts, fx):
        self.p, self.items, self.f, self.fx = p, items, facts, fx
        self.now = facts["now"]
        self.mail = []
        self.members = {}

    def milestones(self):
        return [(n, i["phase"] in TERMINAL, i["passed"]) for n, i in self.items.items()]

    async def tick(self):
        await self.guard("batches", self.batches)
        before = self.milestones()
        await self.guard("decisions", self.decisions)
        await self.guard("reports", self.reports)
        for n in sorted(self.items):
            if n in self.items:
                await self.guard(f"#{n}", self.watch, self.items[n])
        await self.guard("checkout", self.checkout)
        await self.guard("preview", self.previews)
        # The dependency facts are older than a milestone reached just now. Let the next look choose.
        if self.milestones() == before:
            await self.guard("dispatch", self.dispatch)
        await self.guard("close", self.close_batches)
        self.weekly()
        for n in sorted(self.items):
            await self.guard(f"assign #{n}", self.assignment, self.items[n])
        for m in self.mail:
            await self.fx("mail", **m)
        stats.use(self.p, self.items, self.f["agent"], self.now)
        self.p["last_tick"] = self.now
        old = self.now - 60 * 86400
        self.p["notices"] = {k: at for k, at in self.p["notices"].items() if at > old}

    def board(self):
        """What a status query shows. GitHub titles and links are looked up by number, not copied."""
        rows = []
        for n, item in sorted(self.items.items(), key=lambda x: (x[1]["batch"], x[1]["order"])):
            state, reason = display(self.p, item, self.row(n))
            rows.append(
                {"issue": n, "state": state, "reason": reason, "pr": item["pr"], "ticket": item["ticket"]}
            )
        return {"waiting": self.free(), "issues": rows}

    async def guard(self, name, step, *args):
        """One failing issue or service must not stop the others."""
        try:
            await step(*args)
            self.p["faults"].pop(name, None)
        except StepFailed as exc:
            row = self.p["faults"].setdefault(name, {"since": self.now, "count": 0})
            row.update(count=row["count"] + 1, error=str(exc)[:300])
            if row["count"] == FAULTS:
                self.notice(
                    f"fault-{name}-{row['since']}", None, f"{name} 連續失敗",
                    ["系統會繼續重試，沒有放行任何工作。", "原因：" + row["error"]],
                )  # fmt: skip

    def notice(self, key, n, subject, lines, legacy=False):
        """Queue one mail per key. Assignment follows from the issue state.

        legacy asks for a look at the old system first. Its findings appear in this mail only.
        """
        if key not in self.p["notices"]:
            self.p["notices"][key] = self.now
            kind = key.partition("-")[0]
            if kind != "ask":
                self.hit(kind)
            self.mail.append({"key": key, "n": n, "subject": subject, "lines": lines, "legacy": legacy})

    def hit(self, name):
        stats.hit(self.p, name, self.now)

    def row(self, n):
        return self.f["issues"].get(str(n))

    # Batches

    async def batches(self):
        for b in self.f["batch_errors"]:
            self.notice(
                f"batch-{b['number']}-{spec.sha(b['error'])[:8]}", b["number"],
                f"批次 #{b['number']} 無效", [b["error"], "修正批次單前，這批不會派工。"],
            )  # fmt: skip
        valid = {}
        for b in self.f["batches"]:
            no = str(b["number"])
            self.p["batches"][no] = {"sha": b["sha"], "created": b["created"], "members": b["members"]}
            for i, n in enumerate(b["members"]):
                valid[n] = (b["number"], i)
        broken = {b["number"] for b in self.f["batch_errors"]}
        for n, (no, i) in valid.items():
            item, row = self.items.get(n), self.row(n)
            if item:
                item.update(batch=no, order=i)
            elif row and row["state"] == "open":
                self.items[n] = new_item(n, no, i, row["digest"] if row["trusted"] else None)
        for n, item in list(self.items.items()):
            if n in valid or item["phase"] in TERMINAL or item["batch"] in broken:
                continue
            if not started(item) and item["phase"] == "queued":
                del self.items[n]
            else:
                self.notice(
                    f"removed-{n}-{item['run']}", n, f"#{n} 已開工但不在任何批次",
                    ["請決定保留或關閉它的 PR。系統不會再派新工作給它。"],
                )  # fmt: skip
        self.members = valid

    async def close_batches(self):
        for b in self.f["batches"]:
            done = [
                n in self.items
                and self.items[n]["phase"] in TERMINAL
                or n not in self.items
                and (self.row(n) or {}).get("state") == "closed"
                for n in b["members"]
            ]
            if all(done) and not any(t["issue"] in b["members"] for t in self.p["tickets"].values()):
                await self.fx("close_batch", number=b["number"])

    # Questions and decisions

    async def ask(
        self, item, why, title, lines, *, keys=(), block=True, unknown=False, private=(), rule=None
    ):
        """Put one question on the issue and mail it. private lines go into the mail only."""
        n = item["n"]
        ticket = spec.sha([n, why, item["attempt"], item["asks"], list(keys)])[:10]
        url = await self.fx("question", n=n, ticket=ticket, title=title, lines=lines, keys=list(keys))
        item["asks"] += 1
        self.hit("ask-" + (rule or why))
        self.p["tickets"][ticket] = {"issue": n, "keys": list(keys), "block": block, "unknown": unknown}
        if block:
            if item["phase"] != "owner":
                item["back"] = item["phase"]
            item.update(phase="owner", why=why, ticket=ticket, reason=title)
        self.notice(f"ask-{ticket}", n, title, [*lines, *private, "", f"選項與回覆格式：{url}"])
        return ticket

    async def decisions(self):
        given = self.f["decisions"]
        freed = {(t, k) for t, ds in given.items() for d in ds for k in d["release"]}
        for n, row in self.f["issues"].items():
            for h in list(row["holds"]):
                if (h["ticket"], h["key"]) in freed:
                    await self.fx("unhold", n=int(n), key=h["key"])
                    self.hit("unhold")
                    row["holds"].remove(h)
        for item in self.items.values():
            for key, ticket in list(item["stops"].items()):
                if (ticket, key) in freed:
                    del item["stops"][key]
                    self.hit("unhold")
        for ticket, t in list(self.p["tickets"].items()):
            ds = given.get(ticket) or []
            t["keys"] = [k for k in t["keys"] if (ticket, k) not in freed]
            if ds:
                t["unknown"] = False
                item = self.items.get(t["issue"])
                if t["block"] and item and item["ticket"] == ticket:
                    await self.decide(item, ds[-1])
                t["block"] = False
            if not t["keys"] and not t["block"] and not t["unknown"]:
                del self.p["tickets"][ticket]

    async def decide(self, item, d):
        """Apply the owner's answer to the issue that asked."""
        why = item["why"]
        if d["result"] == "redo":
            await self.redo(item)
            self.hit("redo")
            return
        back = item["back"]
        item.update(why=None, ticket=None, reason=None, back=None)
        if why == "impact":
            await self.settle(item, item["event"])
        elif why == "unreported":
            item["phase"] = back
            await self.begin(
                item, "late", head=(self.pr(item) or {}).get("sha"), pr=item["pr"], trigger=d["id"]
            )
        elif why == "proof":
            item["phase"] = "done"
            self.hit("done")
        elif why in ("untrusted", "closed-issue"):
            row = self.row(item["n"])
            item.update(phase=back, spec=row["digest"], respec=bool(item["run"]))
        elif item["agent"]:
            if why == "ci":
                item.update(repairs={}, last_repair=None)
            self.queue(item, "decision", comment=d["id"])
        else:
            item.update(phase="queued", run=None, call=None, attempt=item["attempt"] + 1)
            if self.p["owner"] == item["n"]:
                self.p["owner"] = None

    def queue(self, item, kind, **values):
        item.update(phase="queued", resume={"kind": kind, **values}, reason=None)

    async def redo(self, item):
        """A new run on a new branch. The old branch stays on GitHub."""
        if item["run"]:
            await self.fx("forget", run=item["run"])
        if self.p["owner"] == item["n"]:
            self.p["owner"] = None
        fresh = new_item(item["n"], item["batch"], item["order"], item["spec"])
        keep = ("attempt", "asks", "seen", "used", "stops", "assigned")
        fresh.update({k: item[k] for k in keep}, attempt=item["attempt"] + 1)
        item.clear()
        item.update(fresh)

    # Events and their analysis

    async def reports(self):
        for r in self.f["reports"]:
            item = self.items.get(r["issue"])
            if not item or item["run"] != r["run"] or item["turn"] != r["turn"]:
                continue
            if item["phase"] != "running":
                # Already recorded. The implementation host may have missed the acknowledgement.
                if item["phase"] != "analysing" and not item["call"]:
                    await self.fx("ack", id=r["id"])
                continue
            item["call"] = None
            if r.get("pr"):
                item["pr"] = r["pr"]
            if r["type"] == "checkpoint":
                item["gate"] = r["gate"]
            extra = {k: r[k] for k in ("findings", "ask", "reason", "gate") if k in r}
            await self.begin(
                item,
                r["type"],
                head=r["head"],
                pr=r.get("pr"),
                run=r["run"],
                turn=r["turn"],
                report=r["id"],
                **extra,
            )

    async def begin(self, item, kind, **event):
        """Record the event first. From here on nothing else starts until its analysis is settled."""
        pr = self.pr(item) or {}
        event = {"n": item["n"], "type": kind, "batch": item["batch"], "body": pr.get("body"), **event}
        key = spec.sha(event)[:16]
        if key in item["seen"]:
            return
        if kind == "cancel":
            event["dependents"] = sorted(
                int(n)
                for n, row in self.f["issues"].items()
                if item["n"] in row["needs"] and row["state"] == "open"
            )
        event["key"] = key
        item["seen"] = [*item["seen"], key][-40:]
        item.update(
            back=item["phase"], phase="analysing", event=event, event_at=self.now,
            result=None, tries=0, quota_since=None, reason=None,
        )  # fmt: skip
        await self.analyse(item)

    async def analyse(self, item, delay=0):
        view = {
            n: {"started": started(self.items[int(n)]) if int(n) in self.items else False}
            for n in self.f["issues"]
        }
        await self.fx("analyse", event=item["event"], attempt=item["tries"], view=view, delay=delay)

    async def conclude(self, item):
        """Limits first, then the public result, then the next phase. Any failed step repeats all of it."""
        r, ev, n = item["result"], item["event"], item["n"]
        if r["status"] == "quota":
            item.update(result=None, tries=item["tries"] + 1, quota_since=item["quota_since"] or self.now)
            if self.now - item["quota_since"] >= QUOTA_NOTICE:
                self.notice(
                    f"quota-{ev['key']}", n, f"#{n} 的影響分析等額度超過 6 小時",
                    ["額度恢復後會自動重評。期間不派新工作。"],
                )  # fmt: skip
            await self.analyse(item, QUOTA_RETRY)
            self.hit("quota-wait")
            return
        done, notify, reasons = "照原流程", r["notify"], list(r["hard"])
        if r["status"] == "unclear":
            reasons.append("材料不足以界定影響範圍")
        if r["missing"]:
            reasons.append("缺評：" + "、".join(r["missing"]))
        if r["total"] is not None and (r["total"] >= r["threshold"] or 3 in r["axes"]):
            reasons.append(f"影響 {r['total']} 分（閾值 {r['threshold']}）")
        answer = r["answer"] if ev["type"] == "ask" and not notify and r["total"] == 0 else None
        block, comment, ticket = False, None, ev["key"][:10]
        summary = next((s["summary"] for s in r["sheets"].values()), "")
        if notify or ev["type"] == "ask" and not answer:
            keys = await self.restrain(n, ticket, r["affected"]) if notify else []
            about_self = [h for h in r["hard"] if not any(f"#{a['issue']}" in h for a in r["affected"])]
            block = bool(ev["type"] == "ask" or r["status"] != "scored" or about_self or not keys)
            if ev["type"] == "ask":
                q = ev["ask"]
                title = f"#{n} 需要規劃決定"
                lines = [f"{label}：{q[k]}" for label, k in
                         (("問題", "question"), ("證據", "evidence"), ("影響", "impact"), ("建議", "suggested"))]  # fmt: skip
                lines += [f"影響分析：{x}" for x in reasons]
            else:
                title = f"#{n} 的影響需要你決定"
                lines = [summary, *reasons]
                if block:
                    lines.append(f"#{n} 本身也在等這個決定。")
            url = await self.fx("question", n=n, ticket=ticket, title=title, lines=lines, keys=keys)
            self.p["tickets"].setdefault(
                ticket, {"issue": n, "keys": keys, "block": block, "unknown": r["status"] != "scored"}
            )
            self.notice(f"ask-{ticket}", n, title, [*lines, "", f"選項與回覆格式：{url}"], legacy=True)
            held = "，扣住 " + "、".join(keys) if keys else ""
            done = f"等 Ifan 決定（ticket `{ticket}`）{held}"
        elif answer:
            comment = await self.fx(
                "answer", n=n, ticket=ticket, path=answer["path"], quote=answer["quote"]
            )
            done = f"依 `{answer['path']}` 作答"
        await self.fx("record", batch=item["batch"], n=n, key=ev["key"], text=impact.entry(ev, r, done))
        if ev.get("report"):
            await self.fx("ack", id=ev["report"])
        item.update(result=None, quota_since=None)
        self.count(r, ev, answer)
        if ev["type"] != "ask" and not notify and r["total"]:
            others = "、".join(f"#{a['issue']}" for a in r["affected"]) or "沒有其他單"
            self.p["weekly"].append({"n": n, "text": f"{summary}（{r['total']} 分，影響 {others}）"})
        if ev["type"] in ("pr", "described", "late"):
            item["analysed"] = {"head": ev["head"], "body": ev["body"]}
        if answer:
            self.queue(item, "decision", comment=comment)
        elif block:
            why = "ask" if ev["type"] == "ask" else "impact"
            item.update(phase="owner", why=why, ticket=ticket, reason=title)
        else:
            await self.settle(item, ev)

    def count(self, r, ev, answer):
        """Counted only after every effect succeeded, so a repeated conclusion counts once."""
        ticket = self.p["tickets"].get(ev["key"][:10]) or {}
        rules = {
            "impact-missing": r["missing"],
            "impact-unclear": r["status"] == "unclear",
            "impact-hard": r["hard"],
            "impact-score": r["total"] is not None and (r["total"] >= r["threshold"] or 3 in r["axes"]),
            "impact-zero": not r["notify"] and r["total"] == 0,
            "impact-low": not r["notify"] and r["total"],
            "ask-ask": ev["type"] == "ask" and not answer,
            "answer": answer,
            "described": ev["type"] == "described",
        }
        for name in [k for k, v in rules.items() if v] + ["hold"] * len(ticket.get("keys", [])):
            self.hit(name)

    async def restrain(self, source, ticket, affected):
        """Hold what has not started on GitHub. Stop started work here, without touching its text."""
        keys = []
        for a in affected:
            n = a["issue"]
            row, item = self.row(n), self.items.get(n)
            if (row and row["state"] != "open") or (item and item["phase"] in TERMINAL):
                continue
            key = f"H{source}-{ticket[:6]}-{n}"
            if item and started(item):
                item["stops"][key] = ticket
            elif await self.fx("hold", n=n, key=key, source=source, ticket=ticket):
                if row and key not in [h["key"] for h in row["holds"]]:
                    row["holds"].append({"key": key, "source": source, "ticket": ticket})
            else:
                continue
            keys.append(key)
        return keys

    async def settle(self, item, ev):
        """The analysis allows this event to take effect."""
        kind = ev["type"]
        if kind in ("pr", "late"):
            item.update(phase="ci", delivered=True, since=item["event_at"], missing_since=None)
        elif kind == "checkpoint":
            item.update(phase="gate", gate=ev["gate"], since=item["event_at"])
        elif kind == "gate-ok":
            item["passed"] = item["gate"]
            self.hit("gate-" + item["gate"])
            self.queue(item, "approved", gate=item["gate"], pr=item["pr"], review=ev["review"])
        elif kind == "described":
            item["phase"] = "ci"
        elif kind == "closed":
            await self.redo(item)
            self.hit("closed")
        elif kind == "cancel":
            item["phase"] = "cancelled"
            self.hit("cancel")
            if self.p["owner"] == item["n"]:
                self.p["owner"] = None
        elif kind == "fail":
            await self.ask(
                item, "rescue", f"#{item['n']} 的實作端回報無法完成",
                ["原因在信件中。`continue` 會請原 session 依你的留言繼續，`redo` 用新的分支重做。"],
                private=["原因：" + (ev.get("reason") or "未提供")], rule="fail",
            )  # fmt: skip

    # What GitHub shows for each issue

    def pr(self, item):
        return self.f["prs"].get(str(item["n"])) if item["pr"] or item["phase"] == "running" else None

    def verdict(self, item, p):
        """The owner's newest unused review of this exact commit."""
        for r in reversed(p["reviews"]):
            if r["sha"] != p["sha"] or r["submitted"] < item["since"] or r["id"] in item["used"]:
                continue
            if r["state"] == "CHANGES_REQUESTED":
                return "changes", r["id"]
            text = r["body"].strip()
            if item["gate"] and not item["delivered"] and r["state"] == "COMMENTED" and text:
                if text == f"/{item['gate']}-ok" and not r["edited"]:
                    return "approved", r["id"]
                if not text.startswith("/"):
                    return "changes", r["id"]
        return None, None

    async def watch(self, item):
        n, row, phase = item["n"], self.row(item["n"]), item["phase"]
        if phase in TERMINAL or not row or row.get("error"):
            return
        if phase == "analysing":
            if item["result"]:
                await self.conclude(item)
            elif self.now - item["event_at"] > STUCK and not item["quota_since"]:
                self.notice(
                    f"stuck-{item['event']['key']}",
                    n,
                    f"#{n} 的影響分析沒有結果",
                    ["請查看 Restate 的 Impact 流程。"],
                )
            return
        if row["digest"] != item["spec"]:
            if row["trusted"]:
                item.update(spec=row["digest"], respec=bool(item["run"]))
            elif phase not in ("running", "owner"):
                await self.ask(
                    item, "untrusted", f"#{n} 的內容被其他人修改",
                    ["只接受 Ifan 或控制用 App 的修改。", "`continue` 表示採用現在的內容。"],
                )  # fmt: skip
                return
        if phase == "queued" and row["invalid"]:
            self.notice(
                f"invalid-{n}-{spec.sha(row['invalid'])[:8]}", n, f"#{n} 的相依無法判讀", [row["invalid"]]
            )
        p = self.pr(item)
        if p:
            if p.get("error"):
                raise StepFailed(p["error"])
            await self.watch_pr(item, row, p)
        elif row["state"] == "closed" and phase in ("queued", "gate", "ci", "review"):
            if row["merged"]:
                item["phase"] = "done"
            else:
                await self.begin(item, "cancel")

    async def watch_pr(self, item, row, p):
        n, phase = item["n"], item["phase"]
        if p["state"] == "merged":
            return await self.merged(item, p)
        if phase in ("running", "owner"):
            return
        if p["state"] == "closed":
            return await self.begin(
                item, "cancel" if row["state"] == "closed" else "closed", pr=p["number"]
            )
        if row["state"] == "closed":
            await self.ask(
                item, "closed-issue", f"#{n} 已關閉但 PR #{p['number']} 還開著",
                ["請重開工作單，或一併關閉 PR。處理後以 `continue` 繼續。"],
            )  # fmt: skip
            return
        action, review = self.verdict(item, p)
        if action == "changes":
            if phase == "queued" and (item["resume"] or {}).get("kind") == "changes":
                return
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
            item["used"].append(review)
            if item["gate"] and not item["delivered"]:
                item["passed"] = None
            self.queue(item, "changes", pr=p["number"], review=review)
        elif phase == "gate":
            if p["draft"] and action == "approved":
                item["approval"] = review
                await self.begin(
                    item, "gate-ok", head=p["sha"], pr=p["number"], review=review, gate=item["gate"]
                )
        elif phase == "queued" and (item["resume"] or {}).get("kind") == "approved":
            if action != "approved":
                # New commits or a dismissed review: the approval no longer covers this draft.
                item.update(phase="gate", passed=None, resume=None)
            elif item["gate"] == "prototype" and not row["resume_after"]:
                self.notice(
                    f"backend-{n}-{item['approval']}", n, f"#{n} 原型已通過，但沒有後端單",
                    ["請在相依段補上 `Resume-after: #<後端單> merged`。補好前不會續做。"],
                )  # fmt: skip
        elif phase in ("ci", "review"):
            await self.delivery(item, p)

    async def delivery(self, item, p):
        """A delivered PR stays valid only for the head and description that were analysed."""
        seen = item["analysed"] or {}
        if p["sha"] != seen.get("head") or item["respec"] or not p["valid"]:
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
            self.queue(item, "respec" if item["respec"] else "moved")
            return
        if p["body"] != seen.get("body"):
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
            await self.begin(
                item,
                "described",
                head=p["sha"],
                pr=p["number"],
                trigger=item["event_at"],
                findings=item["event"].get("findings", []),
            )
            return
        check = p["checks"]
        if item["stops"]:
            item["reason"] = "扣住 " + "、".join(item["stops"])
            return
        item["reason"] = None
        if check["status"] == "green":
            item["missing_since"] = None
            if p["draft"]:
                await self.fx("ready", pr=p["number"], sha=p["sha"])
            item["phase"] = "review"
            return
        item["phase"] = "ci"
        if check["status"] == "failed":
            same = check["key"] == item["last_repair"]
            if same or any(item["repairs"].get(j, 0) >= MAX_REPAIRS for j in check["failed"]):
                await self.ask(
                    item, "ci", f"#{item['n']} 的 CI 修不好",
                    ["失敗的檢查：" + "、".join(check["failed"]), "`continue` 會重新給三次修復機會。"],
                )  # fmt: skip
                return
            for job in check["failed"]:
                item["repairs"][job] = item["repairs"].get(job, 0) + 1
            item["last_repair"] = check["key"]
            self.queue(item, "ci", pr=p["number"], jobs=", ".join(check["failed"]))
        elif check["status"] in ("missing", "skipped"):
            item["missing_since"] = item["missing_since"] or self.now
            if self.now - item["missing_since"] >= CI_TIMEOUT:
                await self.ask(
                    item, "ci", f"#{item['n']} 缺少必要的 CI", ["三項檢查有缺少或被跳過，已等 30 分鐘。"]
                )
        else:
            item["missing_since"] = None

    async def merged(self, item, p):
        n, phase = item["n"], item["phase"]
        if phase == "owner":
            return
        if phase == "running":
            self.notice(
                f"late-{item['run']}", n, f"#{n} 已合併，但還沒有完成回報",
                ["補報並分析完成前，不會開始任何其他工作。"],
            )  # fmt: skip
            return
        if not item["delivered"] or (item["analysed"] or {}).get("head") != p["sha"]:
            await self.ask(
                item, "unreported", f"#{n} 已合併，但缺少對應版本的回報",
                ["分析完成前不會開始任何其他工作。`continue` 會直接以合併內容做影響分析。"], unknown=True,
            )  # fmt: skip
            return
        verdicts = [
            r["state"]
            for r in p["reviews"]
            if r["sha"] == p["sha"] and r["state"] in ("APPROVED", "CHANGES_REQUESTED")
        ]
        good = (
            p["valid"]
            and p["by_owner"]
            and verdicts[-1:] == ["APPROVED"]
            and p["checks"]["status"] == "green"
        )
        if good and p["proof"]:
            item.update(phase="done", merged_since=None, reason=None)
            self.hit("done")
            return
        if good:
            item["merged_since"] = item["merged_since"] or self.now
            item["reason"] = "等 GitHub 關閉工作單"
            if self.now - item["merged_since"] < MERGE_GRACE:
                return
        await self.ask(
            item, "proof", f"#{n} 已合併，但證據不完整",
            ["需要：你的 Approve、你本人合併、三項 CI 全綠、由該 PR 關閉工作單。", "`continue` 表示確認視為完成。"],
        )  # fmt: skip

    # The one checkout

    async def checkout(self):
        n = self.p["owner"]
        agent = self.f["agent"]
        if n is None or not agent:
            return
        item = self.items[n]
        if item["call"]:
            return await self.send(item)
        run = agent["runs"].get(item["run"])
        if not run:
            if item["phase"] != "owner":
                await self.ask(
                    item,
                    "rescue",
                    f"#{n} 的執行紀錄不見了",
                    ["請在實作機確認現場。`redo` 用新的分支重做。"],
                    rule="lost",
                )
            return
        if run.get("lost") and item["phase"] == "running":
            await self.ask(
                item,
                "rescue",
                f"#{n} 的 coordinator session 不見了",
                ["請在實作機確認現場。"],
                rule="lost",
            )
            return
        if not agent["quiet"]:
            return
        if item["phase"] == "queued" and item["resume"]:
            # The answer arrived while this issue still keeps the checkout. Only it may continue there.
            row = self.row(n)
            if row and not row.get("error") and not blocked(item, row) and not self.free(but=n):
                await self.launch(item)
                return
        if run["phase"] in ("reported", "idle") and item["phase"] != "running":
            place = agent["checkout"]
            if (
                not place.get("error")
                and place["branch"] == item["branch"]
                and place["clean"]
                and place["pushed"]
                and not place["operation"]
            ):
                self.p["owner"] = None
            elif item["phase"] != "owner" and item["event"]["type"] not in ("ask", "fail"):
                self.notice(
                    f"unsafe-{item['run']}-{item['turn']}", n, f"#{n} 的工作目錄無法交還",
                    ["有未提交或未推送的內容。系統保留現場，清理後會自動繼續。"],
                )  # fmt: skip
        elif (
            run["phase"] == "running"
            and item["phase"] == "running"
            and agent["now"] - run["sent"] >= IDLE_GRACE
        ):
            p = self.pr(item)
            if p and p.get("state") == "closed":
                closed = self.row(n)["state"] == "closed"
                await self.begin(item, "cancel" if closed else "closed", pr=p["number"])
            elif item["reminded"]:
                await self.ask(
                    item,
                    "rescue",
                    f"#{n} 提醒後仍沒有回報",
                    ["`continue` 會請原 session 再試一次。"],
                    rule="silent",
                )
            elif not self.p["paused"]:
                item["reminded"] = True
                self.queue(item, "errored" if run.get("errored") else "missing")
                await self.launch(item)

    def free(self, but=None):
        agent = self.f["agent"]
        if self.p["paused"]:
            return "已暫停派工"
        if self.p["owner"] not in (None, but):
            return f"#{self.p['owner']} 占用工作目錄"
        if self.p["preview"]:
            return "原型預覽中"
        busy = [i["n"] for i in self.items.values() if i["phase"] == "analysing"]
        if busy:
            return "等待分析：" + "、".join(f"#{n}" for n in sorted(busy))
        unknown = [t["issue"] for t in self.p["tickets"].values() if t["unknown"]]
        if unknown:
            return "影響範圍未確認：" + "、".join(f"#{n}" for n in sorted(unknown))
        if not agent:
            return "連不到實作機"
        if not agent["quiet"]:
            return "實作機仍有 agent 在寫入"
        return None

    async def dispatch(self):
        if self.free() or self.p["preview_request"]:
            return
        waiting = []
        for n, item in self.items.items():
            row = self.row(n)
            if item["phase"] != "queued" or not row or row.get("error") or blocked(item, row):
                continue
            if item["resume"]:
                rank = PRIORITY[item["resume"]["kind"]] + (
                    item["gate"] == "prototype" and item["resume"]["kind"] == "approved"
                )
            else:
                busy = sum(i["phase"] in ("ci", "review") for i in self.items.values())
                if (
                    n not in self.members
                    or row["state"] != "open"
                    or item["spec"] != row["digest"]
                    or busy >= 2
                ):
                    continue
                rank = 5
            waiting.append((rank, item["batch"], item["order"], n))
        if waiting:
            await self.launch(self.items[min(waiting)[3]])

    async def launch(self, item):
        """Reserve the checkout, then call. The same call is repeated until its result is known."""
        n = item["n"]
        self.p["owner"] = n
        if item["resume"]:
            item["turn"] += 1
            values = {k: v for k, v in item["resume"].items() if k != "kind"}
            item["call"] = {
                "op": "resume",
                "kind": item["resume"]["kind"],
                "values": values,
                "was": item["resume"],
            }
        else:
            run = spec.sha([n, item["batch"], item["attempt"], self.now])[:16]
            item.update(run=run, turn=1, reminded=False)
            item["call"] = {"op": "start", "required": self.row(n)["stage"]}
        item.update(phase="running", resume=None, reason=None)
        await self.send(item)

    async def send(self, item):
        call = item["call"]
        if call["op"] == "start":
            got = await self.fx("start", issue=item["n"], run=item["run"], required=call["required"])
        else:
            pr = self.pr(item)
            values = {
                k: v
                for k, v in call["values"].items()
                if k in ("pr", "review", "comment", "gate", "jobs")
            }
            if call["kind"] not in ("changes", "ci", "approved"):
                values.pop("pr", None)
            got = await self.fx(
                "resume",
                run=item["run"],
                turn=item["turn"],
                kind=call["kind"],
                head=(pr or {}).get("sha"),
                **values,
            )
        if got.get("refused"):
            # Certain that nothing happened. Give the checkout back and wait for the next turn.
            if call["op"] == "resume":
                item.update(turn=item["turn"] - 1, resume=call["was"])
            else:
                item.update(run=None, turn=0)
            item.update(phase="queued", call=None, reason="實作機尚未就緒：" + got["refused"])
            self.p["owner"] = None
            row = self.p["faults"].setdefault(f"launch #{item['n']}", {"since": self.now, "count": 0})
            row.update(count=row["count"] + 1, error=got["refused"][:300])
            if row["count"] == FAULTS:
                self.notice(
                    f"refused-{item['n']}-{row['since']}",
                    item["n"],
                    f"#{item['n']} 無法開始",
                    [item["reason"]],
                )
            return
        self.p["faults"].pop(f"launch #{item['n']}", None)
        if got.get("unsure"):
            item["call"] = None
            await self.ask(
                item, "rescue", f"#{item['n']} 是否已送達實作端無法確定",
                ["系統保留工作目錄，沒有重送。請在實作機確認後再決定。"], private=["狀況：" + got["unsure"]], rule="unsure",
            )  # fmt: skip
            return
        item["call"] = None
        item["turn"] = got["turn"]
        if call["op"] == "start":
            self.hit("start")
        elif call["kind"] != "approved":
            self.hit("resume-" + call["kind"])
        if call["op"] == "start":
            item.update(branch=got["branch"], agent=got["agent"])
        else:
            item["respec"] = False
            if call["kind"] not in ("missing", "errored"):
                item["reminded"] = False

    async def previews(self):
        request, pv = self.p["preview_request"], self.p["preview"]
        if pv:
            item = self.items.get(pv["n"])
            seen = (self.f["agent"] or {}).get("preview") or {}
            over = (
                request == "stop"
                or not item
                or item["phase"] != "gate"
                or self.now - pv["since"] >= PREVIEW_LIMIT
                or seen.get("status") in ("failed", "stopped")
            )
            if over:
                await self.fx("preview_stop")
                self.p["preview"] = None
                self.p["preview_request"] = None if request in ("stop", pv["n"]) else request
        elif request == "stop":
            self.p["preview_request"] = None
        elif request:
            item = self.items.get(request)
            if not item or item["phase"] != "gate" or item["gate"] != "prototype":
                self.p["preview_request"] = None
            elif not self.free():
                got = await self.fx("preview_start", run=item["run"])
                if not got.get("refused"):
                    self.p.update(preview={"n": request, "since": self.now}, preview_request=None)
                    self.hit("preview")

    # The owner's inbox

    async def assignment(self, item):
        phase = item["phase"]
        want = phase if phase in ("gate", "review", "owner") else None
        if not want and any(t["issue"] == item["n"] for t in self.p["tickets"].values()):
            want = "ticket"
        if want == "owner":
            want = "owner-" + str(item["ticket"])
        if want == item["assigned"]:
            return
        # GitHub only notifies on a new assignment, so a change of reason assigns again.
        if item["assigned"]:
            await self.fx("assign", n=item["n"], on=False)
            item["assigned"] = None
        if want:
            await self.fx("assign", n=item["n"], on=True)
        item["assigned"] = want

    def weekly(self):
        local = datetime.fromtimestamp(self.now, TAIPEI)
        week = "{}-{:02}".format(*(local - timedelta(hours=9)).isocalendar()[:2])
        if self.p["week"] is None:
            self.p["week"] = week
        if week != self.p["week"]:
            rows, self.p["weekly"], self.p["week"] = self.p["weekly"], [], week
            if rows:
                self.notice(
                    f"weekly-{week}", None, f"上週直接放行的 {len(rows)} 項低分影響",
                    [f"#{r['n']}：{r['text']}" for r in rows],
                )  # fmt: skip


def snapshot(p, items):
    """Compare two states without the fields that change on every wake-up."""
    return json.dumps(
        [{k: v for k, v in p.items() if k not in ("last_tick", "faults", "use", "use_now")}, items],
        sort_keys=True,
        default=str,
    )
