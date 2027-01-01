"""The state machine. Which event may move which issue, and what may run next.

Engine works on plain dictionaries that the Restate object loads and saves. Every outside effect goes
through self.fx(name, **arguments), which is a durable, repeatable step. A failed step raises StepFailed
and leaves the issue where it was, so the next wake-up tries again.
"""

import json
from datetime import datetime, timedelta, timezone

from flow import impact, mail, spec, stats

TAIPEI = timezone(timedelta(hours=8))
TERMINAL = ("done", "cancelled")
MERGE_GRACE = 300
IDLE_GRACE = 60
CI_TIMEOUT = 1800
MAX_REPAIRS = 3
QUOTA_RETRY = 900
QUOTA_NOTICE = 3600
PREVIEW_LIMIT = 7200
PREVIEW_YIELD = 1800
STUCK = 2400
FAULTS = 5
CALL_LIMIT = 300
BUSY = 600
LONG = 7200
OFFLINE = 600
STILL = 3600
PRIORITY = {
    "missing": 1,
    "errored": 1,
    "changes": 1,
    "revise": 1,
    "ci": 1,
    "conflict": 1,
    "moved": 1,
    "respec": 1,
    "decision": 2,
    "approved": 3,  # 4 for a prototype
}
NEW = 5

REWORK = ("changes", "revise", "moved", "respec", "conflict")
# Questions about work that is already on a pull request. The answer must say whether it has to change.
DELIVERED = ("pr", "described", "checkpoint", "gate-ok")
# Mails that also start the planner's Claude: something is stuck, needs an answer that takes homework, or a
# checkpoint it can read before the owner. The final review is not one of them.
WAKES = {
    "ask": "提問", "busy": "交件後還有工作沒結束", "unsafe": "工作目錄無法交還", "refused": "無法開始",
    "offline": "連不到實作機", "fault": "步驟連續失敗", "tests": "測試先審", "prototype": "原型走查",
}  # fmt: skip
# Names of the steps of one round, for people.
STEPS = {
    "batches": "讀取批次單", "versions": "檢查工作單版本", "decisions": "套用決議", "reports": "讀取回報",
    "holds": "補回扣住", "checkout": "交還工作目錄",
    "preview": "原型預覽", "dispatch": "派下一張單", "view": "更新目前狀態", "close": "關閉批次單",
}  # fmt: skip


def clock(at):
    return datetime.fromtimestamp(at, TAIPEI).strftime("%m/%d %H:%M")


class StepFailed(Exception):
    """An outside step gave up for now. State is unchanged, the next tick retries."""


def project():
    return {
        "version": 2,
        "paused": True,
        "owner": None,
        "preview": None,
        "preview_request": None,
        "yielded": False,  # an unanswered preview gave way, so a new issue goes first
        "batches": {},
        "tickets": {},
        "notices": {},
        "weekly": [],
        "week": None,
        "faults": {},
        "unroused": {},  # Claude was not started for these, so the owner has to tell it
        "stats": {},
        "use": {},
        "use_now": None,
        "last_tick": 0,
        "last_ok": 0,
        "offline": None,
        "still": None,  # since when an open batch has neither work nor a question for the owner
        "recovering": None,
        "tick_error": None,
        "views": {},
        "posts": {},  # the Discord post of each issue. Without it the next message opens a new one
    }


def new_item(n, batch, order, digest):
    return {
        "n": n, "batch": batch, "order": order, "spec": digest, "phase": "queued", "back": None,
        "why": None, "ticket": None, "asks": 0, "attempt": 0, "reason": None,
        "run": None, "turn": 0, "branch": None, "agent": None, "call": None, "reminded": False,
        "pr": None, "gate": None, "passed": None, "approval": None, "delivered": False, "analysed": None,
        "event": None, "event_at": 0, "result": None, "tries": 0, "quota_since": None, "serial": 0,
        "resume": None, "used": [], "repairs": {}, "last_repair": None,
        "since": 0, "missing_since": None, "merged_since": None, "respec": False, "assigned": None,
        "trusted_at": 0, "settle": None, "redo": False, "need": None, "handled": [], "carry": [], "sheets": None,
        "shown": False, "no_preview": None, "balked": 0, "busy_since": None, "revised": None,
    }  # fmt: skip


def started(item):
    return bool(item["run"]) or item["phase"] in ("running", "analysing", "gate", "ci", "review")


def kept(facts):
    """What an agent still keeps, in words. An implementation host of an older version sends nothing."""
    if not facts:
        return ""
    rows = [
        f"PID {pid} {name}" + ("" if used else "（空的，沒有程式在跑）")
        for pid, name, used in facts["terminals"]
    ]
    if facts["questions"]:
        rows.insert(0, f"{facts['questions']} 個提問在等回答")
    if facts["background"]:
        rows.append(f"{facts['background']} 個背景程序")
    elif facts["waiting"]:
        rows.append(f"在等 {facts['waiting']} 個 agent")
    if facts["status"]:
        rows.append(f"狀態 {facts['status']}")
    return "，還留著：" + "、".join(rows)


def unsafe(place):
    """Why the checkout cannot change hands."""
    if place.get("error"):
        return "讀不到工作目錄"
    rows = [
        *(["git 操作做到一半"] if place["operation"] else []),
        *(["有未提交的修改"] if not place["clean"] else []),
        *(["有未推送的 commit"] if not place["pushed"] else []),
    ]
    return "、".join(rows) or "工作目錄不在這張單的分支"


def display(item, waits):
    """One of eight states, with the current reason."""
    phase = item["phase"]
    if phase == "analysing":
        return "分析中", "額度用盡，稍後重評" if item["quota_since"] else "影響分析"
    if phase == "running":
        return "實作中", "等回報"
    if phase == "review":
        return "等 Ifan", item["reason"] or "PR 審查與合併"
    if phase == "owner":
        return "等 Ifan", item["reason"] or "需要決定"
    if phase in ("gate", "ci") and item["reason"] == stats.ANSWER:
        return "等 Ifan", stats.ANSWER
    if phase == "gate":
        if item["gate"] == "prototype" and not item["shown"]:
            return "等先審", "原型走查，空出來就開預覽"
        return "等先審", {"tests": "測試", "prototype": "原型走查"}[item["gate"]]
    if phase == "ci":
        return "等 CI", item["reason"] or ""
    if phase in TERMINAL:
        return "已結案", "已合併" if phase == "done" else "已取消"
    return ("等相依", "、".join(waits)) if waits else ("排隊中", item["reason"] or "")


def unheard(unroused):
    """What the owner has to tell Claude, because starting it failed."""
    return [
        (f"#{v['n']} " if v["n"] else "") + WAKES[k.partition("-")[0]]
        for k, v in sorted(unroused.items())
    ]


def target(key):
    """The issue a hold key restrains. Keys are H<source>-<ticket>-<target>."""
    return int(key.rsplit("-", 1)[1])


def evidence(p):
    """Everything about a merged PR except GitHub's closing event."""
    verdicts = [
        r["state"]
        for r in p["reviews"]
        if r["sha"] == p["sha"] and r["state"] in ("APPROVED", "CHANGES_REQUESTED")
    ]
    return bool(
        p["valid"]
        and p["by_owner"]
        and verdicts[-1:] == ["APPROVED"]
        and p["checks"]["status"] == "green"
    )


