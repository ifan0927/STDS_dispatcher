"""The text formats on GitHub: batches, holds, decisions and the per-issue batch comment."""

import hashlib
import json
import re

from protocol import _CONTROL, _PRIVATE

_BATCH = re.compile(r"<!-- stds:batch v=2 count=([1-9][0-9]{0,2}) -->")
_MEMBER = re.compile(r"[1-9][0-9]*\.[ \t]+#([1-9][0-9]*)[ \t]*")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_KEY = r"[A-Z0-9][A-Za-z0-9-]{0,63}"
_HOLD = re.compile(rf"Hold: ({_KEY}) stage=start ref=#([1-9][0-9]*)/ticket/([0-9a-f]{{10}})")
_LOOKS_LIKE_HOLD = re.compile(r"(?i)^(?:[-*+]\s+)?holds?\b")
QUESTION = re.compile(r"<!-- stds:question v=2 ticket=([0-9a-f]{10}) ")
_DECISION = re.compile(
    rf"<!-- stds:decision ticket=([0-9a-f]{{10}}) result=(continue|accept|revise|redo)(?: release=({_KEY}(?:,{_KEY})*))? -->"
)


def sha(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def unsafe(text):
    """Control characters, forged markers and things that look like credentials."""
    return bool(_CONTROL.search(text) or _PRIVATE.search(text))


# Batches


def is_batch(body):
    return (body or "").lstrip().startswith("<!-- stds:batch")


def batch(body):
    """Return the ordered members. Any doubt about the list makes the whole batch invalid."""
    lines = body.strip().splitlines()
    head = _BATCH.fullmatch(lines[0].strip())
    if not head:
        raise ValueError("批次標記格式不符")
    members = [int(m[1]) for line in lines[1:] if (m := _MEMBER.fullmatch(line.strip()))]
    if any(
        re.match(r"\s*(?:[0-9]+[.)]|[-*+])\s", line) and not _MEMBER.fullmatch(line.strip())
        for line in lines[1:]
    ):
        raise ValueError("批次清單有無法辨識的項目")
    if len(members) != int(head[1]):
        raise ValueError(f"批次成員數不符：標記 {head[1]}，清單 {len(members)}")
    if len(set(members)) != len(members):
        raise ValueError("批次清單有重複的單號")
    return members


# Holds


def _walk(body):
    """Yield (index, line, section or None). Lines in fences and comments belong to no section."""
    section, fence, comment = "", "", False
    for i, line in enumerate((body or "").splitlines()):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            yield i, line, None
        elif comment or stripped.startswith("<!--"):
            comment = "-->" not in stripped
            yield i, line, None
        elif match := _FENCE.match(line):
            fence = match[1]
            yield i, line, None
        elif match := _HEADING.match(line):
            section = match[1].rstrip("# \t").rstrip(":：")
            yield i, line, None
        else:
            yield i, line, section


def _is_heading(line, name):
    m = _HEADING.match(line)
    return bool(m) and m[1].rstrip("# \t").rstrip(":：") == name


def holds(body):
    """Every hold under 相依. A malformed one still holds the issue, with key None."""
    found = []
    for _, line, section in _walk(body):
        if section != "相依" or not _LOOKS_LIKE_HOLD.match(line.strip()):
            continue
        m = _HOLD.fullmatch(line.strip())
        found.append(
            {"key": m[1], "source": int(m[2]), "ticket": m[3]}
            if m
            else {"key": None, "source": None, "ticket": None}
        )
    return found


def digest(title, body):
    """The approved text. Well-formed holds are process notes, everything else counts."""
    rows = list(_walk(body))
    drop = {
        i for i, line, s in rows if s == "相依" and (not line.strip() or _HOLD.fullmatch(line.strip()))
    }
    if not any(s == "相依" and line.strip() and i not in drop for i, line, s in rows):
        # An empty section, or one that exists for the holds alone, says nothing that was approved.
        drop |= {i for i, line, s in rows if s is None and _is_heading(line, "相依")}
    kept = [line.rstrip() for i, line in enumerate((body or "").splitlines()) if i not in drop]
    return sha([title, "\n".join(kept).strip()])


def add_hold(body, key, source, ticket):
    line = f"Hold: {key} stage=start ref=#{source}/ticket/{ticket}"
    if not _HOLD.fullmatch(line):
        raise ValueError("invalid hold")
    present = [h for h in holds(body) if h["key"] == key]
    if present:
        if present != [{"key": key, "source": source, "ticket": ticket}]:
            raise ValueError("a different hold already uses this key")
        return body
    rows = body.splitlines()
    at = last = None
    for i, row, section in _walk(body):
        if section is None and _is_heading(row, "相依"):
            at = last = i
        elif (
            at is not None
            and section == "相依"
            and re.match(r"(Depends-on|Resume-after|Hold):", row.strip())
        ):
            last = i
    if at is None:
        result = body.rstrip() + "\n\n## 相依\n\n" + line + "\n"
    else:
        rows[last + 1 : last + 1] = ["", line] if last == at else [line]
        result = "\n".join(rows) + "\n"
    # A fence left open above would swallow the line. Only a hold that can be read again counts.
    same = [h for h in holds(result) if h["key"] == key] == [
        {"key": key, "source": source, "ticket": ticket}
    ]
    if not same or digest("", result) != digest("", body):
        raise ValueError("cannot place the hold")
    return result


def drop_hold(body, key):
    gone = {
        i
        for i, line, s in _walk(body)
        if s == "相依" and (m := _HOLD.fullmatch(line.strip())) and m[1] == key
    }
    return "\n".join(line for i, line in enumerate(body.splitlines()) if i not in gone) + "\n"


# Questions and decisions


def question(ticket, source, title, lines, keys=(), choice=False):
    """A public question posted by the App. The first line is machine-read, the rest is for people."""
    marker = f"<!-- stds:question v=2 ticket={ticket} keys={','.join(keys) or '-'} -->"
    release = f" release={','.join(keys)}" if keys else ""
    body = [marker, f"**{title}**", "", *lines]
    if keys:
        body += ["", "扣住：" + "、".join(f"`{k}`" for k in keys)]
    if choice:
        body += [
            "",
            f"決定後在 #{source} 留言，第一行從下面兩個選一個照抄，下一行起寫決定：",
            f"- 照現況，PR 不用改：`<!-- stds:decision ticket={ticket} result=accept{release} -->`",
            f"- 要修改 PR：`<!-- stds:decision ticket={ticket} result=revise{release} -->`",
            "`release` 只列要解除的扣住。要用新的分支重做時改為 `result=redo`。",
        ]
        return "\n".join(body)
    body += [
        "",
        f"決定後在 #{source} 留言，第一行為 "
        f"`<!-- stds:decision ticket={ticket} result=continue{release} -->`，下一行起寫決定。",
        "`release` 只列要解除的扣住。要用新的分支重做時改為 `result=redo`。",
    ]
    return "\n".join(body)


def unclear(ticket, comment):
    """The reply to an answer that does not say whether the pull request has to change."""
    return "\n".join(
        [
            f"<!-- stds:unclear v=2 ticket={ticket} comment={comment} -->",
            "**這則決議還沒採用**",
            "",
            "這個提問要選 `result=accept`（照現況，PR 不用改）或 `result=revise`（要修改 PR）。",
            "請重新留一則，格式照上面的提問。在那之前流程不會繼續這張單。",
        ]
    )


def asked(comments, ticket, app):
    """Find the App's own question for this ticket and the hold keys it names."""
    head = re.compile(rf"<!-- stds:question v=2 ticket={ticket} keys=(\S+) -->")
    for c in comments:
        first = c["body"].splitlines()[0].strip() if c["body"].strip() else ""
        if c["author"] == app and not c["edited"] and (m := head.fullmatch(first)):
            return c, [] if m[1] == "-" else m[1].split(",")
    return None, []


def decisions(comments, ticket, owner, app):
    """The owner's valid decisions for one ticket, oldest first. Others are ignored."""
    source, keys = asked(comments, ticket, app)
    result = []
    for c in comments if source else ():
        first, _, text = c["body"].replace("\r\n", "\n").partition("\n")
        m = _DECISION.fullmatch(first.strip())
        if (
            m
            and m[1] == ticket
            and c["author"] == owner
            and not c["edited"]
            and (c["created"], c["id"]) > (source["created"], source["id"])
            and text.strip()
        ):
            named = (m[3] or "").split(",") if m[3] else []
            result.append(
                {
                    "id": c["id"],
                    "result": m[2],
                    "release": [k for k in named if k in keys],
                    "text": text.strip(),
                }
            )
    return result


# The board on the batch issue

STATUS = "<!-- stds:status v=2 -->"


def status(waiting, rows, faults, unheard=()):
    """Generated from the flow. Nobody edits it and nothing reads it back."""
    mine = [f"#{r['issue']}" for r in rows if r["ticket"] or r["state"] in ("等 Ifan", "等先審")]
    lines = [
        STATUS,
        "**目前狀態**（系統自動更新，只供查看）",
        "",
        f"- 派工：{waiting or '可派下一張'}",
        f"- 等 Ifan：{'、'.join(mine) or '沒有'}",
    ]
    if faults:
        lines.append(f"- 有 {faults} 項步驟正在重試，細節在主機的 `flowctl status`")
    if unheard:
        lines.append(f"- 叫醒 Claude 失敗：{'、'.join(unheard)}。請自己把信貼到 Claude 專案討論")
    lines += ["", "| 單 | 狀態 | 原因 | PR | 待答 ticket |", "|---|---|---|---|---|"]
    for r in rows:
        pr = f"#{r['pr']}" if r["pr"] else ""
        ticket = f"`{r['ticket']}`" if r["ticket"] else ""
        lines.append(
            f"| #{r['issue']} | {r['state']} | {r['reason'].replace('|', '/')} | {pr} | {ticket} |"
        )
    return "\n".join(lines)


# The one comment per issue on the batch issue

_ITEM = "<!-- stds:item v=2 issue={} -->"


def item_marker(n):
    return _ITEM.format(n)


def item_comment(n, entries):
    """Newest result on top, earlier ones folded. Each entry is already rendered text."""
    body = [item_marker(n), entries[0]]
    if entries[1:]:
        body += [
            "",
            "<details><summary>先前版本</summary>",
            "",
            "\n\n---\n\n".join(entries[1:]),
            "",
            "</details>",
        ]
    return "\n".join(body)


def item_entries(body):
    """Split a comment written by item_comment back into its entries."""
    text = body.replace("\r\n", "\n").partition("\n")[2]
    current, _, old = text.partition("\n\n<details><summary>先前版本</summary>\n\n")
    return [current.strip()] + (
        [x for x in old.removesuffix("\n\n</details>").split("\n\n---\n\n") if x] if old else []
    )


def entry_key(text):
    m = re.search(r"事件 `([0-9a-f]{16})`", text)
    return m[1] if m else None
