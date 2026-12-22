#!/usr/bin/env python3
"""STDS dispatcher CLI. No independent scheduler is needed besides the timer."""

import argparse
import json
import os
import re
import shutil
import sys
import time
import tomllib
from pathlib import Path

from checkout import Checkout
from dispatcher import Dispatcher, require
from github import GitHub
from paseo import Paseo
from preview import Preview
from state import locked

ROOT = Path.home()
CONFIG = ROOT / ".config/stds-dispatcher/config.toml"
DEFAULT = {
    "repo": str(ROOT / "STDS"),
    "state": str(ROOT / ".local/state/stds-dispatcher"),
    "command": str(ROOT / ".local/bin/Q"),
    "provider": "claude/claude-opus-5-5",
    "thinking": "high",
    "mode": "bypassPermissions",
    "allowlist": [],
    "ci_timeout": 1800,
    "preview_timeout": 180,
    "idle_grace": 60,
    "paseo_timeout": 30,
}
BIN = {
    "gh": "gh",
    "git": "git",
    "paseo": "paseo",
    "systemctl": "systemctl",
    "systemd_run": "systemd-run",
    "make": "make",
}


def config():
    c = dict(DEFAULT)
    for name, exe in BIN.items():
        c[name] = shutil.which(exe) or "/usr/bin/" + exe
    if CONFIG.exists():
        incoming = tomllib.loads(CONFIG.read_text())
        require(incoming.keys() <= c.keys(), "Unknown dispatcher config key")
        c.update(incoming)
    for name in (*BIN, "repo", "command", "state"):
        require(isinstance(c[name], str) and os.path.isabs(c[name]), "Expected absolute path: " + name)
    require(
        not Path(c["state"]).resolve().is_relative_to(Path(c["repo"]).resolve()),
        "Keep dispatcher state outside the checkout",
    )
    require(
        isinstance(c["allowlist"], list) and all(type(n) is int and n > 0 for n in c["allowlist"]),
        "allowlist must contain positive integers",
    )
    for k in ("ci_timeout", "preview_timeout", "idle_grace", "paseo_timeout"):
        require(type(c[k]) is int and c[k] > 0, "Expected positive seconds: " + k)
    return c


def cli():
    parser = argparse.ArgumentParser(prog="Q", description="STDS 單一 checkout 派工")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("tick", "pause", "unpause", "status", "doctor"):
        sub.add_parser(name)
    for name in ("adopt", "drop", "preview", "fail", "checkpoint", "pr", "probe", "ask"):
        p = sub.add_parser(
            name,
            description=(
                "JSON 須包含 issue (整數), run (16 hex), revision (完整 HEAD), kind "
                "(decision/split/blocked), question, evidence, impact, suggested，文字各 1–1600 字。"
                if name == "ask"
                else None
            ),
        )
        if name == "probe":
            p.add_argument("issue", type=int)
        elif name != "ask":
            p.add_argument("run", help="run ID" + (" 或 stop" if name == "preview" else ""))
        if name in ("fail", "ask"):
            p.add_argument("--file", "-f", help="讀取 UTF-8 檔，省略時使用 stdin")
        if name == "checkpoint":
            p.add_argument("gate", choices=("tests", "prototype"))
        if name in ("checkpoint", "pr"):
            p.add_argument("pr", type=int)
    return parser.parse_args()


def body(args):
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            data = f.read(65537)
    else:
        require(not sys.stdin.isatty(), "Use --file or pipe input. See Q ask --help.")
        data = sys.stdin.read(65537)
    require(0 < len(data) <= 65536, "Empty or oversized input")
    return data


def status(s):
    fields = (
        "id",
        "issue",
        "phase",
        "branch",
        "agent",
        "sha",
        "pr",
        "gate",
        "ticket",
        "pending",
        "blocking",
        "error",
        "reason",
        "repairs",
        "observed_prs",
        "intent",
    )
    return {
        **{
            k: s.get(k)
            for k in ("paused", "halt", "orphaned", "owner", "request", "preview", "preview_result")
        },
        "runs": [
            {k: r[k] for k in fields if k in r}
            for r in s["runs"].values()
            if r["phase"] not in ("done", "dropped")
        ],
    }