class Engine:
    def __init__(self, p, items, facts, fx):
        self.p, self.items, self.f, self.fx = p, items, facts, fx
        self.now = facts["now"]
        self.mail = []
        self.members = {}

    def positions(self):
        return {
            n: (i["phase"], i["run"], i["turn"], i["passed"], i["attempt"]) for n, i in self.items.items()
        }

    async def tick(self):
        if self.p["recovering"]:
            return
        await self.guard("batches", self.batches)
        before = self.positions()
        await self.guard("versions", self.versions)
        await self.guard("decisions", self.decisions)
        await self.guard("reports", self.reports)
        for n in sorted(self.items):
            await self.guard(f"#{n}", self.watch, self.items[n])
        # These facts are older than a move made just now. Choose the next work from fresh ones.
        still = self.positions() == before
        await self.guard("checkout", self.checkout, still)
        await self.guard("preview", self.previews)
        if still and self.positions() == before:
            await self.guard("dispatch", self.dispatch)
        self.p["unroused"] = {k: v for k, v in self.p["unroused"].items() if self.unsettled(k, v["n"])}
        await self.guard("view", self.view)
        await self.guard("close", self.close_batches)
        self.weekly()
        self.reachable()
        for n in sorted(self.items):
            await self.guard(f"assign #{n}", self.assignment, self.items[n])
        self.standstill()
        for m in self.mail:
            event = m.pop("event")
            await self.fx("mail", **m)
            if self.wakes(event):
                item = self.items.get(m["n"]) or {}
                text = mail.wake(event, m["n"], m["subject"], item.get("batch"), item.get("pr"))
                await self.fx("rouse", key=event, n=m["n"], text=text)
        stats.use(self.p, self.items, self.f["agent"], self.now)
        self.p["last_tick"] = self.p["last_ok"] = self.now
        old = self.now - 60 * 86400
        self.p["notices"] = {k: at for k, at in self.p["notices"].items() if at > old}

    def reachable(self):
        if self.f["agent"]:
            if self.p["offline"]:
                self.recovered(f"offline-{self.p['offline']}", "連得到實作機", self.p["offline"])
            self.p["offline"] = None
            return
        self.p["offline"] = self.p["offline"] or self.now
        if self.now - self.p["offline"] >= OFFLINE:
            self.notice(
                f"offline-{self.p['offline']}", None, "連不到實作機",
                ["已超過 10 分鐘。實作中的工作不受影響，但不會派新工作。",
                 f"從什麼時候：{clock(self.p['offline'])}", f"原因：{self.f.get('agent_error') or '不明'}"],
            )  # fmt: skip

    def standstill(self):
        """Every look succeeds, yet nobody works and nobody was asked. The reason does not matter here: a
        forgotten pause, a dependency outside the batch or checks that never end all look like this."""
        items = [i for i in self.items.values() if i["phase"] not in TERMINAL]
        busy = any(i["phase"] in ("running", "analysing") or i["assigned"] for i in items)
        if not self.f["batches"] or busy or self.p["offline"] or self.p["preview"]:
            self.p["still"] = None
            return
        self.p["still"] = self.p["still"] or self.now
        if self.now - self.p["still"] < STILL:
            return
        rows = [r for r in self.board()["issues"] if r["issue"] in {i["n"] for i in items}]
        self.notice(
            f"still-{self.p['still']}", None, "派工停住超過 1 小時",
            ["沒有單在做，也沒有在等你回覆。", f"從什麼時候：{clock(self.p['still'])}",
             f"停派原因：{self.free() or '沒有可派的單'}",
             *[f"單 {r['issue']}：{r['state']}" + (f"，{r['reason']}" if r["reason"] else "") for r in rows]],
        )  # fmt: skip

    def board(self):
        """What a status query shows. GitHub titles and links are looked up by number, not copied."""
        rows, live = [], {b["number"] for b in self.f["batches"]}
        live |= {b["number"] for b in self.f["batch_errors"]}
        # A question can outlive its issue: it keeps its holds and the batch open after the merge.
        asked = {t["issue"]: key for key, t in self.p["tickets"].items()}
        for n, item in sorted(self.items.items(), key=lambda x: (x[1]["batch"], x[1]["order"])):
            state, reason = display(item, self.waits(item) if item["phase"] == "queued" else [])
            if item["phase"] not in TERMINAL and self.version_ticket(n):
                state, reason = "等 Ifan", "內容被其他人修改，等你確認"
            elif item["phase"] in TERMINAL and n in asked:
                reason += "，提問或扣住還沒處理"
            rows.append(
                {"issue": n, "state": state, "reason": reason, "pr": item["pr"], "ticket": item["ticket"] or asked.get(n),
                 "batch": item["batch"], "open": item["batch"] in live or item["phase"] not in TERMINAL}
            )  # fmt: skip
        return {"waiting": self.free(), "issues": rows}

    async def view(self):
        """The same board as one comment on each open batch, for whoever can only see GitHub."""
        board = self.board()
        for b in self.f["batches"]:
            no = str(b["number"])
            rows = [i for i in board["issues"] if i["batch"] == b["number"]]
            text = spec.status(board["waiting"], rows, len(self.p["faults"]), unheard(self.p["unroused"]))
            if self.p["views"].get(no) != spec.sha(text):
                await self.fx("status", batch=b["number"], text=text)
                self.p["views"][no] = spec.sha(text)

    async def guard(self, name, step, *args):
        """One failing issue or service must not stop the others."""
        try:
            await step(*args)
            row = self.p["faults"].pop(name, None)
            if row:
                self.recovered(
                    f"fault-{name}-{row['since']}", STEPS.get(name, name) + "正常了", row["since"]
                )
        except StepFailed as exc:
            row = self.p["faults"].setdefault(name, {"since": self.now, "count": 0})
            row.update(count=row["count"] + 1, error=str(exc)[:300])
            if row["count"] == FAULTS:
                self.notice(
                    f"fault-{name}-{row['since']}", None, f"{STEPS.get(name, name)}連續失敗",
                    ["系統會繼續重試，沒有放行任何工作。", f"從什麼時候：{clock(row['since'])}",
                     f"步驟：{name}", "原因：" + row["error"]],
                )  # fmt: skip

    def notice(self, key, n, subject, lines, legacy=False, steps=(), event=None):
        """Queue one mail per key. Assignment follows from the issue state. steps say what to do.
        event is what Claude hears when that is not the key.

        legacy asks for a look at the old system first. Its findings appear in this mail only.
        """
        if key not in self.p["notices"]:
            self.p["notices"][key] = self.now
            kind = key.partition("-")[0]
            if kind not in ("ask", "turn"):
                self.hit(kind)
            if event and self.wakes(event):
                lines = [*lines, "Claude 會先初步看過再回報，僅供參考。你不用等，可以直接審。"]
            elif self.wakes(key) and kind != "ask":
                lines = [*lines, "Claude 會收到通知並追查，不用貼這則通知。"]
            self.mail.append(
                {"key": key, "n": n, "title": (self.row(n) or {}).get("title"), "subject": subject, "lines": lines, "legacy": legacy,
                 "event": event or key, "steps": list(steps or mail.HELP.get(kind, ()))}
            )  # fmt: skip

    def recovered(self, key, what, since):
        """Only for a fault that was reported. Nobody needs to hear the end of something they never saw."""
        if key in self.p["notices"]:
            minutes = max(1, (self.now - since) // 60)
            self.notice(
                f"back-{key}",
                None,
                mail.OVER + what,
                ["不用處理，流程會自己繼續。", f"停了多久：{minutes} 分鐘"],
            )

    def wakes(self, key):
        return bool(self.f.get("wakes")) and key.partition("-")[0] in WAKES

    def unsettled(self, key, n):
        """Whether the condition behind a mail is still there."""
        kind, _, rest = key.partition("-")
        if kind == "ask":
            return rest in self.p["tickets"]
        if kind == "offline":
            return bool(self.p["offline"])
        if kind in ("fault", "refused"):
            return (f"launch #{n}" if kind == "refused" else rest.rpartition("-")[0]) in self.p["faults"]
        item = self.items.get(n) or {}
        if kind in ("tests", "prototype"):
            return item.get("phase") == "gate" and rest == item["event"]["key"]
        return item.get("need") == kind

    def decision(self, ticket, n, brief, title, lines, url, legacy=False, choice=False):
        subject = f"#{n} 需要你決定：" + brief.removeprefix(f"#{n} ")
        self.notice(
            f"ask-{ticket}", n, subject, [title, *lines], legacy, mail.ask(url, choice, self.wakes("ask"))
        )

    def turn(self, item, kind, key, preview=None):
        """The owner's turn at a review. One mail per version, with the exact clicks."""
        n, title = item["n"], (self.row(item["n"]) or {}).get("title") or ""
        self.notice(
            f"turn-{n}-{key}", n, f"#{n} {mail.TURNS[kind]}：{title}",
            [f"PR：{mail.LINK}/pull/{item['pr']}"], steps=mail.turn(kind, item["pr"], preview),
            event=None if kind == "review" else f"{kind}-{key}",
        )  # fmt: skip

    def asked(self, item):
        """Whether a question of this issue still waits for its answer. One issue asks for one thing at a
        time, and the answer may change the pull request, so its review comes afterwards."""
        return any(t["issue"] == item["n"] and not t.get("noted") for t in self.p["tickets"].values())

    def invite(self, item, p):
        """Tell the owner about a waiting checkpoint. A prototype is announced with its preview, if it has one."""
        waits = self.asked(item)
        item["reason"] = stats.ANSWER if waits and not item["shown"] else None
        if waits or item["shown"] or item["gate"] == "prototype" and item["no_preview"] != p["sha"]:
            return
        item["shown"] = True
        self.turn(item, item["gate"], item["event"]["key"])

    def need(self, item, key):
        """Assign the issue for as long as this condition is seen, whatever happens to the mail."""
        item["need"] = key

    def hit(self, name):
        stats.hit(self.p, name, self.now)

    def row(self, n):
        return self.f["issues"].get(str(n))

    # What may run

    def held(self, n):
        """Open hold keys on this issue: asked by this process, or written on GitHub."""
        keys = [k for t in self.p["tickets"].values() for k in t["keys"] if target(k) == n]
        row = self.row(n) or {}
        keys += [h["key"] or "（格式錯誤）" for h in row.get("holds", [])]
        return [f"扣住 {k}" for k in dict.fromkeys(keys)]

    def waits(self, item):
        """The one list of reasons that keeps any work, new or continued, off the checkout."""
        n, row = item["n"], self.row(item["n"])
        if not row or row.get("error"):
            return ["讀不到工作單"]
        waits = [row["invalid"]] if row["invalid"] else []
        resume, p = item["resume"] or {}, self.pr(item)
        # A run that was merged before it reported may still be asked for its report.
        late = resume.get("kind") in ("missing", "errored") and (p or {}).get("state") == "merged"
        if row["state"] != "open" and not late:
            waits.append("工作單未開啟")
        if n not in self.members:
            waits.append("不在有效批次")
        if item["spec"] != row["digest"]:
            waits.append("內容待確認")
        waits += self.held(n) + row["waits"]
        if not resume:
            waits += [f"已有開啟的 PR #{x}" for x in row["open_prs"]]
        if item["passed"] and resume.get("kind") != "missing":
            waits += row["resume_waits"]
            if item["gate"] == "prototype" and not row["resume_after"]:
                waits.append("缺少後端單（Resume-after）")
        if item["pr"] and not late and (not p or p.get("error") or p["state"] != "open"):
            waits.append("PR 狀態待確認")
        return waits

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
                self.items[n]["trusted_at"] = self.p["batches"][str(no)]["created"]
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
        self, item, why, title, lines, *, block=True, unknown=False, private=(), rule=None, version=None
    ):
        """Put one question on the issue and mail it. private lines go into the mail only."""
        n = item["n"]
        ticket = spec.sha([n, why, item["attempt"], item["asks"], version])[:10]
        url = await self.fx("question", n=n, ticket=ticket, title=title, lines=lines, keys=[])
        item["asks"] += 1
        self.hit("ask-" + (rule or why))
        self.p["tickets"][ticket] = {
            "issue": n, "keys": [], "placed": [], "block": block, "unknown": unknown, "version": version,
        }  # fmt: skip
        if block:
            if item["phase"] != "owner":
                item["back"] = item["phase"]
            item.update(phase="owner", why=why, ticket=ticket, reason=title)
        self.decision(ticket, n, title, title, [*lines, *private], url)

    def version_ticket(self, n):
        for ticket, t in self.p["tickets"].items():
            if t["issue"] == n and t["version"]:
                return ticket
        return None

    async def versions(self):
        """Take over trusted edits. Anything else needs the owner's word on that exact text."""
        for n, item in self.items.items():
            row = self.row(n)
            if not row or row.get("error"):
                continue
            ticket = self.version_ticket(n)
            if row["digest"] == item["spec"]:
                if ticket:
                    del self.p["tickets"][ticket]
                continue
            if ticket:
                if self.p["tickets"][ticket]["version"] == row["digest"]:
                    if self.f["decisions"].get(ticket):
                        self.accept(item, row)
                        del self.p["tickets"][ticket]
                    continue
                # Changed again after the question. An answer to the older text decides nothing.
                del self.p["tickets"][ticket]
            if row["trusted"]:
                self.accept(item, row)
                continue
            await self.ask(
                item, "untrusted", f"#{n} 的內容被其他人修改",
                [f"只接受 Ifan 或控制用 App 的修改。版本 `{row['digest'][:12]}`。",
                 "`continue` 表示採用這個版本。之後若再被修改，會重新詢問。"],
                block=False, version=row["digest"],
            )  # fmt: skip

    def accept(self, item, row):
        item.update(spec=row["digest"], trusted_at=self.now, respec=bool(item["run"]))

    async def decisions(self):
        given = self.f["decisions"]
        for ticket, ds in sorted(given.items()):
            t = self.p["tickets"].get(ticket)
            if not ds or (t and t["version"]):
                continue
            source = self.items.get(ds[0]["issue"])
            row = self.row(ds[0]["issue"])
            if source and row and source["spec"] != row["digest"]:
                continue  # answered for a text that is no longer the approved one
            if source and source["phase"] == "analysing" and source["event"]["key"][:10] == ticket:
                continue  # answered before the question was settled; the answer stays on GitHub
            left = source and (self.pr(source) or {}).get("state") in ("merged", "closed")
            if t and t["block"] and t.get("choice") and ds[-1]["result"] == "continue" and not left:
                # It does not say whether the pull request has to change, so nothing is applied or released.
                if t.get("unclear") != ds[-1]["id"]:
                    await self.fx("unclear", n=ds[0]["issue"], ticket=ticket, comment=ds[-1]["id"])
                    self.notice(
                        f"unclear-{ds[-1]['id']}", ds[0]["issue"], f"#{ds[0]['issue']} 的決議還沒採用",
                        ["沒有說 PR 要不要修改。請改用 `result=accept` 或 `result=revise` 重新回覆。"],
                    )  # fmt: skip
                    t["unclear"] = ds[-1]["id"]
                continue
            again = bool(t and source) and ds[-1]["result"] == "redo" and not t["block"]
            again = again and source["phase"] not in TERMINAL and not t.get("redone")
            if again and source["phase"] in ("running", "analysing"):
                continue  # let the current turn end first
            freed = {k for d in ds for k in d["release"]}
            note = [[d["id"] for d in ds], sorted(freed)]
            if t and source and t.get("noted") != note:
                await self.fx("resolved", batch=source["batch"], n=source["n"], ticket=ticket,
                              comments=note[0], keys=note[1])  # fmt: skip
                t["noted"] = note
            for key in sorted(freed):
                aim = self.row(target(key))
                if aim and key in [h["key"] for h in aim["holds"] if h["ticket"] == ticket]:
                    await self.fx("unhold", n=target(key), key=key)
                    aim["holds"] = [h for h in aim["holds"] if h["key"] != key]
                    if not t or key not in t["keys"]:
                        self.hit("unhold")
                if t and key in t["keys"]:
                    t["keys"].remove(key)
                    self.hit("unhold")
            if not t:
                continue
            if t["block"] and source and source["ticket"] == ticket:
                await self.decide(source, ds[-1])
            elif again:
                t["redone"] = True
                await self.decide(source, ds[-1])
            t.update(block=False, unknown=False)
            if not t["keys"]:
                del self.p["tickets"][ticket]
        await self.guard("holds", self.regrow)

    async def regrow(self):
        """A hold leaves only through a decision. Put back one that somebody deleted."""
        for ticket, t in self.p["tickets"].items():
            for key in t["keys"]:
                n = target(key)
                row = self.row(n)
                if (
                    key in t["placed"]
                    and row
                    and row["state"] == "open"
                    and key not in [h["key"] for h in row["holds"]]
                    and not (n in self.items and started(self.items[n]))
                ):
                    await self.fx("hold", n=n, key=key, source=t["issue"], ticket=ticket)
                    self.notice(
                        f"holdlost-{key}-{self.now}", n, f"#{n} 的扣住被移除，已補回",
                        [f"`{key}` 還沒有解除決議。要解除請依提問留言的格式回覆。"],
                    )  # fmt: skip

    async def decide(self, item, d):
        """Apply the owner's answer to the issue that asked. Nothing here may fail halfway."""
        why, back = item["why"], item["back"]
        if d["result"] == "redo":
            item.update(
                phase="owner", redo=True, why="redo", ticket=None, resume=None, reason="準備用新分支重做"
            )
            return
        item.update(why=None, ticket=None, reason=None, back=None)
        if why == "impact" and d["result"] == "revise":
            if item["event"]["type"] != "gate-ok":
                await self.settle(item, item["event"])
            # A report of exactly this version would mean that nothing was changed.
            item.update(revised=[item["event"]["head"], item["event"]["body"]], accepted=None)
            self.queue(item, "revise", comment=d["id"], pr=item["pr"])
        elif why == "impact":
            item.update(phase="analysing", settle=item["event"], result=None, revised=None)
            item["accepted"] = item["event"].get("head")
        elif why == "unreported":
            item["phase"] = back
            await self.begin(
                item, "late", head=(self.pr(item) or {}).get("sha"), pr=item["pr"], trigger=d["id"]
            )
        elif why in ("proof", "foreign"):
            item["phase"] = "done"
            self.hit("done")
        elif why in ("closed-issue", "reopened"):
            item["phase"] = back
        elif item["agent"]:
            if why == "ci":
                item.update(repairs={}, last_repair=None)
            self.queue(item, "decision", comment=d["id"])
        else:
            item["redo"] = True
            item.update(phase="owner", why="redo", reason="準備重新開始")

    def queue(self, item, kind, **values):
        item.update(phase="queued", resume={"kind": kind, **values}, reason=None)

    async def redo(self, item):
        """A new run on a new branch. The old branch stays on GitHub, its PR must be closed first."""
        p = self.pr(item)
        if p and p.get("error"):
            raise StepFailed(p["error"])
        if p and p["state"] == "open":
            item["reason"] = f"請先關閉 PR #{p['number']}，才會用新分支重做"
            return
        if p and p["state"] == "merged" and self.row(item["n"])["state"] == "closed":
            item.update(redo=False, phase="ci", why=None)
            return
        if item["run"]:
            await self.fx("forget", run=item["run"])
        if self.p["owner"] == item["n"]:
            self.p["owner"] = None
        fresh = new_item(item["n"], item["batch"], item["order"], item["spec"])
        keep = ("attempt", "asks", "serial", "used", "assigned", "trusted_at", "handled")
        fresh.update({k: item[k] for k in keep}, attempt=item["attempt"] + 1)
        item.clear()
        item.update(fresh)
        self.hit("redo")

    # Events and their analysis

    async def reports(self):
        """Every report of the current turn is taken once. Only a settled one is acknowledged."""
        agent = self.f["agent"] or {"runs": {}}
        for r in self.f["reports"]:
            item = self.items.get(r["issue"])
            if not item or item["run"] != r["run"] or item["phase"] in TERMINAL:
                continue
            if r["id"] in item["handled"]:
                await self.fx("ack", id=r["id"])
                continue
            pending = (item["event"] or {}).get("report") == r["id"]
            if pending or r["turn"] != item["turn"]:
                continue
            if item["phase"] == "analysing":
                continue  # another event of this issue is still open; the report waits its turn
            run = agent["runs"].get(r["run"]) or {}
            if not item["branch"] and run.get("branch"):
                # The report overtook the launch receipt. It proves the launch.
                item.update(branch=run["branch"], agent=run["agent"])
                self.hit("start")
            if item["ticket"]:
                # A late report answers what the owner was about to be asked.
                self.p["tickets"].pop(item["ticket"], None)
            item.update(call=None, resume=None, ticket=None, why=None, redo=False)
            if r.get("pr"):
                item["pr"] = r["pr"]
            if r["type"] == "checkpoint":
                item["gate"] = r["gate"]
            extra = {k: r[k] for k in ("findings", "ask", "reason", "gate", "review_session") if k in r}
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
        event = {
            "n": item["n"], "type": kind, "batch": item["batch"], "body": pr.get("body"), "spec": item["spec"], **event,
        }  # fmt: skip
        # Findings of a version that was replaced before its analysis are still findings.
        old = [f for f in item["carry"] if f not in (event.get("findings") or [])]
        if old:
            event["findings"] = [*(event.get("findings") or []), *old]
        item["serial"] += 1
        key = spec.sha([event, item["serial"]])[:16]
        if kind == "cancel":
            event["dependents"] = sorted(
                int(n)
                for n, row in self.f["issues"].items()
                if item["n"] in row["needs"] and row["state"] == "open"
            )
        event["key"] = key
        item.update(
            back=item["back"] if item["phase"] == "analysing" else item["phase"],
            phase="analysing", event=event, event_at=self.now,
            result=None, settle=None, sheets=None, tries=0, quota_since=None, reason=None,
        )  # fmt: skip
        await self.analyse(item)

    async def analyse(self, item, delay=0):
        view = {
            n: {"started": started(self.items[int(n)]) if int(n) in self.items else False}
            for n in self.f["issues"]
        }
        await self.fx(
            "analyse",
            event=item["event"],
            attempt=item["tries"],
            view=view,
            delay=delay,
            sheets=item["sheets"],
        )

    async def outdated(self, item, stale):
        """Whether the text or PR moved while the models were reading. Their answer is then void."""
        ev, row, p = item["event"], self.row(item["n"]), self.pr(item)
        if row["digest"] != item["spec"]:
            return True  # versions() is waiting for the owner; ask the models again afterwards
        if self.reverted(item, ev):
            return True
        same = {k: v for k, v in ev.items() if k not in ("key", "body", "spec", "dependents")}
        old = ev["spec"] != item["spec"] or stale
        if ev.get("pr") and ev["type"] in ("pr", "checkpoint", "gate-ok", "described", "late"):
            if not p or p.get("error"):
                raise StepFailed((p or {}).get("error") or f"讀不到 PR #{ev['pr']}")
            if p["sha"] != ev["head"]:
                item["carry"] = ev.get("findings") or []
                if ev.get("report"):
                    await self.fx("ack", id=ev["report"])
                    item["handled"] = [*item["handled"], ev["report"]][-20:]
                item.update(result=None, event_at=self.now)
                if p["state"] != "open":
                    item["phase"] = "ci"
                elif ev["type"] == "gate-ok":
                    item.update(phase="gate", passed=None)
                else:
                    self.queue(item, "moved")
                return True
            old = old or p["body"] != ev["body"]
        if old:
            await self.begin(item, ev["type"], **same)
        return old

    def reverted(self, item, ev):
        """The owner opened again what was being wound up. Go back to where the issue was."""
        p = self.pr(item)
        if p and p.get("error"):
            raise StepFailed(p["error"])
        if ev["type"] == "closed":
            back = bool(p) and p["state"] != "closed"
        else:
            back = ev["type"] == "cancel" and self.row(item["n"])["state"] == "open"
        if back:
            item.update(phase=item["back"], result=None, settle=None, quota_since=None, sheets=None)
        return back

    async def conclude(self, item):
        """Limits first, then the public result, then the next phase. Any failed step repeats all of it."""
        r, ev, n = item["result"], item["event"], item["n"]
        if r["status"] == "quota":
            item.update(result=None, tries=item["tries"] + 1, quota_since=item["quota_since"] or self.now)
            item["sheets"] = r.get("kept")
            await self.analyse(item, QUOTA_RETRY)
            self.hit("quota-wait")
            return
        if await self.outdated(item, r["status"] == "stale"):
            return
        done, notify, reasons = "照原流程", r["notify"], list(r["hard"])
        if r["status"] == "unclear":
            reasons.append("材料不足以界定影響範圍")
        if r["missing"]:
            reasons.append("缺評：" + "、".join(r["missing"]))
        if r["total"] is not None and (r["total"] >= r["threshold"] or 3 in r["axes"]):
            reasons.append(f"影響 {r['total']} 分（閾值 {r['threshold']}）")
        if ev["type"] in ("pr", "checkpoint") and item.get("revised") == [ev["head"], ev["body"]]:
            notify = True
            reasons.append("上次決議要修改 PR，但交回來的 PR 和說明都沒有變")
        if notify and self.accepted(item, ev, r):
            done, notify = "程式和上次照現況時相同，不再詢問", False
        answer = r["answer"] if ev["type"] == "ask" and not notify and r["total"] == 0 else None
        block, comment, ticket = False, None, ev["key"][:10]
        summary = next((s["summary"] for s in r["sheets"].values()), "")
        if notify or ev["type"] == "ask" and not answer:
            keys, placed, lost = await self.restrain(n, ticket, r["affected"]) if notify else ([], [], [])
            reasons += lost
            # After the merge there is nothing left to revise.
            choice = ev["type"] in DELIVERED and (self.pr(item) or {}).get("state") != "merged"
            block = bool(ev["type"] == "ask" or choice or r["status"] != "scored" or r["own"] or not keys)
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
            url = await self.fx(
                "question", n=n, ticket=ticket, title=title, lines=lines, keys=keys, choice=choice
            )
            self.p["tickets"].setdefault(
                ticket,
                {"issue": n, "keys": keys, "placed": placed, "block": block,
                 "unknown": r["status"] != "scored" or bool(lost), "version": None, "choice": choice},
            )  # fmt: skip
            brief = ev["ask"]["question"] if ev["type"] == "ask" else summary or title
            # Only in the mail: the question itself is public.
            more = [f"缺評原因（{v}）：{why}" for v, why in (r.get("why") or {}).items()]
            more += impact.because(r)
            if keys:
                more.append("已扣住：" + "、".join(f"#{target(k)}" for k in keys) + "，解除後才會繼續。")
            if not block:
                more.append(f"#{n} 本身不受影響。輪到你審查時會另外寄信，不用先看 PR。")
            short = brief if len(brief) <= 50 else brief[:50] + "…"
            self.decision(ticket, n, short, title, [*lines, *more], url, legacy=True, choice=choice)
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
            item["handled"] = [*item["handled"], ev["report"]][-20:]
        item.update(result=None, quota_since=None, carry=[], sheets=None)
        self.count(r, ev, answer)
        if ev["type"] != "ask" and not notify and r["total"]:
            others = "、".join(f"#{a['issue']}" for a in r["affected"]) or "沒有其他單"
            self.p["weekly"].append({"n": n, "text": f"{summary}（{r['total']} 分，影響 {others}）"})
        if ev["type"] in ("pr", "described", "late"):
            item["analysed"] = {k: ev[k] for k in ("head", "body", "spec")}
        if answer:
            self.queue(item, "decision", comment=comment)
        elif block:
            why = "ask" if ev["type"] == "ask" else "impact"
            item.update(phase="owner", why=why, ticket=ticket, reason=title)
        else:
            # Kept until it succeeded, so a failure here is repeated and nothing starts meanwhile.
            item["settle"] = ev
            await self.finish(item)

    def accepted(self, item, ev, r):
        """The owner already accepted exactly this commit, and nothing beyond the issue itself is at stake."""
        return (
            ev["type"] in ("pr", "checkpoint", "described")
            and ev.get("head")
            and item.get("accepted") == ev["head"]
            and item.get("revised") != [ev["head"], ev["body"]]
            and r["status"] == "scored"
            and 3 not in r["axes"]
            and not r["affected"]
            and all(h.startswith(impact.NEEDS["change-acceptance"] + "：") for h in r["hard"])
        )

    async def finish(self, item):
        if self.reverted(item, item["settle"]):
            return
        await self.settle(item, item["settle"])
        item["settle"] = None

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
        """Hold every affected issue that is ours. Started work is stopped without touching its text."""
        keys, placed, lost = [], [], []
        for a in affected:
            n = a["issue"]
            row, item = self.row(n), self.items.get(n)
            if (item and item["phase"] in TERMINAL) or (row and row["state"] == "closed"):
                if any(n in r["needs"] and r["state"] == "open" for r in self.f["issues"].values()):
                    lost.append(f"#{n} 已結束，無法扣住，但還有工作單依賴它")
                continue
            if not row or row.get("error") or not row["ours"]:
                lost.append(f"#{n} 不是可扣住的工作單，影響範圍需要你核實")
                continue
            key = f"H{source}-{ticket[:6]}-{n}"
            keys.append(key)
            if item and started(item):
                continue
            if await self.fx("hold", n=n, key=key, source=source, ticket=ticket):
                placed.append(key)
                if key not in [h["key"] for h in row["holds"]]:
                    row["holds"].append({"key": key, "source": source, "ticket": ticket})
            else:
                lost.append(f"無法在 #{n} 寫入扣住，請檢查它的相依段。流程內仍會擋住它")
        return keys, placed, lost

    async def settle(self, item, ev):
        """The analysis allows this event to take effect."""
        kind = ev["type"]
        if kind in ("pr", "late"):
            item.update(phase="ci", delivered=True, since=item["event_at"], missing_since=None)
        elif kind == "checkpoint":
            item.update(
                phase="gate",
                gate=ev["gate"],
                since=item["event_at"],
                shown=False,
                no_preview=None,
                balked=0,
            )
        elif kind == "gate-ok":
            item["passed"] = item["gate"]
            self.hit("gate-" + item["gate"])
            self.queue(
                item, "approved", gate=item["gate"], pr=item["pr"], review=ev["review"], head=ev["head"],
                body=ev["body"],
            )  # fmt: skip
        elif kind == "described":
            item["phase"] = "ci"
        elif kind == "closed":
            await self.redo(item)
            self.hit("closed")
        elif kind == "cancel":
            if item["run"]:
                # Refused while anything is unfinished there. Then the cancellation waits too.
                await self.fx("forget", run=item["run"])
            item.update(phase="cancelled", passed=None, resume=None)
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
        return self.f["prs"].get(str(item["n"])) if item["pr"] or item["run"] else None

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
        item["need"] = None
        if phase in TERMINAL:
            if row and row["state"] == "open":
                await self.ask(
                    item, "reopened", f"#{n} 已結案，但工作單被重新開啟",
                    ["依賴它的工作已停止開工。重新關閉後以 `continue` 維持結案，`redo` 用新的分支重做。"],
                )  # fmt: skip
            return
        if not row or row.get("error"):
            return
        if phase == "analysing":
            return await self.watch_analysis(item)
        if item["redo"]:
            return await self.redo(item)
        if phase == "queued" and row["invalid"]:
            self.notice(
                f"invalid-{n}-{spec.sha(row['invalid'])[:8]}", n, f"#{n} 的相依無法判讀", [row["invalid"]]
            )
            self.need(item, "invalid")
        p = self.pr(item)
        if p:
            if p.get("error"):
                raise StepFailed(p["error"])
            await self.watch_pr(item, row, p)
        elif row["state"] == "closed" and phase in ("queued", "gate", "ci", "review"):
            if row["merged"]:
                await self.ask(
                    item, "foreign", f"#{n} 被流程以外的 PR 合併關閉",
                    ["沒有回報，也沒有影響分析。`continue` 表示確認視為完成，`redo` 用新的分支重做。"], unknown=True,
                )  # fmt: skip
            else:
                await self.begin(item, "cancel")

    async def watch_analysis(self, item):
        n, key = item["n"], item["event"]["key"]
        if item["settle"]:
            return await self.finish(item)
        if item["result"]:
            await self.conclude(item)
            if item["phase"] != "analysing" or not item["quota_since"]:
                return
        # Also right after another refused attempt, or the owner would be taken off and put on again each time.
        if item["quota_since"]:
            if self.now - item["quota_since"] >= QUOTA_NOTICE:
                self.notice(
                    f"quota-{key}", n, f"#{n} 的影響分析等額度超過 1 小時",
                    ["額度恢復後會自動重評。期間不派新工作。"],
                )  # fmt: skip
                self.need(item, "quota")
        elif self.now - item["event_at"] > STUCK:
            self.notice(
                f"stuck-{key}", n, f"#{n} 的影響分析沒有結果", ["請查看 Restate 的 Impact 流程。"]
            )
            self.need(item, "stuck")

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
        if phase == "queued" and (item["resume"] or {}).get("kind") in REWORK and not p["draft"]:
            await self.fx("draft", pr=p["number"])
        action, review = self.verdict(item, p)
        if action == "changes":
            if phase == "queued" and (item["resume"] or {}).get("kind") in ("changes", "revise"):
                return
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
            item["used"].append(review)
            if item["gate"] and not item["delivered"]:
                item["passed"] = None
            self.queue(item, "changes", pr=p["number"], review=review)
            return
        if phase in ("gate", "ci", "review"):
            self.unheard(item, p, action)
        if phase == "gate" and item["respec"] and not item["shown"]:
            self.queue(item, "respec")  # edited before anybody was asked to look at it
        elif phase == "gate":
            if p["draft"] and p["valid"] and action == "approved":
                item["approval"] = review
                await self.begin(
                    item, "gate-ok", head=p["sha"], pr=p["number"], review=review, gate=item["gate"]
                )
            else:
                self.invite(item, p)
        elif phase == "queued" and (item["resume"] or {}).get("kind") == "approved":
            wanted = item["resume"]
            same = (review, p["sha"], p["body"]) == tuple(wanted[k] for k in ("review", "head", "body"))
            if action != "approved" or not (same and p["valid"] and p["draft"]):
                # New commits, a new description or a dismissed review: not the draft that was approved.
                item.update(phase="gate", passed=None, resume=None)
            elif item["gate"] == "prototype" and not row["resume_after"]:
                self.notice(
                    f"backend-{n}-{item['approval']}", n, f"#{n} 原型已通過，但沒有後端單",
                    ["請在相依段補上 `Resume-after: #<後端單> merged`。補好前不會續做。"],
                )  # fmt: skip
                self.need(item, "backend")
        elif phase in ("ci", "review"):
            await self.delivery(item, p)

    def unheard(self, item, p, action):
        """The newest review looks like an answer but has no effect. Say so instead of waiting in silence."""
        mine = [r for r in p["reviews"] if r["sha"] == p["sha"] and r["submitted"] >= item["since"]]
        if action or not mine or mine[-1]["id"] in item["used"]:
            return
        last, early = mine[-1], item["gate"] and not item["delivered"]
        if last["state"] == "APPROVED" and not early:
            return
        kind = item["gate"] if early else "review"
        if not early:
            why = "你留了 Comment，但正式審查只認 `Approve` 和 `Request changes`。"
        elif last["state"] == "APPROVED":
            why = f"先審不看 Approve，要用 Comment 貼 `/{kind}-ok`。"
        elif last["edited"]:
            why = "編輯過的核准不算，請重新送一則。"
        else:
            why = f"系統認不得這則內容。通過要剛好是 `/{kind}-ok`，修改意見開頭不要用斜線。"
        n = item["n"]
        self.notice(
            f"unheard-{last['id']}", n, f"#{n} 你的回覆還沒生效", [why], steps=mail.turn(kind, item["pr"])
        )

    async def delivery(self, item, p):
        """A delivered PR stays valid only for the head and description that were analysed."""
        seen = item["analysed"] or {}
        if self.row(item["n"])["digest"] != item["spec"]:
            item["reason"] = "內容待確認"
            return
        if p["sha"] != seen.get("head") or item["respec"] or not p["valid"]:
            # Recorded first, so a failed step cannot hide that this version was never analysed.
            self.queue(item, "respec" if item["respec"] else "moved")
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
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
        if self.held(item["n"]):
            item["reason"] = "、".join(self.held(item["n"]))
            return
        item["reason"] = None
        if p["conflict"]:
            # GitHub runs no CI on it. The same commit twice means the implementer could not solve it.
            mark = "conflict " + p["sha"]
            if item["last_repair"] == mark:
                await self.ask(
                    item, "ci", f"#{item['n']} 的合併衝突解不開",
                    [f"PR #{p['number']} 和主分支有衝突，實作端處理過仍未解決。`continue` 會再試一次。"],
                )  # fmt: skip
                return
            item["last_repair"] = mark
            self.queue(item, "conflict", pr=p["number"])
            if not p["draft"]:
                await self.fx("draft", pr=p["number"])
            return
        if check["status"] == "green":
            item["missing_since"] = None
            if item["phase"] != "review" and self.asked(item):
                item["reason"] = stats.ANSWER  # still a draft, so it cannot be merged before the answer
                return
            if p["draft"]:
                await self.fx("ready", pr=p["number"], sha=p["sha"])
            if item["phase"] != "review":
                item["phase"] = "review"
                self.turn(item, "review", f"{p['sha'][:10]}-{item['event_at']}")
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
            self.need(item, "late")
            return
        if not item["delivered"] or (item["analysed"] or {}).get("head") != p["sha"]:
            await self.ask(
                item, "unreported", f"#{n} 已合併，但缺少對應版本的回報",
                ["分析完成前不會開始任何其他工作。`continue` 會直接以合併內容做影響分析。"], unknown=True,
            )  # fmt: skip
            return
        seen, digest = item["analysed"], self.row(n)["digest"]
        if seen["body"] != p["body"] or (seen["spec"] != item["spec"] and digest == item["spec"]):
            await self.begin(
                item, "late", head=p["sha"], pr=p["number"], findings=item["event"].get("findings", []),
                trigger=item["event_at"],
            )  # fmt: skip
            return
        held = self.held(n)
        if held or digest != item["spec"]:
            # It is merged, but nothing may build on it before the open question is settled.
            item["reason"] = "已合併，" + ("、".join(held) or "內容待確認") + "，尚未提供給後續工作"
            self.need(item, "held")
            return
        good = evidence(p)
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

    async def checkout(self, still):
        n = self.p["owner"]
        agent = self.f["agent"]
        if n is None or not agent:
            return
        item = self.items[n]
        run = agent["runs"].get(item["run"])
        if item["call"]:
            return await self.reconcile(item, run, agent["now"])
        if not run:
            if item["phase"] not in ("owner", "analysing"):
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
        self.overdue(item, run, agent)
        self.lingering(item, run, agent)
        if not agent["quiet"] or not still:
            return
        place = agent["checkout"]
        safe = (
            not place.get("error")
            and place["branch"] == item["branch"]
            and place["clean"]
            and place["pushed"]
            and not place["operation"]
        )
        if item["phase"] == "queued" and item["resume"]:
            # The answer arrived while this issue still keeps the checkout. Only it may continue there.
            if not self.waits(item) and not self.free(but=n):
                await self.launch(item)
                return
        if run["phase"] in ("reported", "idle") and item["phase"] != "running":
            if safe:
                self.p["owner"] = None
            elif item["phase"] != "owner" and (
                item["event"]["type"] not in ("ask", "fail") or item["resume"] and self.waits(item)
            ):
                waits = "、".join(self.waits(item)) if item["resume"] else ""
                self.notice(
                    f"unsafe-{item['run']}-{item['turn']}", n, f"#{n} 的工作目錄無法交還",
                    [f"原因：{unsafe(place)}。系統保留現場，清理後會自動繼續。",
                     *([f"#{n} 正在等：{waits}。工作目錄交還前，其他單也無法開始。"] if waits else [])],
                )  # fmt: skip
                self.need(item, "unsafe")
        elif (
            run["phase"] == "running"
            and item["phase"] == "running"
            and agent["now"] - run["sent"] >= IDLE_GRACE
        ):
            p = self.pr(item)
            if p and p.get("state") == "closed":
                closed = self.row(n)["state"] == "closed"
                await self.begin(item, "cancel" if closed else "closed", pr=p["number"])
            elif not safe or item["reminded"]:
                left = "，工作目錄有未提交或未推送的內容" if not safe else ""
                await self.ask(
                    item,
                    "rescue",
                    f"#{n} 已停止，但沒有回報",
                    [f"系統保留現場{left}。`continue` 會請原 session 接著做並回報。"],
                    rule="silent",
                )
            elif not self.p["paused"]:
                item["reminded"] = True
                self.queue(item, "errored" if run.get("errored") else "missing")
                if not self.waits(item) and not self.free(but=n):
                    await self.launch(item)

    def overdue(self, item, run, agent):
        """A turn that never reports looks the same as a long one, so the owner only gets one mail to look."""
        if item["phase"] != "running" or run["phase"] != "running" or agent["now"] - run["sent"] < LONG:
            return
        n = item["n"]
        self.notice(
            f"long-{item['run']}-{item['turn']}", n, f"#{n} 這一輪超過 2 小時還沒回報",
            ["可能只是工作比較大，也可能卡住了。工作目錄還由這張單使用，其他單要等它。"],
            steps=["在 Paseo 打開這張單的 agent，看最後在做什麼。",
                   "還在做事就不用處理，這一輪不會再提醒。",
                   "停著不動，就傳訊息請主 agent 確認現況並回報。"],
        )  # fmt: skip

    def lingering(self, item, run, agent):
        """The work was handed in, but something on the implementation host does not end. Nobody else would
        notice: every look succeeds, and the checkout just stays taken."""
        if agent["quiet"] or run["phase"] not in ("reported", "idle") or item["phase"] == "running":
            item["busy_since"] = None
            return
        item["busy_since"] = item["busy_since"] or self.now
        if self.now - item["busy_since"] < BUSY:
            return
        n, facts = item["n"], run.get("left") or {}
        left = list(dict.fromkeys([*(run.get("open") or []), *facts]))
        who = [
            f"還沒結束的{'主' if x == run['agent'] else '子'} agent：`{x}`" + kept(facts.get(x))
            for x in left
        ] or [f"不是 #{n} 開的 agent，可能是你自己在 STDS 工作目錄開的。"]
        self.notice(
            f"busy-{item['run']}-{item['turn']}", n, f"#{n} 已回報，但實作機還有工作沒結束",
            ["已超過 10 分鐘。工作目錄還不能交還，所以不會開預覽，也不會派下一張。系統不會自動關掉任何東西。", *who],
            steps=["在 Paseo 打開這個 agent，看它還留著什麼。",
                   "還在做事就不用處理，做完會自動繼續。",
                   *(["有提問在等回答，就按 `Dismiss`。不要送出答案，那會讓它開始新的一輪。"]
                     if any(x["questions"] for x in facts.values()) else []),
                   "只是忘了關，就請它結束自己開的終端機或程序，不要封存它。一分鐘內會自動接上。"],
        )  # fmt: skip
        self.need(item, "busy")

    async def reconcile(self, item, run, clock):
        """A call without an answer. Read first: take over what happened, withdraw what did not.

        The other host refuses a call after its deadline, so "not there" is final from then on. A
        withdrawn call goes back to the queue and has to pass every check again.
        """
        call = item["call"]
        if call["op"] == "start":
            arrived, absent = bool(run), not run
        else:
            arrived = bool(run) and run["turn"] == item["turn"]
            absent = bool(run) and run["turn"] == item["turn"] - 1
        if arrived:
            await self.send(item)
        elif not absent:
            await self.ask(
                item, "rescue", f"#{item['n']} 的執行紀錄對不上", ["請在實作機確認現場。"], rule="lost"
            )  # fmt: skip
            item["call"] = None
        elif clock > call["until"]:
            self.withdraw(item, "呼叫沒有送達：" + call.get("error", "沒有回應"))

    def withdraw(self, item, reason):
        call = item["call"]
        if call["op"] == "resume":
            item.update(turn=item["turn"] - 1, resume=call["was"])
        else:
            item.update(run=None, turn=0)
        item.update(phase="queued", call=None, reason=reason)
        if not call["held"]:
            self.p["owner"] = None
        row = self.p["faults"].setdefault(f"launch #{item['n']}", {"since": self.now, "count": 0})
        row.update(count=row["count"] + 1, error=reason[:300])
        if row["count"] == FAULTS:
            self.notice(
                f"refused-{item['n']}-{row['since']}", item["n"], f"#{item['n']} 無法開始", [reason[:300]]
            )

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

    def candidates(self):
        """Everything that could use the checkout now, as (rank, batch, order, issue)."""
        # A delivered version nobody has analysed may still affect the others.
        moved = any(
            i["phase"] == "queued" and (i["resume"] or {}).get("kind") == "moved"
            for i in self.items.values()
        )
        # Its findings may name any other issue, so nothing else continues before they are settled.
        carried = moved and any(i["carry"] for i in self.items.values())
        busy = sum(i["phase"] in ("ci", "review") for i in self.items.values())
        waiting = []
        for n, item in self.items.items():
            if item["phase"] != "queued" or self.waits(item):
                continue
            kind = (item["resume"] or {}).get("kind")
            if not kind and (moved or busy >= 2) or carried and kind != "moved":
                continue
            rank = PRIORITY[kind] + (kind == "approved" and item["gate"] == "prototype") if kind else NEW
            waiting.append((rank, item["batch"], item["order"], n))
        return waiting

    async def dispatch(self):
        if self.free() or self.p["preview_request"]:
            return
        waiting = self.candidates()
        first = min(waiting) if waiting else None
        if first and first[0] < NEW:
            return await self.launch(self.items[first[3]])
        # A prototype that holds up other issues is shown before new work starts, any other one
        # only when nothing else needs the checkout.
        shows = self.prototypes()
        urgent = [x for x in shows if self.blocks(x[0])]
        if first and (self.p.get("yielded") or not urgent):
            self.p["yielded"] = False
            return await self.launch(self.items[first[3]])
        if shows:
            await self.open_preview(*(urgent or shows)[0])

    def prototypes(self):
        """Issues whose prototype waits for its walkthrough and can be shown, in batch order."""
        found = []
        for item in sorted(self.items.values(), key=lambda i: (i["batch"], i["order"])):
            p = self.pr(item) or {}
            if item["phase"] != "gate" or item["gate"] != "prototype" or p.get("error"):
                continue
            if self.asked(item):
                continue
            if p.get("sha") and item["no_preview"] != p["sha"]:
                found.append((item, p))
        return found

    def blocks(self, item):
        """Whether an issue that has not started waits for this prototype."""
        return any(
            i["phase"] == "queued" and item["n"] in (self.row(n) or {}).get("prototypes", [])
            for n, i in self.items.items()
            if n in self.members
        )

    async def open_preview(self, item, p):
        # New work may be waiting behind it, so neither a refusal nor an error is retried forever.
        try:
            got = await self.fx("preview_start", run=item["run"])
        except StepFailed:
            if item["balked"] + 1 < FAULTS:
                item["balked"] += 1
                raise
            got = {"refused": "failed"}
        if not got.get("refused"):
            self.p["preview"] = {"n": item["n"], "since": self.now}
            item["balked"] = 0
            self.hit("preview")
            return
        item["balked"] += 1
        if item["balked"] >= FAULTS:
            item["no_preview"] = p["sha"]  # the walkthrough is still the owner's turn, see invite

    async def launch(self, item):
        """Reserve the checkout, then call. The same call is repeated until its result is known."""
        n = item["n"]
        limits = {"held": self.p["owner"] == n, "until": self.f["agent"]["now"] + CALL_LIMIT}
        self.p["owner"] = n
        if item["resume"]:
            item["turn"] += 1
            values = {k: v for k, v in item["resume"].items() if k != "kind"}
            item["call"] = {
                "op": "resume",
                "kind": item["resume"]["kind"],
                "values": values,
                "was": item["resume"],
                **limits,
            }
        else:
            run = spec.sha([n, item["batch"], item["attempt"], self.now])[:16]
            item.update(run=run, turn=1, reminded=False)
            item["call"] = {"op": "start", "required": self.row(n)["stage"], **limits}
        item.update(phase="running", resume=None, reason=None)
        await self.send(item)

    async def send(self, item):
        try:
            await self.deliver(item)
        except StepFailed as exc:
            if item["call"]:
                item["call"]["error"] = str(exc)[:200]
            raise

    async def deliver(self, item):
        call = item["call"]
        if call["op"] == "start":
            got = await self.fx(
                "start", issue=item["n"], run=item["run"], required=call["required"], until=call["until"]
            )
        else:
            pr = self.pr(item)
            values = {
                k: v
                for k, v in call["values"].items()
                if k in ("pr", "review", "comment", "gate", "jobs")
            }
            if call["kind"] not in ("changes", "revise", "ci", "approved", "conflict"):
                values.pop("pr", None)
            got = await self.fx(
                "resume",
                run=item["run"],
                turn=item["turn"],
                kind=call["kind"],
                until=call["until"],
                head=(pr or {}).get("sha"),
                required=None if item["delivered"] or item["passed"] else self.row(item["n"])["stage"],
                **values,
            )
        if got.get("refused"):
            # Certain that nothing happened. The next attempt passes every check again.
            self.withdraw(item, "實作機尚未就緒：" + got["refused"])
            return
        row = self.p["faults"].pop(f"launch #{item['n']}", None)
        if row:
            self.recovered(f"refused-{item['n']}-{row['since']}", f"#{item['n']} 已經開始", row["since"])
        if got.get("unsure"):
            # The call stays until the question is on GitHub. Asking again sends nothing twice.
            await self.ask(
                item, "rescue", f"#{item['n']} 是否已送達實作端無法確定",
                ["系統保留工作目錄，沒有重送。請在實作機確認後再決定。"], private=["狀況：" + got["unsure"]], rule="unsure",
            )  # fmt: skip
            item["call"] = None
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
        request, pv, agent = self.p["preview_request"], self.p["preview"], self.f["agent"]
        if not agent:
            return
        there = agent.get("preview")
        if there and not pv:
            # Started, but the answer was lost. Take it over, the rules below then decide.
            n = next((n for n, i in self.items.items() if i["run"] == there["run"]), None)
            pv = self.p["preview"] = {"n": n, "since": self.now}
        if pv:
            item, age = self.items.get(pv["n"]), self.now - pv["since"]
            gone = not there or there.get("status") in ("failed", "stopped")
            open_ = bool(item) and item["phase"] == "gate"
            if (
                open_
                and not gone
                and there.get("status") == "ready"
                and not (item["shown"] or self.asked(item))
            ):
                item["shown"] = True
                self.turn(item, "prototype", item["event"]["key"], self.f.get("preview_url"))
            # Others wait at most half an hour for an answer. After one new issue the preview comes back.
            over = request == "stop" or not open_ or gone or age >= PREVIEW_LIMIT
            gives = not over and age >= PREVIEW_YIELD and bool(self.candidates())
            over = over or gives
            if open_ and (request == "stop" or (gone and age < PREVIEW_YIELD)):
                item["no_preview"] = (self.pr(item) or {}).get("sha")
            if over:
                await self.fx("preview_stop")
                self.p["preview"] = None
                self.p["yielded"] = gives
                self.p["preview_request"] = None if request in ("stop", pv["n"]) else request
            elif request == pv["n"]:
                self.p["preview_request"] = None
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
        if want == "gate" and not item["shown"]:
            want = None  # not announced yet
        turn = want in ("gate", "review") and item["pr"]
        if not want and any(t["issue"] == item["n"] for t in self.p["tickets"].values()):
            want = "ticket"
        want = want or item["need"]
        if want == "owner":
            want = "owner-" + str(item["ticket"])
        if want == item["assigned"]:
            return
        # GitHub only notifies on a new assignment, so a change of reason assigns again.
        if item["assigned"]:
            await self.fx("assign", n=item["n"], on=False)
            item["assigned"] = None
        if turn:
            await self.fx("review", pr=item["pr"])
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
        [
            {k: v for k, v in p.items() if k not in ("last_tick", "last_ok", "faults", "use", "use_now")},
            items,
        ],
        sort_keys=True,
        default=str,
    )
