"""What a mail says: the action in the subject, the steps first, the background after them."""

import re
from html import escape

from target import REPO

LINK = f"https://github.com/{REPO}"
TURNS = {
    "tests": "需要測試先審",
    "prototype": "需要原型走查",
    "review": "需要最終審查與合併",
}


def ask(url, choice=False, wakes=False):
    return [
        "等 Claude 準備好建議再決定，不用貼這封信。批次單的「目前狀態」寫著叫醒失敗時才要貼到 Claude 專案討論。"
        if wakes
        else "把這封信貼到 Claude 專案討論。",
        *(["決定 PR 照現況（`accept`）還是要修改（`revise`）。"] if choice else []),
        "決定後由 Claude 貼出決議，流程會自動繼續。",
        f"要自己回覆的話，格式寫在這則留言：{url}",
    ]


def wake(key, n, subject, batch=None, pr=None):
    """What Claude is told: numbers to look up on GitHub. The private lines stay in the mail."""
    kind, _, rest = key.partition("-")
    return "\n".join(
        [
            f"event: {kind}",
            *([f"batch: #{batch}"] if batch else []),
            *([f"issue: #{n}"] if n else []),
            *([f"pr: #{pr}"] if pr else []),
            *([f"ticket: {rest}"] if kind == "ask" else []),
            f"subject: {subject}",
            f"{LINK}/issues/{n}" if n else f"{LINK}/issues",
        ]
    )


def turn(kind, pr, preview=None):
    """The exact clicks for each of the three reviews. A wrong button has no effect, so name the right one."""
    files = f"{LINK}/pull/{pr}/files"
    if kind == "review":
        return [
            f"打開 {files}",
            "可以合併：Review changes → 選 `Approve` → 送出，再由你本人按合併。",
            "要修改：Review changes → 選 `Request changes` → 寫下意見。只選 Comment 不會退回。",
        ]
    look = "確認測試有對到工作單的每一條驗收。" if kind == "tests" else "確認畫面和操作符合工作單。"
    first = [f"打開預覽 {preview} （要連著 Tailscale）"] if preview else []
    return [
        *first,
        look,
        f"到 {files} ，按 Review changes → 選 `Comment`。",
        f"通過：內容只貼這一行 `/{kind}-ok`",
        "要修改：在同一個地方寫下意見，開頭不要用斜線。",
        *(["回覆後預覽會自動關閉。"] if preview else []),
    ]


def _inline(text):
    """Links and `code`, on text that is escaped piece by piece."""
    out = []
    for part in re.split(r"(https?://[^\s）)]+|`[^`]+`)", text):
        if part.startswith("http"):
            out.append(f'<a href="{escape(part)}">{escape(part)}</a>')
        elif len(part) > 2 and part.startswith("`"):
            out.append(
                '<code style="background:#f0f2f5;padding:1px 5px;border-radius:4px">'
                f"{escape(part[1:-1])}</code>"
            )
        else:
            out.append(escape(part))
    return "".join(out)


def _line(text):
    m = re.match(r"([^：:\s#]{2,6})：(.+)", text, re.S)
    return f"<b>{escape(m[1])}</b>：{_inline(m[2])}" if m else _inline(text)


def render(subject, steps, lines, n):
    """Return the plain text and the HTML of one mail."""
    link = f"{LINK}/issues/{n}" if n else f"{LINK}/issues"
    lines = [x for x in lines if x.strip()]
    text = [subject, ""]
    if steps:
        text += ["你要做的事", *[f"{i}. {s}" for i, s in enumerate(steps, 1)], "", "背景"]
    text += [*lines, "", link]
    p = '<p style="margin:0 0 10px">'
    html = [
        "<div style=\"font:15px/1.7 -apple-system,'Noto Sans TC',sans-serif;color:#1f2933;max-width:640px\">",
        f'<h2 style="font-size:18px;margin:0 0 14px">{escape(subject)}</h2>',
    ]
    if steps:
        items = "".join(f'<li style="margin:0 0 8px">{_inline(s)}</li>' for s in steps)
        html.append(
            '<div style="background:#eef6ff;border-left:4px solid #2f6fd0;padding:12px 16px;margin:0 0 18px">'
            f'<b>你要做的事</b><ol style="margin:8px 0 0;padding-left:20px">{items}</ol></div>'
        )
    html += [f"{p}{_line(x)}</p>" for x in lines]
    html.append(f'{p}<a href="{link}">在 GitHub 開啟</a></p></div>')
    return "\n".join(text), "".join(html)