def run(args):
    c = config()
    cmd = args.action
    if cmd not in ("status", "probe", "doctor"):
        require(CONFIG.is_file(), "Install dispatcher config before changing state")
    if hasattr(args, "run") and not (cmd == "preview" and args.run == "stop"):
        require(re.fullmatch("[a-f0-9]{16}", args.run), "Invalid run ID")
    raw = body(args) if cmd in ("ask", "fail") else None
    with locked(c["state"], readonly=cmd in ("status", "probe", "doctor")) as (s, save):
        if cmd == "status":
            result = status(s)
            # List ready issues when connected. Local status always remains available.
            if CONFIG.is_file():
                try:
                    rows = GitHub(c).board()
                    result["ready"] = sorted(n for n, i in rows.items() if "ready" in i["labels"])
                except (RuntimeError, OSError, ValueError):
                    result["ready"] = "GitHub unavailable"
            return result
        if cmd in ("pause", "unpause"):
            require(cmd == "pause" or not s["halt"], "Resolve halted runs with adopt/drop first")
            s["paused"] = cmd == "pause"
            save()
            return {"paused": s["paused"]}
        gh, git, agents, pv = GitHub(c), Checkout(c), Paseo(c), Preview(c)
        d = Dispatcher(s, save, gh, git, agents, pv, c)
        if cmd == "doctor":
            from board import LABELS

            gh.identity()
            git.check_origin()
            snap = git.snapshot()
            result = {
                "bot": True,
                "origin": True,
                "local_clean": snap["clean"] and not snap["operation"],
                "dev_rules": gh.exists("docs/agents/coordinator.md"),
                "missing_labels": sorted(LABELS - gh.label_names()),
                "quiet": agents.quiet(),
                "allowlist": c["allowlist"],
                "paused": s["paused"],
            }
            require(
                all(result[k] for k in ("local_clean", "dev_rules", "quiet"))
                and not result["missing_labels"],
                json.dumps(result, ensure_ascii=False),
            )
            return result
        if cmd == "probe":
            require(args.issue > 0, "Invalid issue")
            return d.probe(args.issue)
        if cmd == "tick":
            d.tick()
        elif cmd == "preview":
            gh.identity()
            d.preview_request(args.run)
            if args.run != "stop":
                d.tick()
        elif cmd in ("adopt", "drop"):
            d.rescue(args.run, cmd == "adopt")
        elif cmd == "ask":
            data = json.loads(raw)
            require(isinstance(data, dict) and isinstance(data.get("run"), str), "See Q ask --help")
            return d.report(data["run"], cmd, data=data)
        elif cmd == "fail":
            return d.report(args.run, cmd, reason=raw)
        elif cmd in ("checkpoint", "pr"):
            return d.report(args.run, cmd, pr=args.pr, gate=getattr(args, "gate", None))
        result = status(s)
        if cmd == "tick":
            # Journald never needs private reasons, prompt data or changed file names.
            for row in result["runs"]:
                row.pop("reason", None)
        return result


def wait_preview(key):
    # Don't hold the checkout lock while the dev server boots. Allow timer
    # ticks, Ctrl-C, operator stop, and automatic stop by owner review.
    c = config()
    pv = Preview(c)
    until = time.monotonic() + c["preview_timeout"]
    while True:
        with locked(c["state"]) as (s, save):
            item = s.get("preview")
            if not item or item["id"] != key:
                return {"preview": None, "reason": s.get("preview_result")}
            run = s["runs"][key]
            status_now = pv.status(run)
            if status_now == "ready":
                item["status"] = "ready"
                save()
                return {"preview": item, "url": "http://localhost:4200", "sha": run["sha"]}
            if status_now in ("failed", "stopped") or time.monotonic() >= until:
                gh = GitHub(c)
                gh.identity()
                Dispatcher(s, save, gh, Checkout(c), Paseo(c), pv, c).stop_preview(
                    "startup failed or timed out"
                )
                raise RuntimeError("Preview startup failed or timed out")
        time.sleep(2)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        args = cli()
        result = run(args)
        if (
            args.action == "preview"
            and args.run != "stop"
            and result.get("preview")
            and result["preview"]["id"] == args.run
        ):
            result = wait_preview(args.run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        print("Q:", str(exc), file=sys.stderr)
        sys.exit(1)
