"""Coarse recovery after the process data is lost. Facts come from GitHub and the live sessions only.

Nothing is resumed here. Uncertain work becomes a question for the owner, and dispatching stays paused.
"""

import re

from flow import rules, spec
from flow.hub import Facts
from target import APP, BOT


def _recorded(comments, n, head):
    """Whether the batch already holds a settled delivery result for this commit."""
    for c in comments:
        if c["author"] == APP and c["body"].startswith(spec.item_marker(n)):
            for e in spec.item_entries(c["body"]):
                first = e.splitlines()[0]
                if head in first and re.search(r" · (交付|合併後補查|PR 說明改版) · ", first):
                    return "等 Ifan 決定" not in e
    return False


def rebuild(hub, now):
    """Return the order for Project/control and a list for the owner."""
    view = {"items": {}, "tickets": {}, "batches": {}, "proofs": []}
    f = Facts(hub.gh, hub.call, view, now).read()
    if f["batch_errors"] or f["agent"] is None:
        raise RuntimeError("批次無效或連不到實作機，先排除再重建：" + str(f["batch_errors"]))
    sessions = {}
    for key, r in f["agent"]["runs"].items():
        old = sessions.get(r["issue"])
        if not old or r["sent"] > old[1]["sent"]:
            sessions[r["issue"]] = (key, r)
    items, tickets, report = {}, {}, []
    for b in f["batches"]:
        notes = hub.gh.comments(b["number"])
        for order, n in enumerate(b["members"]):
            row = hub.gh.issue(n)
            item = rules.new_item(n, b["number"], order, spec.digest(row["title"], row["body"]))
            key, run = sessions.get(n, (None, None))
            pulls = [hub.gh.pr(x) for x in hub.gh.linked(n)]
            mine = [p for p in pulls if p["author"] == BOT]
            merged = [p for p in mine if p["state"] == "merged"]
            opened = [p for p in mine if p["state"] == "open"]
            why = title = None
            if merged:
                p = merged[-1]
                item.update(pr=p["number"], branch=p["branch"], delivered=False)
                if row["state"] == "closed" and _recorded(notes, n, p["sha"]):
                    item["phase"] = "done"
                else:
                    why, title = "unreported", f"#{n} 已合併，復原後找不到對應的分析結論"
            elif row["state"] == "closed":
                item["phase"] = "cancelled"
            elif run or opened:
                why, title = "rescue", f"#{n} 復原後需要確認"
                if opened:
                    item.update(pr=opened[-1]["number"], branch=opened[-1]["branch"])
                if run:
                    item.update(run=key, turn=run["turn"], branch=run["branch"], agent=run["agent"])
                    item["pr"] = run["pr"] or item["pr"]
            if why:
                ticket = spec.sha([n, "rebuild", now])[:10]
                head = (merged or opened or [{}])[-1].get("sha") or "無 PR"
                lines = [
                    f"最後可證實的版本：{head}",
                    "`continue` 會"
                    + (
                        "直接以合併內容做影響分析。"
                        if why == "unreported"
                        else "請原 session 依現況繼續。"
                    ),
                    "這不會解除任何扣住。",
                ]
                hub.question(n, ticket, title, lines, [])
                tickets[ticket] = {"issue": n, "keys": [], "block": True, "unknown": why == "unreported"}
                item.update(phase="owner", why=why, ticket=ticket, reason=title, back="queued", asks=1)
                report.append(f"{title}（{head}）")
            items[str(n)] = item
    return {"op": "rebuild", "items": items, "tickets": tickets}, report
