"""Coarse recovery after the process data is lost. Facts come from GitHub and the live sessions only.

Nothing is resumed here. Uncertain work becomes a question for the owner, and dispatching stays paused.
The same proofs count as in normal operation: a comment or a closed issue alone proves nothing.
"""

import re

from flow import rules, spec
from flow.hub import Facts
from target import APP, BOT, OWNER


def _settled(comments, n, head, kinds):
    """Whether the batch holds a result of this kind for this version, with nothing left open."""
    for c in comments:
        if c["author"] == APP and c["body"].startswith(spec.item_marker(n)):
            for e in spec.item_entries(c["body"]):
                first = e.splitlines()[0]
                if (not head or head in first) and re.search(rf" · ({kinds}) · ", first):
                    return "等 Ifan 決定" not in e or "決議 `" in e
    return False


def _questions(hub, n):
    """Open questions on one issue, as tickets: unreleased hold keys, and those nobody answered."""
    comments, found = hub.gh.comments(n), {}
    for c in comments:
        m = spec.QUESTION.match(c["body"]) if c["author"] == APP else None
        if not m:
            continue
        ticket = m[1]
        _, keys = spec.asked(comments, ticket, APP)
        answers = spec.decisions(comments, ticket, OWNER, APP)
        left = [k for k in keys if not any(k in d["release"] for d in answers)]
        if left or not answers:
            found[ticket] = {
                "issue": n, "keys": left, "placed": [], "block": False, "unknown": not answers, "version": None,
            }  # fmt: skip
    return found


def rebuild(hub, now, claim):
    """Return the order for Project/control and a list for the owner. Repeating it asks nothing twice."""
    view = {"items": {}, "tickets": {}, "batches": {}}
    f = Facts(hub.gh, hub.call, view, now).read()
    if f["batch_errors"] or f["agent"] is None:
        raise RuntimeError("批次無效或連不到實作機，先排除再重建：" + str(f["batch_errors"]))
    sessions = {}
    for key, r in f["agent"]["runs"].items():
        old = sessions.get(r["issue"])
        if not old or r["sent"] > old[1]["sent"]:
            sessions[r["issue"]] = (key, r)
    items, tickets, report, own = {}, {}, [], set()
    for b in f["batches"]:
        notes = hub.gh.comments(b["number"])
        for order, n in enumerate(b["members"]):
            row = hub.gh.issue(n)
            fact = f["issues"].get(str(n)) or {}
            digest = spec.digest(row["title"], row["body"])
            # An edit by anybody else is asked about on the first look, exactly as in normal operation.
            trusted = fact.get("trusted") and fact.get("digest") == digest
            item = rules.new_item(n, b["number"], order, digest if trusted else None)
            item["trusted_at"] = b["created"]
            key, run = sessions.get(n, (None, None))
            mine = [p for p in (hub.gh.pr(x) for x in hub.gh.linked(n)) if p["author"] == BOT]
            merged = [p for p in mine if p["state"] == "merged"]
            opened = [p for p in mine if p["state"] == "open"]
            why = title = None
            if merged:
                p = merged[-1]
                item.update(pr=p["number"], branch=p["branch"], phase="ci")
                proof = Facts(hub.gh, hub.call, view, now).pull(n, item)
                known = _settled(notes, n, p["sha"], "交付|合併後補查|PR 說明改版")
                if rules.evidence(proof) and proof["proof"] and known:
                    item["phase"] = "done"
                elif rules.evidence(proof) and proof["proof"]:
                    why, title = "unreported", f"#{n} 已合併，復原後找不到對應的分析結論"
                else:
                    why, title = "unreported", f"#{n} 已合併，但合併證據不完整"
            elif row["state"] == "closed" and opened:
                why, title = "rescue", f"#{n} 已關閉，但 PR #{opened[-1]['number']} 還開著"
            elif row["state"] == "closed":
                # Without a recorded cancellation the normal flow analyses it again.
                item["phase"] = "cancelled" if _settled(notes, n, None, "取消") else "queued"
            elif run or opened:
                why, title = "rescue", f"#{n} 復原後需要確認"
            if opened and why == "rescue":
                item.update(pr=opened[-1]["number"], branch=opened[-1]["branch"])
            if run and why == "rescue":
                item.update(run=key, turn=run["turn"], branch=run["branch"], agent=run["agent"])
                item["pr"] = run["pr"] or item["pr"]
            for t, q in _questions(hub, n).items():
                tickets[t] = q
            if why:
                ticket = spec.sha([n, "rebuild", claim])[:10]
                head = (merged or opened or [{}])[-1].get("sha") or "無 PR"
                then = (
                    "直接以合併內容做影響分析。" if why == "unreported" else "請原 session 依現況繼續。"
                )
                lines = [f"最後可證實的版本：{head}", "`continue` 會" + then, "這不會解除任何扣住。"]
                hub.question(n, ticket, title, lines, [])
                own.add(ticket)
                tickets[ticket] = {
                    "issue": n, "keys": [], "placed": [], "block": True, "unknown": why == "unreported", "version": None,
                }  # fmt: skip
                back = "ci" if merged else "queued"
                item.update(phase="owner", why=why, ticket=ticket, reason=title, back=back, asks=1)
                report.append(f"{title}（{head}）")
            items[str(n)] = item
    for t, q in tickets.items():
        if t not in own:
            what = "、".join(q["keys"]) or "沒有回覆的提問"
            report.append(f"#{q['issue']} 未結：{what}（ticket {t}）")
    return {"op": "rebuild", "claim": claim, "items": items, "tickets": tickets}, report
