"""Everything the control side does outside Restate: read facts, write to GitHub, call the other host, mail.

Writes look first, act once and read back, so repeating a step after a crash cannot duplicate its effect.
"""

import json
import re
import smtplib
import subprocess
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, urlencode

import jwt

import deps
from board import stage
from flow import impact, spec
from github import Api
from issues import _login, _repo
from target import APP, BASE, BOT, NAME, ORG, OWNER, REPO

RULE_ID = re.compile(r"\b[A-Z]{2,12}-[0-9]{3}\b")
DOC = re.compile(r"\bdocs/[\w./\-\u4e00-\u9fff]+\.md\b")
DIFF_LIMIT = 160_000
EDITS = _repo("""
query($number:Int!) {
  repository(owner:"@ORG",name:"@NAME") {
    issue(number:$number) {
      number createdAt
      userContentEdits(first:100) {
        totalCount nodes { editedAt deletedAt editor { __typename login } }
      }
      timelineItems(last:100,itemTypes:[RENAMED_TITLE_EVENT]) {
        totalCount nodes { ... on RenamedTitleEvent { createdAt actor { __typename login } } }
      }
    }
  }
}""")


def _when(text):
    from datetime import datetime

    return int(datetime.fromisoformat(text).timestamp())


class App(Api):
    """GitHub App transport. The key never leaves this account and tokens last one hour."""

    def __init__(self, app_id, key_path, api="https://api.github.com"):
        self.app_id, self.key_path, self.api = app_id, key_path, api
        self.token, self.until = None, 0

    def _call(self, method, path, payload, auth):
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            self.api + "/" + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + auth,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "stds-flow",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=35) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise FileNotFoundError("GitHub object not found") from None
            raise RuntimeError(f"GitHub API {exc.code} on {method} {path.split('?')[0]}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise RuntimeError(f"GitHub unreachable on {method} {path.split('?')[0]}") from None
        return json.loads(raw) if raw.strip() else None

    def _auth(self):
        now = int(time.time())
        if now < self.until - 300:
            return self.token
        key = Path(self.key_path).read_text()
        proof = jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)}, key, algorithm="RS256"
        )
        home = self._call("GET", f"repos/{REPO}/installation", None, proof)
        row = self._call(
            "POST", f"app/installations/{home['id']}/access_tokens", {"repositories": [NAME]}, proof
        )
        self.token, self.until = row["token"], _when(row["expires_at"])
        self.permissions = row.get("permissions") or {}
        return self.token

    def _request(self, method, path, payload=None):
        target = path[1:] if path.startswith("/") else "repos/" + REPO + ("/" + path if path else "")
        return self._call(method, target, payload, self._auth())

    def patch(self, path, payload):
        return self._request("PATCH", path, payload)


def edited_only_by(gh, n, since, people):
    """No text or title change after `since` by anyone else. Unreadable history counts as a change."""
    row = gh._issue_query(n, EDITS)
    edits, names = row["userContentEdits"], row["timelineItems"]
    if edits["totalCount"] > len(edits["nodes"]) or names["totalCount"] > len(names["nodes"]):
        return False
    # The first entry is the original text, written by the author.
    text = [
        (e["editor"], e["editedAt"])
        for e in edits["nodes"]
        if _when(e["editedAt"]) > _when(row["createdAt"])
    ]
    changes = text + [(e["actor"], e["createdAt"]) for e in names["nodes"]]
    return all(_login(who) in people for who, at in changes if _when(at) > since)


