"""Discord through one webhook of a forum channel: one post per issue, and one post for all alarms.

A mention makes the phone ring, a message without one only stays there to be read. Discord offers no way
to recognise a repeated request, so a message is sent once and never again. If the answer gets lost the
caller mails it, which may show it twice but never loses it.
"""

import json
import urllib.error
import urllib.request

from flow import mail

ALARM = "alarm"
QUIET = {"weekly", "back", "rebuild"}  # to be read some time, not now


def cut(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def place(m):
    """Which post a notice belongs to, and what a new one is called."""
    if mail.alarm(m["key"]):
        return ALARM, "警報"
    if m["n"]:
        return str(m["n"]), f"#{m['n']} {m.get('title') or ''}".strip()
    return "other", "其他通知"


def message(m, user):
    alert = mail.alarm(m["key"])
    ring = m["key"].partition("-")[0] not in QUIET
    steps, lines = m.get("steps", ()), [x for x in m["lines"] if x.strip()]
    fields = []
    if steps:
        fields.append(("你要做的事", "\n".join(f"{i}. {mail.linked(s)}" for i, s in enumerate(steps, 1))))
    fields += [(name, mail.linked(value)) for name, value in filter(None, map(mail.fact, lines))]
    links = " · ".join(f"[{name}]({url})" for name, url in mail.buttons(steps, m["n"]))
    # Discord refuses the whole message above 6000 characters or 25 fields.
    room, shown = 3500, []
    for name, value in fields[:20]:
        value = cut(value, min(1000, room))
        room -= len(value) + len(name)
        shown.append({"name": cut(name, 200), "value": value})
        if room < 50:
            break
    text = cut("\n".join(mail.linked(x) for x in lines if not mail.fact(x)), 1500)
    over = m["subject"].startswith(mail.OVER)
    return {
        "content": (f"<@{user}> " if ring else "") + cut(m["subject"], 1500),
        "allowed_mentions": {"users": [user]} if ring else {"parse": []},
        "embeds": [
            {
                "color": 0x1A7F4B if over else 0xB42318 if alert else 0x1F4FBF,
                "description": f"{text}\n{links}".strip(),
                "fields": shown,
            }
        ],
    }


class Discord:
    def __init__(self, url, user, alarm_post=None):
        self.url, self.user, self.alarm_post = url, str(user), alarm_post

    def send(self, m, posts=None):
        """Continue the known post, or open one. Returns where it went, so the next message finds it."""
        key, name = place(m)
        known = (posts or {}).get(key) or (self.alarm_post if key == ALARM else None)
        body = message(m, self.user)
        row = self._call("POST", f"?wait=true&thread_id={known}", body) if known else None
        if row is None:  # never opened, or deleted by hand
            row = self._call("POST", "?wait=true", {**body, "thread_name": cut(name, 100)})
        if row is None:
            raise RuntimeError("Discord 找不到這個 webhook")
        return [key, row["channel_id"]]

    def check(self):
        row = self._call("GET", "")
        if row is None:
            raise RuntimeError("Discord 找不到這個 webhook")
        return row.get("name")

    def _call(self, method, query, body=None):
        try:
            request = urllib.request.Request(
                self.url + query,
                data=None if body is None else json.dumps(body).encode(),
                method=method,
                headers={"Content-Type": "application/json", "User-Agent": "stds-flow"},
            )
            with urllib.request.urlopen(request, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            reason = exc.code
        except (OSError, ValueError) as exc:
            reason = type(exc).__name__
        # The address is the credential, so it stays out of the message.
        raise RuntimeError(f"Discord 沒有收下：{reason}")
