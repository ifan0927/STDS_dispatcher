"""What a mail says: what happened in the title, the facts, then what to do about it."""

import re
from html import escape

from target import REPO

LINK = f"https://github.com/{REPO}"
TURNS = {
    "tests": "需要測試先審",
    "prototype": "需要原型走查",
    "review": "需要最終審查與合併",
}
# Something broke on a machine or in the flow. The rest waits for the owner's answer or is for reading.
ALARMS = {
    "offline", "fault", "refused", "stuck", "quota", "unsafe", "busy", "long", "late", "still",
    "watch", "alert", "back",
}  # fmt: skip
# What to do, for mails that have no steps of their own.
HELP = {
    "offline": [
        "在規劃機執行 `sudo flowctl doctor`，看「實作機」那一行的原因。",
        "SSH 連不上，就看實作機有沒有開機、網路通不通。",
        "SSH 正常，就在實作機執行 `paseo ls`。沒有回應就重新啟動 Paseo，流程會自己接上。",
    ],
    "fault": [
        "先等幾分鐘，系統會一直重試，恢復時會再通知。",
        "沒有恢復，就在規劃機執行 `sudo flowctl doctor`，看哪一行是「失敗」。",
        "把這則通知和 `doctor` 的結果貼到 Claude 專案討論。",
    ],
    "refused": [
        "在實作機執行 `~/.local/bin/stds-q doctor`，看哪一項不正常。",
        "把這則通知和結果貼到 Claude 專案討論。排除後會自動重試。",
    ],
    "stuck": [
        "在規劃機執行 `journalctl -u stds-flow --since '1 hour ago'`，看評分失敗的原因。",
        "把這則通知和結果貼到 Claude 專案討論。",
    ],
    "quota": ["看 Claude 和 Codex 的額度何時恢復。", "恢復後會自動重評，不用做別的事。"],
    "unsafe": [
        "在 Paseo 打開這張單的 agent，請它提交並推送留下的內容。",
        "清理後會自動繼續，不用再通知系統。",
    ],
    "late": ["在 Paseo 打開這張單的 agent，請它完成回報。", "回報並分析完成後會自動繼續。"],
    "still": [
        "看「停派原因」。寫「已暫停派工」就在規劃機執行 `sudo flowctl unpause`。",
        "有單在等 CI，就打開它的 PR，看檢查是不是卡住了。",
        "看不出原因，就把這則通知貼到 Claude 專案討論。",
    ],
    "watch": [
        "在規劃機執行 `sudo flowctl status`，看停在哪裡。",
        "執行 `journalctl -u stds-flow --since '1 hour ago'`，把兩個結果貼到 Claude 專案討論。",
    ],
    "batch": ["打開批次單，照下面的原因修正。", "改好後一分鐘內會自動重讀。"],
    "invalid": ["打開工作單，修正相依段的寫法。", "改好後一分鐘內會自動重讀。"],
}
OVER = "已恢復："


def alarm(key):
    return key.partition("-")[0] in ALARMS