class Facts:
    """One read-only pass over GitHub and the implementation host."""

    def __init__(self, gh, call, view, now):
        self.gh, self.call, self.view, self.now = gh, call, view, now
        self.items = {int(n): i for n, i in view["items"].items()}
        self.proofs = set(view["proofs"])

    def read(self):
        gh = self.gh
        self.rows = gh.board()
        batches, errors = self.batches()
        members = {n: b for b in batches for n in b["members"]}
        over = {n for n, i in self.items.items() if i["phase"] in ("done", "cancelled")}
        wanted = (set(members) | set(self.items)) - over
        self.graph, self.invalid = {}, {}
        self.dependencies(wanted)
        issues = {str(n): self.issue(n, members.get(n)) for n in sorted(wanted)}
        # Another open issue may carry a hold, or appear in an analysis, without being in a batch yet.
        for n, row in self.rows.items():
            if n not in wanted and row and row["state"] == "open" and not spec.is_batch(row["body"]):
                issues[str(n)] = self.outline(row)
        agent, reports = self.agent()
        # A first report names a PR this process has not seen. Its description is part of the event.
        fresh = {x["issue"]: x["pr"] for x in reports if x.get("pr")}
        prs = {}
        for n, i in self.items.items():
            i = {**i, "pr": i["pr"] or fresh.get(n)}
            if i["phase"] == "running" and not i["pr"]:
                i["pr"] = self.unreported(n, i["branch"])
            if i["pr"] and i["phase"] not in ("done", "cancelled"):
                try:
                    prs[str(n)] = self.pull(n, i)
                except (RuntimeError, FileNotFoundError, ValueError, KeyError) as exc:
                    prs[str(n)] = {"error": f"PR #{i['pr']}：{exc}"}
        return {
            "now": self.now,
            "batches": batches,
            "batch_errors": errors,
            "issues": issues,
            "prs": prs,
            "decisions": self.decisions(issues),
            "agent": agent,
            "reports": reports,
            "proofs": sorted(self.proofs),
        }

    def unreported(self, n, branch):
        """The PR of a run that has not reported yet. It may already be merged."""
        for x in self.gh.linked(n) if branch else ():
            p = self.gh.pr(x)
            if p["author"] == BOT and p["branch"] == branch:
                return x
        return None

    def batches(self):
        good, bad = [], []
        for n, row in sorted(self.rows.items()):
            # Anyone can open an issue here. Only the owner's batches exist for this program.
            if not spec.is_batch(row["body"]) or row["author"] != OWNER:
                continue
            digest = spec.sha([row["title"], row["body"]])
            try:
                members = spec.batch(row["body"])
                known = self.view["batches"].get(str(n))
                if known and known["sha"] == digest:
                    created = known["created"]
                else:
                    if not edited_only_by(self.gh, n, 0, {OWNER}):
                        raise ValueError("批次單曾由其他人修改")
                    created = _when(self.gh._issue_query(n, EDITS)["createdAt"])
                for m in members:
                    if self.row(m) is None:
                        raise ValueError(f"找不到 #{m}")
                good.append({"number": n, "members": members, "sha": digest, "created": created})
            except ValueError as exc:
                bad.append({"number": n, "error": str(exc)})
        twice = {}
        for b in good:
            for m in b["members"]:
                twice.setdefault(m, []).append(b["number"])
        clash = {m: x for m, x in twice.items() if len(x) > 1}
        for b in list(good):
            mine = [m for m in b["members"] if m in clash]
            if mine:
                good.remove(b)
                bad.append(
                    {
                        "number": b["number"],
                        "error": f"#{mine[0]} 同時在 " + "、".join(f"#{x}" for x in clash[mine[0]]),
                    }
                )
        return good, bad

    def row(self, n):
        if n not in self.rows:
            self.rows[n] = self.gh.issue(n)
        return self.rows[n]

    def dependencies(self, wanted):
        todo = list(wanted)
        while todo:
            n = todo.pop()
            row = self.row(n)
            if n in self.graph or n in self.invalid or not row or row["state"] != "open":
                continue
            try:
                parsed = deps.parse(row["body"], self.gh.native(n))
                for ref in {x for seq in parsed.values() for x in seq}:
                    other = self.row(ref)
                    if not other or ref == n:
                        raise ValueError(f"相依 #{ref} 不存在或指向自己")
                    if other["state"] == "open":
                        todo.append(ref)
                self.graph[n] = parsed
            except ValueError as exc:
                self.invalid[n] = str(exc)
        for n in deps.cycles(self.graph):
            self.invalid[n] = "相依形成循環"

    def merged(self, n):
        """Managed work counts only after its own analysis is settled."""
        if n in self.items:
            return self.items[n]["phase"] == "done"
        if self.row(n)["state"] != "closed":
            return False
        if n not in self.proofs and self.gh.merged(n):
            self.proofs.add(n)
        return n in self.proofs

    def passed(self, n):
        i = self.items.get(n)
        return bool(i and (i["phase"] == "done" or i["passed"] == "prototype"))

    def outline(self, row):
        return {
            "state": row["state"], "digest": spec.digest(row["title"], row["body"]), "trusted": True,
            "holds": spec.holds(row["body"]), "invalid": None, "waits": [], "resume_waits": [],
            "resume_after": [], "needs": [], "open_prs": [], "stage": None, "merged": False,
        }  # fmt: skip

    def issue(self, n, batch):
        row = self.row(n)
        if not row:
            return {**self.outline({"title": "", "body": "", "state": "missing"}), "error": "missing"}
        out, item = self.outline(row), self.items.get(n)
        out["stage"] = stage(row)
        out["invalid"] = self.invalid.get(n)
        if row["author"] not in (OWNER, BOT, APP):
            out["invalid"] = "作者不是規劃端"
        graph = self.graph.get(n)
        if graph:
            out["needs"] = sorted({x for seq in graph.values() for x in seq})
            out["resume_after"] = graph["resume"]
            out["waits"] = [f"#{x} 合併" for x in graph["merged"] if not self.merged(x)]
            out["waits"] += [f"#{x} 原型通過" for x in graph["prototype"] if not self.passed(x)]
            out["resume_waits"] = [f"#{x} 合併" for x in graph["resume"] if not self.merged(x)]
        if not item or item["spec"] != out["digest"]:
            since = (
                self.view["batches"].get(str(item["batch"]), {}).get("created", 0)
                if item
                else batch["created"]
            )
            out["trusted"] = edited_only_by(self.gh, n, since, {OWNER, APP})
        if row["state"] == "closed":
            out["merged"] = bool(item and self.gh.merged(n))
        elif (
            (not item or item["phase"] == "queued")
            and not (item and item["pr"])
            and not out["waits"]
            and not out["invalid"]
        ):
            out["open_prs"] = [
                x for x in self.gh.linked(n) if self.gh.get(f"pulls/{x}")["state"] == "open"
            ]
        return out

    def pull(self, n, item):
        p = self.gh.pr(item["pr"])
        out = {
            "number": p["number"], "state": p["state"], "draft": p["draft"], "sha": p["sha"],
            "valid": p["author"] == BOT and p["branch"] == item["branch"] and n in p["linked"],
            "body": spec.sha(re.sub(r"\[[xX]\]", "[ ]", " ".join(p["body"].split())))[:16],
            "by_owner": p["by"] == OWNER, "reviews": [], "checks": {"status": "pending"}, "proof": False,
        }  # fmt: skip
        if item["phase"] in ("running", "analysing") and p["state"] == "open":
            return out
        out["reviews"] = [
            {k: r[k] for k in ("id", "sha", "state", "submitted", "edited")} | {"body": r["body"][:200]}
            for r in self.gh.reviews(p["number"])
            if r["author"] == OWNER and r["state"] not in ("PENDING", "DISMISSED")
        ]
        if p["state"] == "merged" or (p["state"] == "open" and item["phase"] in ("ci", "review")):
            out["checks"] = self.gh.checks(p["number"], p["sha"], ("open", "merged"))
        if p["state"] == "merged":
            out["proof"] = bool(self.gh.merged(n, p["number"]))
        return out

    def decisions(self, issues):
        """Tickets come from this process and from the holds on GitHub, so none is lost with the state."""
        tickets = {t: x["issue"] for t, x in self.view["tickets"].items()}
        for row in issues.values():
            for h in row["holds"]:
                if h["ticket"]:
                    tickets.setdefault(h["ticket"], h["source"])
        comments, out = {}, {}
        for ticket, n in sorted(tickets.items()):
            if n not in comments:
                try:
                    comments[n] = self.gh.comments(n)
                except (RuntimeError, FileNotFoundError):
                    comments[n] = []
            out[ticket] = spec.decisions(comments[n], ticket, OWNER, APP)
        return out

    def agent(self):
        try:
            return self.call("inspect", {}), self.call("collect", {})["reports"]
        except RuntimeError as exc:
            self.view.setdefault("warnings", []).append(str(exc))
            return None, []


