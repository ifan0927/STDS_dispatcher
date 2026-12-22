"""A per-poll view. No writes, no persistent dependency cache."""

import re

import deps
from github import BOT, OWNER

LABELS = {
    "ready",
    "in-progress",
    "needs-planning",
    "needs-owner",
    "waiting-deps",
    "in-review",
    "failed",
    "blocking",
}


def stage(issue):
    text = issue["body"]
    if "原型走查" in issue["title"] or "**原型走查**" in text:
        return "prototype"
    if (
        re.search(r"(?m)^## 等級\s+[*` ]*hard\b", text)
        and re.search(r"(?ms)^## 規則編號\s+(?!\s*無)((?!^## ).)*[A-Z]+[-0-9]+", text)
        and re.search(r"(?i)backend/|後端|domain|migration|api 合約|權限矩陣", text)
    ):
        return "tests"
    return None


class Board:
    def __init__(self, gh, state, probe=None):
        self.gh = gh
        self.rows = gh.board()
        self.state = state
        self.graph = {}
        self.native = {}
        self.invalid = {}
        self.proofs = {}
        self.open = {
            r["issue"]: r for r in state["runs"].values() if r["phase"] not in ("done", "dropped")
        }
        todo = list(self.open) + [n for n, i in self.rows.items() if "ready" in i["labels"]]
        if probe is not None:
            todo.append(probe)
        while todo:
            n = todo.pop()
            if n in self.graph or n in self.invalid:
                continue
            row = self.row(n)
            if not row or row["state"] != "open":
                self.invalid[n] = "issue not open"
                continue
            try:
                self.native[n] = gh.native(n)
                spec = deps.parse(row["body"], self.native[n])
                before = self.open.get(n, {}).get("before")
                if before:
                    spec["merged"] = sorted(set(spec["merged"] + [before]))
                for ref in {x for seq in spec.values() for x in seq}:
                    other = self.row(ref)
                    if not other or ref == n:
                        raise ValueError(f"missing or self dependency #{ref}")
                    if other["state"] == "open":
                        todo.append(ref)
                self.graph[n] = spec
            except ValueError as exc:
                self.invalid[n] = str(exc)
        for n in deps.cycles(self.graph):
            self.invalid[n] = "cyclic dependency"

    def row(self, number):
        if number not in self.rows:
            self.rows[number] = self.gh.issue(number)
        return self.rows[number]

    def merged(self, n):
        if self.row(n)["state"] != "closed":
            return False
        if n not in self.proofs:
            self.proofs[n] = self.gh.merged(n)
        return self.proofs[n]

    def passed(self, n):
        for r in reversed(list(self.state["runs"].values())):
            if r["issue"] != n:
                continue
            if not r.get("prototype") or r["phase"] in ("failed", "dropped"):
                return False
            if r["phase"] == "deps" and r.get("gate") == "prototype":
                p = self.gh.pr(r["pr"])
                return (
                    p["state"] == "open"
                    and p["sha"] == r["prototype"]["sha"]
                    and p["draft"]
                    and p["branch"] == r["branch"]
                )
            return True
        return False

    def pending(self, n, gate=None):
        if n in self.invalid:
            return [self.invalid[n]]
        d = self.graph[n]
        waiting = [f"#{x} merged" for x in d["merged"] if not self.merged(x)]
        waiting += [f"#{x} prototype-ok" for x in d["prototype"] if not self.passed(x)]
        if gate:
            if gate == "prototype" and not d["resume"]:
                waiting.append("missing Resume-after")
            waiting += [f"#{x} merged" for x in d["resume"] if not self.merged(x)]
        return waiting

    def ready(self, n):
        row = self.row(n)
        if not row or row["state"] != "open" or row["author"] not in (OWNER, BOT):
            return None
        if set(row["labels"]) & LABELS != {"ready"} or n in self.open:
            return None
        event = self.gh.ticket(n)
        if not event or self.state["consumed"].get(str(n)) == event:
            return None
        return event
