"""flowctl: maintenance on the planning host. Talks to Restate over its private sockets only."""

import argparse
import http.client
import json
import os
import socket
import sys
import time
import tomllib
from pathlib import Path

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


def show(s):
    lines = [f"{'已暫停' if s['paused'] else '派工中'}　{s['waiting'] or '可派下一張'}"]
    if s["owner"]:
        lines.append(f"工作目錄：#{s['owner']}")
    if s["preview"] or s["preview_request"]:
        lines.append(f"預覽：{s['preview'] or '排隊中'}")
    for i in s["issues"]:
        pr = f"　PR #{i['pr']}" if i["pr"] else ""
        lines.append(f"#{i['issue']}　{i['state']}　{i['reason']}{pr}")
    lines += [f"重試中：{k}　{v.get('error')}（{v['count']} 次）" for k, v in s["faults"].items()]
    if s["tick_error"]:
        lines.append("上一輪失敗：" + s["tick_error"])
    lines.append(f"最後更新：{int(time.time()) - s['last_tick']} 秒前" if s["last_tick"] else "尚未開始")
    return "\n".join(lines)


def main(argv):
    p = argparse.ArgumentParser(prog="flowctl", description="STDS 派工維護")
    sub = p.add_subparsers(dest="op", required=True)
    a = sub.add_parser("status", help="查看所有單")
    a.add_argument("--json", action="store_true")
    for name, text in (
        ("pause", "停止派新工作"), ("unpause", "恢復派工"), ("wake", "立刻看一次"), ("dump", "完整流程資料"), ("stats", "各規則觸發次數與工作目錄占用時間"),
        ("register", "向 Restate 註冊目前版本"), ("watch", "檢查輪詢是否停住"), ("doctor", "檢查所有連線"),
        ("rebuild", "流程資料遺失後，依 GitHub 粗略重建"),
    ):  # fmt: skip
        sub.add_parser(name, help=text)
    a = sub.add_parser("preview", help="預覽等走查的原型")
    a.add_argument("issue", help="單號或 stop")
    a = sub.add_parser("alert", help="直接寄信，不經過 Restate")
    a.add_argument("subject")
    args = p.parse_args(argv)
    c = tomllib.loads(Path(CONFIG).read_text())
    ingress, admin = c["restate"]["ingress"], c["restate"]["admin"]

    def call(handler, payload=None):
        return http_json(ingress, "POST", f"/Project/STDS/{handler}", payload)

    if args.op == "status":
        s = call("status")
        return json.dumps(s, ensure_ascii=False, indent=2) if args.json else show(s)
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
        row = http_json(admin, "POST", "/deployments", {"uri": uri, "force": False})
        call("control", {"op": "wake"})
        return json.dumps({"deployment": row["id"]})
    if args.op == "alert":
        direct().send_mail(f"alert-{int(time.time())}", None, args.subject, [sys.stdin.read()[:4000]])
        return "sent"
    if args.op == "watch":
        return watch(call)
    if args.op == "doctor":
        return doctor(call)
    if args.op == "rebuild":
        from flow.recover import rebuild

        order, report = rebuild(direct(), int(time.time()))
        call("control", order)
        text = report or ["沒有進行中的工作。"]
        call("control", {"op": "mail", "mail": {"key": f"rebuild-{int(time.time())}", "n": None,
             "subject": "流程已粗略重建，目前暫停", "lines": [*text, "", "確認後執行 flowctl unpause。"]}})  # fmt: skip
        return "\n".join([*text, "已暫停。確認後執行 flowctl unpause。"])


def direct():
    from flow.service import Env

    return Env(CONFIG).hub


def watch(call):
    """The wake-up chain should never stop. If it did, start it again and say so."""
    stamp = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/stds-flow"), "alerted")
    try:
        late = int(time.time()) - call("status")["last_tick"]
        why = f"輪詢已停 {late} 秒" if late > STALE else None
    except (RuntimeError, OSError) as exc:
        why = str(exc)
    if not why:
        stamp.unlink(missing_ok=True)
        return "ok"
    try:
        call("control", {"op": "wake"})
    except (RuntimeError, OSError):
        pass
    if not stamp.exists() or time.time() - stamp.stat().st_mtime > 6 * 3600:
        direct().send_mail(
            f"watch-{int(time.time())}",
            None,
            "派工流程停住",
            [why, "已嘗試重新喚醒。請執行 flowctl status。"],
        )
        stamp.touch()
    raise RuntimeError(why)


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
    check("App 不能寫程式碼", lambda: _limited(hub.gh))
    check("實作機", lambda: "安靜" if hub.call("inspect", {})["quiet"] else "有 agent 在工作")
    return "\n".join(rows)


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