class Hub:
    """The effects named by rules.Engine."""

    def __init__(self, gh, call, mailer):
        self.gh, self.call, self.mailer = gh, call, mailer

    def facts(self, view, now):
        return Facts(self.gh, self.call, view, now).read()

    # Comments: find by first line and author, update in place, never post blindly twice

    def _find(self, n, marker):
        found = [
            c
            for c in self.gh.comments(n)
            if c["author"] == APP and c["body"].splitlines()[:1] == [marker]
        ]
        if len(found) > 1:
            raise RuntimeError(f"#{n} has duplicate records")
        return found[0] if found else None

    def _post(self, n, text):
        old = self._find(n, text.splitlines()[0])
        if not old:
            row = self.gh.post(f"issues/{n}/comments", {"body": text})
            old = {"id": row["id"], "body": row["body"]}
        elif old["body"].replace("\r\n", "\n") != text:
            self.gh.patch(f"issues/comments/{old['id']}", {"body": text})
        seen = self._find(n, text.splitlines()[0])
        if not seen or seen["body"].replace("\r\n", "\n").rstrip() != text.rstrip():
            raise RuntimeError(f"#{n} comment not confirmed")
        return seen["id"]

    def question(self, n, ticket, title, lines, keys):
        text = spec.question(ticket, n, title, [public(x) for x in lines], keys)
        old = self._find(n, text.splitlines()[0])
        # A question is evidence for later decisions. Once asked, its text does not move.
        found = old["id"] if old else self._post(n, text)
        return f"https://github.com/{REPO}/issues/{n}#issuecomment-{found}"

    def answer(self, n, ticket, path, quote):
        text = f"<!-- stds:answer v=2 ticket={ticket} -->\n**依文件作答**\n\n`{path}`（{BASE}）：\n\n"
        return self._post(n, text + "\n".join("> " + x for x in quote.splitlines()))

    def record(self, batch, n, key, text):
        """At most one comment per issue on the batch, holding each event once."""
        text = neutral(text)
        old = self._find(batch, spec.item_marker(n))
        entries = [e for e in (spec.item_entries(old["body"]) if old else []) if spec.entry_key(e) != key]
        # GitHub accepts 65,536 characters. The oldest entries go first.
        while entries and len(spec.item_comment(n, [text, *entries])) > 60_000:
            entries.pop()
        self._post(batch, spec.item_comment(n, [text, *entries]))

    # Issue text: compare, write, read back

    def _edit(self, n, change):
        row = self.gh.issue(n)
        if not row or row["state"] != "open":
            return None
        new = change(row["body"].replace("\r\n", "\n"))
        if new != row["body"].replace("\r\n", "\n"):
            fresh = self.gh.issue(n)
            if fresh["body"] != row["body"]:
                raise RuntimeError(f"#{n} changed while editing")
            self.gh.patch(f"issues/{n}", {"body": new})
            row = self.gh.issue(n)
            if row["body"].replace("\r\n", "\n").rstrip() != new.rstrip():
                raise RuntimeError(f"#{n} edit not confirmed")
        return row

    def hold(self, n, key, source, ticket):
        return bool(self._edit(n, lambda body: spec.add_hold(body, key, source, ticket)))

    def unhold(self, n, key):
        self._edit(n, lambda body: spec.drop_hold(body, key))

    def revise(self, patches, specs):
        """Check the whole set against the analysed versions before the first write."""
        todo = {}
        for p in patches:
            todo.setdefault(p["issue"], []).append(p)
        final = {}
        for n, rows in todo.items():
            issue = self.gh.issue(n)
            if not issue or issue["state"] != "open":
                return {"conflict": f"#{n} 已關閉"}
            body = issue["body"].replace("\r\n", "\n")
            new = body
            for p in rows:
                new = spec.replace_section(new, p["section"], p["replacement"])
            same = spec.sections(body).keys() == spec.sections(new).keys()
            if spec.digest(issue["title"], new) == spec.digest(issue["title"], body):
                final[n] = None  # a repeated step already wrote it
            elif spec.digest(issue["title"], body) != specs[str(n)] or not same:
                return {"conflict": f"#{n}"}
            else:
                final[n] = new
        digests = {}
        for n, new in final.items():
            row = self._edit(n, lambda body, new=new: body if new is None else new)
            digests[str(n)] = spec.digest(row["title"], row["body"])
        return {"digests": digests}

    def assign(self, n, on):
        self.gh.assign(n, on)

    def close_batch(self, number):
        if self.gh.issue(number)["state"] == "open":
            self.gh.patch(f"issues/{number}", {"state": "closed", "state_reason": "completed"})

    # The other host and mail

    def remote(self, op, data):
        return self.call(op, data)

    def send_mail(self, key, n, subject, lines):
        link = f"https://github.com/{REPO}/issues/{n}" if n else f"https://github.com/{REPO}/issues"
        self.mailer(f"[STDS] {subject}（{key[-10:]}）", "\n".join([*lines, "", link]), key)

    # Material for one analysis

    def file(self, path, ref=None):
        try:
            row = self.gh.get(f"contents/{quote(path, safe='/')}?" + urlencode({"ref": ref or BASE}))
        except FileNotFoundError:
            return None
        import base64

        return base64.b64decode(row["content"]).decode("utf-8", "replace")

    def material(self, event, view):
        """The same read-only snapshot for both models. No earlier score or batch comment is included."""
        base = self.gh.get(f"commits/{BASE}")["sha"]
        c = impact.settings(self.file(".github/stds-dispatch.toml", base))
        rows = self.gh.board()
        n = event["n"]
        own = self.gh.issue(n)
        issues = {
            str(k): {
                "title": r["title"], "body": r["body"], "closed": False,
                "started": view.get(str(k), {}).get("started", False),
            }
            for k, r in rows.items()
            if r and k != n and not spec.is_batch(r["body"]) and r["author"] in (OWNER, BOT, APP)
        }  # fmt: skip
        files, truncated, size = [], False, 0
        pull = self.gh.get(f"pulls/{event['pr']}") if event.get("pr") else None
        if pull:
            for f in self.gh.pages(f"pulls/{event['pr']}/files"):
                patch = f.get("patch")
                generated = any(f["filename"].startswith(x) for x in c["generated_paths"])
                size += 0 if generated else len(patch or "")
                if not generated and (size > DIFF_LIMIT or patch is None and f["changes"]):
                    truncated = True
                keep = None if generated or size > DIFF_LIMIT else patch
                files.append({"path": f["filename"], "status": f["status"], "patch": keep})
        text = json.dumps([own["body"], event, [f["path"] for f in files]], ensure_ascii=False)
        paths = set(DOC.findall(text)) | {"docs/deferred.md"}
        rules = [
            r["path"] for r in self.gh.get(f"contents/docs/rules?ref={base}") if r["path"].endswith(".md")
        ]
        paths |= set(rules)
        for number in set(re.findall(r"ADR[ -]?([0-9]{4})", text)):
            listing = self.gh.get(f"contents/docs/adr?ref={base}")
            paths |= {r["path"] for r in listing if r["name"].startswith(number)}
        docs = {p: d for p in sorted(paths) if (d := self.file(p, base)) is not None}
        rulings = [
            c0["body"].partition("\n")[2].strip()
            for c0 in self.gh.comments(n)
            if c0["author"] == OWNER and not c0["edited"] and c0["body"].startswith("<!-- stds:decision")
        ]
        data = {
            "event": {k: v for k, v in event.items() if k not in ("batch", "body", "report")},
            "approved": {"issue": n, "title": own["title"], "body": own["body"], "decisions": rulings},
            "pr": {"title": pull["title"], "body": pull["body"]} if pull else None,
            "issues": issues,
            "files": files,
            "docs": docs,
            "sensitive_files": impact.sensitive_files(files, c),
            "commit": base,
            "truncated": truncated,
        }
        return {
            "data": data,
            "settings": c,
            "hard": impact.program_rules(event, files, issues, c),
            "specs": {k: spec.digest(r["title"], r["body"]) for k, r in issues.items()},
        }


