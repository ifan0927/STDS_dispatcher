"""flowctl: maintenance on the planning host. Talks to Restate over its private sockets only."""

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

from flow import mail

CONFIG = os.environ.get("STDS_CONTROL_CONFIG", "/etc/stds-flow/control.toml")
STALE = 300


class Unix(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def http_json(sock, method, path, payload=None):
    c = Unix(sock)
    try:
        if payload is None:
            c.request(method, path)
        else:
            c.request(method, path, json.dumps(payload), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read().decode()
    except OSError as exc:
        raise RuntimeError(f"Restate 無法連線：{exc}") from None
    finally:
        c.close()
    if r.status >= 300:
        raise RuntimeError(f"Restate {r.status}：{raw[:400]}")
    return json.loads(raw) if raw else None


def show(s, everything=False):
    lines = [f"{'已暫停' if s['paused'] else '派工中'}　{s['waiting'] or '可派下一張'}"]
    if s["owner"]:
        lines.append(f"工作目錄：#{s['owner']}")
    if s["preview"] or s["preview_request"]:
        lines.append(f"預覽：{s['preview'] or '排隊中'}")
    batch = None
    old = [i for i in s["issues"] if not i.get("open", True)]
    for i in s["issues"]:
        if i in old and not everything:
            continue
        if i.get("batch") != batch:
            batch = i.get("batch")
            lines.append(f"批次 #{batch}")
        pr = f"　PR #{i['pr']}" if i["pr"] else ""
        lines.append(f"#{i['issue']}　{i['state']}　{i['reason']}{pr}")
    if old and not everything:
        lines.append(f"已結束 {len({i['batch'] for i in old})} 批、{len(old)} 張，用 --all 查看")
    lines += [f"重試中：{k}　{v.get('error')}（{v['count']} 次）" for k, v in s["faults"].items()]
    lines += [f"叫醒 Claude 失敗：{k}　{v['error']}" for k, v in s.get("unroused", {}).items()]
    if s["tick_error"]:
        lines.append("上一輪失敗：" + s["tick_error"])
    if s["recovering"]:
        lines.append("重建中，請完成 flowctl rebuild")
    lines.append(f"最後成功：{int(time.time()) - s['last_ok']} 秒前" if s["last_ok"] else "尚未開始")
    return "\n".join(lines)


def main(argv):
    p = argparse.ArgumentParser(prog="flowctl", description="STDS 派工維護")
    sub = p.add_subparsers(dest="op", required=True)
    a = sub.add_parser("status", help="查看所有單")
    a.add_argument("--json", action="store_true")
    a.add_argument("--all", action="store_true", help="包含已結束的批次")
    for name, text in (
        ("pause", "停止派新工作"), ("unpause", "恢復派工"), ("wake", "立刻看一次"), ("dump", "完整流程資料"), ("stats", "各規則觸發次數與工作目錄占用時間"),
        ("discord", "發一則測試到 Discord 的警報貼文，印出它的編號"),
        ("register", "向 Restate 註冊目前版本"), ("watch", "檢查輪詢是否停住"), ("doctor", "檢查所有連線"),
        ("rebuild", "流程資料遺失後，依 GitHub 粗略重建"),
    ):  # fmt: skip
        sub.add_parser(name, help=text)
    a = sub.add_parser("preview", help="預覽等走查的原型")
    a.add_argument("issue", help="單號或 stop")
    a = sub.add_parser("alert", help="直接寄信，不經過 Restate")
    a.add_argument("subject")
    a = sub.add_parser("clear", help="清掉一項已排除的警示")
    a.add_argument("subject")
    args = p.parse_args(argv)
    c = tomllib.loads(Path(CONFIG).read_text())
    ingress, admin = c["restate"]["ingress"], c["restate"]["admin"]

    def call(handler, payload=None):
        return http_json(ingress, "POST", f"/Project/STDS/{handler}", payload)

    if args.op == "status":
        s = call("status")
        return json.dumps(s, ensure_ascii=False, indent=2) if args.json else show(s, args.all)
    if args.op in ("pause", "unpause", "wake"):
        return json.dumps(call("control", {"op": args.op}))
    if args.op == "preview":
        issue = "stop" if args.issue == "stop" else int(args.issue)
        return json.dumps(call("control", {"op": "preview", "issue": issue}))
    if args.op == "dump":
        return json.dumps(call("dump"), ensure_ascii=False, indent=2)
    if args.op == "stats":
        from flow import rules, stats

        return stats.show({**rules.project(), **call("dump")["project"]})
    if args.op == "register":
        uri = c["restate"].get("service", "http://127.0.0.1:9080")
        # The address stays the same across upgrades. Without force Restate keeps the old list of handlers.
        row = http_json(admin, "POST", "/deployments", {"uri": uri, "force": True})
        return json.dumps({"deployment": row["id"]})
    if args.op == "alert":
        return alert(call, args.subject, sys.stdin.read()[:4000])
    if args.op == "clear":
        return json.dumps(call("control", {"op": "clear-fault", "name": args.subject}))
    if args.op == "watch":
        return watch(call)
    if args.op == "discord":
        return discord()
    if args.op == "doctor":
        return doctor(call)
    if args.op == "rebuild":
        from flow.recover import rebuild

        claim = call("control", {"op": "recover"})["recovering"]
        order, report = rebuild(direct(), int(time.time()), claim)
        call("control", order)
        text = report or ["沒有進行中的工作。"]
        call("control", {"op": "mail", "mail": {"key": f"rebuild-{int(time.time())}", "n": None,
             "subject": "流程已粗略重建，目前暫停", "lines": [*text, "", "確認後執行 flowctl unpause。"]}})  # fmt: skip
        return "\n".join([*text, "已暫停。確認後執行 flowctl unpause。"])


def direct():
    from flow.service import Env

    return Env(CONFIG).hub


def notice(key, subject, lines, steps=()):
    return {
        "key": f"{key}-{int(time.time())}",
        "n": None,
        "subject": subject,
        "lines": lines,
        "steps": steps,
    }


def tell(m):
    """An alarm without Restate. Each way on its own, because either one is enough to be heard."""
    hub, failed = direct(), []
    ways = [lambda: hub.send_mail(m["key"], m["n"], m["subject"], m["lines"], m["steps"])]
    if hub.chat:
        ways.append(lambda: hub.chat.send(m))
    for way in ways:
        try:
            way()
        except Exception as exc:
            failed.append(str(exc))
    if len(failed) == len(ways):
        raise RuntimeError("；".join(failed))


def discord():
    chat = direct().chat
    if not chat:
        raise RuntimeError("control.toml 沒有 [discord]")
    _, post = chat.send(
        notice("alert", "測試：之後的警報都會接在這裡", ["看到這則就表示設定成功，不用處理。"])
    )
    if post == chat.alarm_post:
        return "已送出，接在原本的警報貼文。"
    return f'已送出，開了新的警報貼文。請把這一行填進 control.toml 的 [discord]：\nalarm_post = "{post}"'


def alert(call, subject, text):
    """For jobs outside the flow. Independent traces: status, the open batch issue, mail and Discord."""
    failed = []

    def attempt(name, action):
        try:
            action()
        except Exception as exc:
            failed.append(f"{name}：{exc}")

    attempt("狀態", lambda: call("control", {"op": "fault", "name": subject, "error": text}))
    hub = direct()

    def assign():
        from flow import spec
        from target import OWNER

        rows = [n for n, i in hub.gh.board().items() if spec.is_batch(i["body"]) and i["author"] == OWNER]
        for n in rows[:1]:
            hub.gh.assign(n, False)
            hub.gh.assign(n, True)

    attempt("指派", assign)
    m = notice("alert", subject, [text])
    attempt("信件", lambda: hub.send_mail(m["key"], None, subject, [text]))
    if hub.chat:
        attempt("Discord", lambda: hub.chat.send(m))
    if failed:
        raise RuntimeError("；".join(failed))
    return "sent"


def watch(call):
    """The wake-up chain should never stop. If it did, start it again and say so."""
    stamp = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/stds-flow"), "alerted")
    try:
        s = call("status")
        late = int(time.time()) - s["last_ok"]
        why = f"已 {late} 秒沒有成功的一輪。{s['tick_error'] or ''}" if late > STALE else None
        if s["recovering"] or not s["last_tick"]:
            why = None  # being rebuilt, or never started
    except (RuntimeError, OSError) as exc:
        why = str(exc)
    if not why:
        if stamp.exists() and late <= STALE:
            tell(notice("back-watch", mail.OVER + "派工流程有進展了", ["不用處理，流程會自己繼續。"]))
        stamp.unlink(missing_ok=True)
        if any(name.startswith("mail ") for name in s["faults"]):
            raise RuntimeError("信件寄不出去，不送心跳")  # the outside service then speaks up instead
        beat()
        return "ok"
    try:
        call("control", {"op": "wake"})
    except (RuntimeError, OSError):
        pass
    if not stamp.exists() or time.time() - stamp.stat().st_mtime > 6 * 3600:
        lines = ["已嘗試重新喚醒。", f"原因：{why}", *checks(call)]
        tell(notice("watch", "派工流程沒有進展", lines, mail.HELP["watch"]))
        stamp.touch()
    raise RuntimeError(why)


def checks(call):
    """What the owner would look up on this host next. A failed look never holds the alarm back."""
    rows = []
    for unit in ("stds-flow", "stds-restate"):
        try:
            p = subprocess.run(
                ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=15
            )
            rows.append(f"服務 {unit}：{p.stdout.strip() or '不明'}")
        except (OSError, subprocess.SubprocessError):
            rows.append(f"服務 {unit}：查不到")
    try:
        rows += [f"檢查：{x}" for x in doctor(call).splitlines()]
    except Exception as exc:
        rows.append(f"檢查：做不完，{exc}"[:200])
    return rows


def beat():
    """Tell an outside service that all is well. Its silence is the alarm when this host is gone."""
    path = Path(CONFIG).parent / "secrets/heartbeat-url"
    if not path.exists():
        return
    try:
        with urllib.request.urlopen(path.read_text().strip(), timeout=15) as r:
            r.read()
    except (OSError, ValueError) as exc:
        # The address is the only credential, so it stays out of the message.
        raise RuntimeError(f"心跳送不出去：{getattr(exc, 'code', type(exc).__name__)}") from None


def doctor(call):
    """Read-only checks, one line each."""
    hub, rows = direct(), []

    def check(name, action):
        try:
            rows.append(f"正常　{name}　{action() or ''}")
        except Exception as exc:
            rows.append(f"失敗　{name}　{exc}")

    check("Restate", lambda: "已暫停" if call("status")["paused"] else "派工中")
    check("GitHub App", lambda: hub.gh.get("")["full_name"])
    check("帳號編號", _numbers)
    check("App 不能寫程式碼", lambda: _limited(hub.gh))
    if hub.chat:
        check("Discord", hub.chat.check)
    check("實作機", lambda: "安靜" if hub.call("inspect", {})["quiet"] else "有 agent 在工作")
    return "\n".join(rows)


def _numbers():
    from target import IDS

    missing = [k for k, v in IDS.items() if not v]
    if missing:
        raise RuntimeError("environment 沒有設定編號：" + "、".join(missing))
    return "已設定"


def _limited(gh):
    gh.get("commits?per_page=1")
    granted = gh.permissions
    extra = {k: v for k, v in granted.items() if v == "write" and k != "issues"}
    if extra:
        raise RuntimeError(f"多出的寫入權限：{sorted(extra)}")
    return "只有 Issues 可寫"


def entry():
    try:
        print(main(sys.argv[1:]))
    except (RuntimeError, ValueError, KeyError, OSError) as exc:
        print("flowctl:", exc, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    entry()
