"""STDS issue handoff, §7. Validate metadata separately from human-readable text."""

import hashlib
import json
import re

from target import BOT, OWNER

_TEXT = ("question", "evidence", "impact", "suggested")
_FIELDS = {"issue", "run", "revision", "kind", *_TEXT}
_MARKER = re.compile(
    r"<!-- stds:decision ticket=([0-9a-f]{10}) "
    r"result=(clarify|continue|amend|followup|before)(?: child=([1-9][0-9]{0,9}))? -->"
)
# Human evidence may cite a line/section. Never put an untrusted URL or an
# encoded path in the repository contents request.
_REFERENCE = re.compile(
    r"(?m)^[ \t]*依據[：:][ \t]*`?((?:docs/(?:rules|adr)|api)/[\w./-]+)"
    r"(?:#[^\s`]+)?`?(?=[ \t\r\n。]|$)"
)
_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]|\r(?!\n)"
)
# Best effort only. The author must remove customer data and private material
# before calling Q. These checks do not establish that a message is public-safe.
_PRIVATE = re.compile(
    r"<!--\s*stds:|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:gh[pousr]_|github_pat_|sk-(?:ant-|proj-)?)[\w-]{12,}"
    r"|\b(?:authorization\s*:\s*(?:basic|bearer)|bearer)\s+\S+"
    r"|\b(?:api[_-]?key|access[_-]?token|password|passwd|client[_-]?secret)\s*[:=]\s*\S+"
    r"|\w+://[^/\s:@]+:[^/\s@]+@",
    re.I,
)


def digest(issue):
    """Hash the exact title and body pair, independent of labels and comments."""
    raw = json.dumps(
        [issue["title"], issue["body"] or ""], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate_ask(data):
    _check(isinstance(data, dict) and set(data) == _FIELDS, "提問欄位不符")
    _check(type(data["issue"]) is int and data["issue"] > 0, "單號無效")
    for name, size in (("run", 16), ("revision", 40)):
        value = data[name]
        _check(
            isinstance(value, str) and len(value) == size and re.fullmatch("[a-f0-9]+", value),
            "run 或 revision 無效",
        )
    _check(data["kind"] in ("decision", "split", "blocked"), "問題分類無效")
    for name in _TEXT:
        value = data[name]
        _check(
            isinstance(value, str) and value.strip() and len(value) <= 1600,
            f"{name} 須為 1 到 1600 字的文字",
        )
        _check(
            not _CONTROL.search(value) and not _PRIVATE.search(value),
            f"{name} 疑似含有敏感資訊或控制標記，請先移除",
        )


def question(data, ticket):
    """Return the public question. Never place unchecked text inside the marker."""
    validate_ask(data)
    _check(isinstance(ticket, str) and re.fullmatch("[0-9a-f]{10}", ticket), "ticket 無效")
    marker = (
        f"<!-- stds:question ticket={ticket} run={data['run']} "
        f"rev={data['revision']} kind={data['kind']} -->"
    )
    lines = [marker, "**需要規劃決定**", ""]
    for label, field in zip(("問題", "證據", "影響", "建議"), _TEXT):
        lines.append(label + "：" + data[field].strip().replace("\r\n", "\n"))
    return "\n".join(lines)


def decision(comment, run, issue, gh):
    """Validate one candidate for the *current* ticket. Ignore other messages.

    Caller orders by (created, id), consumes each ticket once and rechecks the
    accepted version before dispatch. Only static reasons are safe to publish.
    """
    text = comment.get("body") or ""
    first, _, body = text.partition("\n")
    first = first.removesuffix("\r")
    ticket = run.get("ticket")
    if not ticket or not first.startswith("<!-- stds:decision"):
        return None
    if not re.search(r"\bticket=" + re.escape(ticket) + r"\b", first):
        return None
    match = _MARKER.fullmatch(first)
    _check(match and match[1] == ticket, "決議標記格式不符")
    _check(issue.get("number") == run["issue"], "決議對應單號不符")
    _check(comment.get("author") == OWNER, "決議作者不符")
    _check(comment.get("edited") is False, "決議曾由他人編輯或無法確認編輯紀錄")
    _check(type(comment.get("id")) is int and comment["id"] > 0, "決議留言編號無效")
    _check(type(comment.get("created")) is int and comment["created"] > run["asked"], "決議必須晚於問題")
    body = body.strip()
    _check(
        body.removeprefix("**決議**").strip()
        and not _CONTROL.search(body)
        and not re.search(r"<!--\s*stds:", body, re.I),
        "決議內容空白或含多重標記",
    )

    result, child = match[2], int(match[3]) if match[3] else None
    _check(
        (child is not None) == (result in ("before", "followup")), "只有 before 和 followup 需要 child"
    )
    _check(
        (digest(issue) != run["spec"]) == (result == "amend"),
        "單子版本與決議不符，只有 amend 必須變更標題或內文",
    )

    if result == "clarify":
        ref = _REFERENCE.search(body)
        _check(
            ref and all(part not in ("", ".", "..") for part in ref[1].split("/")),
            "請在依據行引用規則、ADR 或 API 合約檔案",
        )
        _check(gh.exists(ref[1]), "依據所列檔案不存在於 dev")
    if result == "before":
        _check(
            not run.get("blocking") and not run.get("pr") and run["sha"] == run["base"],
            "已有實作進度，不能改以前置單處理",
        )
    if child is not None:
        _check(child != run["issue"], "不能指定本單為子單")
        target = gh.issue(child)
        _check(
            target
            and target["number"] == child
            and target["state"] == "open"
            and target["author"] in (OWNER, BOT),
            "子單不存在、已關閉或作者不符",
        )

    return {"id": comment["id"], "result": result, "child": child, "body": body}