def public(text):
    """Model and report text goes to a public repository. Refuse rather than guess what to remove."""
    if spec.unsafe(text):
        return "（內容疑似含敏感資訊，已略過。請看信件或實作機。）"
    return neutral(text)


def neutral(text):
    """No accidental mention and no text that could pass for one of our markers."""
    return re.sub(r"@(?=[A-Za-z0-9])", "@\u200b", text.replace("<!--", "&lt;!--"))


def ssh(host, options=()):
    """One fixed operation per connection. The other side ignores anything but the operation name."""

    def call(op, data):
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", *options, host, op]  # fmt: skip
        try:
            p = subprocess.run(args, input=json.dumps(data).encode(), capture_output=True, timeout=240)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"實作機 {op} 逾時") from None
        return reply(op, p.returncode, p.stdout)

    return call


def reply(op, code, out):
    try:
        row = json.loads(out)
    except ValueError:
        raise RuntimeError(f"實作機 {op} 沒有有效回應（{code}）") from None
    if code or not isinstance(row, dict) or "error" in row:
        raise RuntimeError(f"實作機 {op}：{row.get('error', code) if isinstance(row, dict) else code}")
    return row


def smtp(c):
    def send(subject, text, key):
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, c["from"], c["to"]
        # A repeated step reuses the ID, so a duplicate is recognisable.
        m["Message-ID"] = f"<{spec.sha([REPO, key])[:32]}@{c['from'].partition('@')[2]}>"
        m.set_content(text)
        kind = smtplib.SMTP_SSL if c.get("tls", "ssl") == "ssl" else smtplib.SMTP
        with kind(c["host"], int(c["port"]), timeout=30) as server:
            if c.get("tls", "ssl") == "starttls":
                server.starttls()
            if c.get("user"):
                server.login(c["user"], c["password"])
            server.send_message(m)

    return send


__all__ = ["App", "Facts", "Hub", "smtp", "ssh", "ORG"]