def ask(url, choice=False, wakes=False):
    return [
        "等 Claude 準備好建議再決定，不用貼這則通知。批次單的「目前狀態」寫著叫醒失敗時才要貼到 Claude 專案討論。"
        if wakes
        else "把這則通知貼到 Claude 專案討論。",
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


def short(url):
    """A short name for an address of the target repo. Others are shown in full."""
    m = re.fullmatch(re.escape(LINK) + r"/(issues|pull)/(\d+)(/files)?(#issuecomment-\d+)?", url)
    if not m:
        return url
    return f"#{m[2]} 的留言" if m[4] else f"PR #{m[2]}" if m[1] == "pull" else f"#{m[2]}"


def linked(text):
    """The same short names for a chat."""
    return re.sub(
        re.escape(LINK) + r"/[\w/#-]+", lambda m: f"[{short(m[0])}]({m[0]})", text, flags=re.ASCII
    )


def _inline(text):
    """Links and `code`, on text that is escaped piece by piece."""
    out = []
    for part in re.split(r"(https?://[^\s）)]+|`[^`]+`)", text):
        if part.startswith("http"):
            out.append(f'<a href="{escape(part)}">{escape(short(part))}</a>')
        elif len(part) > 2 and part.startswith("`"):
            out.append(
                '<code style="background:#eceff3;padding:1px 6px;border-radius:4px;font-size:14px">'
                f"{escape(part[1:-1])}</code>"
            )
        else:
            out.append(escape(part))
    return "".join(out)


def fact(line):
    """("原因", "...") for a line that starts with a short name, or None for a plain sentence."""
    m = re.fullmatch(r"([^：:，。「`#][^：:，。`]{0,19})：(.+)", line, re.S)
    return (m[1], m[2]) if m else None


def buttons(steps, n):
    """The addresses in the steps, and the issue itself."""
    out = {}
    for url in re.findall(r"https?://[^\s）)]+", "\n".join(steps)):
        if url.startswith(LINK):
            out.setdefault(url, "看留言" if "#issuecomment" in url else "打開 PR")
        else:
            out.setdefault(url, "打開預覽")
    out.setdefault(f"{LINK}/issues/{n}" if n else f"{LINK}/issues", f"打開 #{n}" if n else "看所有工作單")
    return [(name, url) for url, name in out.items()]


def render(subject, steps, lines, n, alert=False):
    """Return the plain text and the HTML of one mail."""
    lines = [x for x in lines if x.strip()]
    links = buttons(steps, n)
    text = [subject, ""]
    if steps:
        text += ["你要做的事", *[f"{i}. {s}" for i, s in enumerate(steps, 1)], "", "背景"]
    text += [*lines, "", links[-1][1]]

    color, tint = ("#b42318", "#fff4f2") if alert else ("#1f4fbf", "#f1f5ff")
    if subject.startswith(OVER):
        color = "#1a7f4b"
    label, colon, title = subject.partition("：")
    if not colon:
        label, title = "STDS 警報" if alert else "STDS 流程", subject
    cell = "padding:8px 0;border-bottom:1px solid #e6e9ee;vertical-align:top"
    html = [
        "<div style=\"font:16px/1.6 -apple-system,'PingFang TC','Noto Sans TC',sans-serif;"
        'color:#1c2430;background:#ffffff;max-width:600px">'
        f'<div style="background:{color};color:#ffffff;padding:14px 20px">'
        f'<div style="font-size:14px">{escape(label)}</div>'
        f'<div style="font-size:20px;font-weight:700;line-height:1.35">{escape(title)}</div></div>'
        '<div style="padding:16px 20px 20px">'
    ]
    if steps:
        items = "".join(f'<li style="margin:0 0 6px">{_inline(s)}</li>' for s in steps)
        html.append(
            f'<div style="background:{tint};padding:14px 18px;margin:0 0 16px;border-radius:6px">'
            f'<b style="color:{color}">你要做的事</b>'
            f'<ol style="margin:8px 0 0;padding-left:22px">{items}</ol></div>'
        )
    html += [f'<p style="margin:0 0 10px">{_inline(x)}</p>' for x in lines if not fact(x)]
    rows = "".join(
        f'<tr><td style="{cell};padding-right:12px;color:#5b6675;width:28%">{escape(name)}</td>'
        f'<td style="{cell}">{_inline(value)}</td></tr>'
        for name, value in filter(None, map(fact, lines))
    )
    if rows:
        html.append(
            f'<table role="presentation" style="border-collapse:collapse;width:100%;font-size:15px">{rows}</table>'
        )
    html.append('<div style="margin:18px 0 0">')
    for i, (name, url) in enumerate(links):
        fill = f"background:{color};color:#ffffff" if i == 0 else f"background:#ffffff;color:{color}"
        html.append(
            f'<a href="{escape(url)}" style="display:inline-block;{fill};border:1px solid {color};'
            f'padding:9px 16px;margin:0 8px 8px 0;border-radius:6px;text-decoration:none">{escape(name)}</a>'
        )
    html.append("</div></div></div>")
    return "\n".join(text), "".join(html)
