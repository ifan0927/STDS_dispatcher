"""A simulated GitHub, Paseo, checkout, models and mailbox in one JSON file, plus a real Restate.

The file outlives the service process, so a test can kill either side and see what really happened.
Only the outside world is simulated: flow.agent, flow.hub, flow.rules and flow.service are the real code.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from target import APP, BOT, REPO

ROOT = Path(__file__).resolve().parent
SERVER = os.environ.get("RESTATE_SERVER") or shutil.which("restate-server")
RULE = "# 租賃規則\n\nLEASE-001 設施名稱在同一份清單內不可重複。\n名稱比對不分大小寫，儲存時保留輸入的寫法。\n"


class World:
    def __init__(self, path):
        self.path = Path(path)

    @contextlib.contextmanager
    def open(self):
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            w = json.loads(self.path.read_text())
            yield w
            spare = self.path.with_suffix(".new")
            spare.write_text(json.dumps(w, ensure_ascii=False))
            os.replace(spare, self.path)

    def read(self):
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return json.loads(self.path.read_text())

    @staticmethod
    def blank():
        return {
            "serial": 1000, "issues": {}, "prs": {}, "mails": [], "log": [], "crash": None, "down": [],
            "files": {"docs/deferred.md": "| D-044 | 同名判斷 |\n", "docs/rules/leasing.md": RULE},
            "branches": {"dev": "d" * 40}, "head": "dev", "dirty": False, "pushed": True,
            "sessions": {}, "scores": {}, "asked": [],
        }  # fmt: skip


def crash(w_path, name):
    """Die right after an effect, before anyone hears about it. Once per request."""
    world = World(w_path)
    with world.open() as w:
        hit = w["crash"] == name
        if hit:
            w["crash"] = None
    if hit:
        os.kill(os.getpid(), signal.SIGKILL)


class SimGitHub:
    """The methods flow uses from github.Api, with the same results."""

    def __init__(self, world, actor):
        self.world, self.actor, self.permissions = world, actor, {"issues": "write"}

    def identity(self):
        pass

    def _down(self, name):
        if name in self.world.read()["down"]:
            raise RuntimeError(f"simulated outage: {name}")

    @staticmethod
    def _row(i):
        return {k: i[k] for k in ("number", "title", "body", "author", "state", "labels")}

    def board(self):
        self._down("board")
        return {
            int(n): self._row(i) for n, i in self.world.read()["issues"].items() if i["state"] == "open"
        }

    def issue(self, n):
        i = self.world.read()["issues"].get(str(n))
        return self._row(i) if i else None

    def native(self, n):
        return []

    def linked(self, n):
        return [int(k) for k, p in self.world.read()["prs"].items() if n in p["linked"]]

    def merged(self, n, expected=None):
        i = self.world.read()["issues"][str(n)]
        by = i.get("closed_by")
        return i["state"] == "closed" and bool(by) and expected in (None, by)

    def comments(self, n):
        return json.loads(json.dumps(self.world.read()["issues"][str(n)]["comments"]))

    def _issue_query(self, n, query):
        i = self.world.read()["issues"][str(n)]
        when = "2026-01-01T00:00:00+00:00"
        rows = [{"editedAt": e["at"], "deletedAt": None, "editor": {"login": e["by"].removesuffix("[bot]"),
                 "__typename": "Bot" if e["by"].endswith("[bot]") else "User"}} for e in i["edits"]]  # fmt: skip
        return {"number": n, "createdAt": when, "userContentEdits": {"totalCount": len(rows), "nodes": rows},
                "timelineItems": {"totalCount": 0, "nodes": []}}  # fmt: skip

    def pr(self, n):
        p = self.world.read()["prs"][str(n)]
        return {
            k: p[k]
            for k in ("number", "state", "draft", "by", "sha", "branch", "author", "body", "linked")
        }

    def reviews(self, n):
        return self.world.read()["prs"][str(n)]["reviews"]

    def checks(self, n, sha, states=("open",)):
        p = self.world.read()["prs"][str(n)]
        if p["sha"] != sha or p["state"] not in states:
            raise RuntimeError("PR closed or HEAD changed")
        return p["checks"].get(sha, {"status": "pending", "failed": [], "key": ""})

    def ready(self, n, sha):
        assert self.actor == BOT
        with self.world.open() as w:
            p = w["prs"][str(n)]
            assert p["sha"] == sha and p["checks"][sha]["status"] == "green"
            p["draft"] = False
            w["log"].append(f"ready {n}")

    def draft(self, n):
        with self.world.open() as w:
            w["prs"][str(n)]["draft"] = True
            w["log"].append(f"draft {n}")

    def assign(self, n, on):
        with self.world.open() as w:
            w["issues"][str(n)]["assigned"] = on
            w["log"].append(f"assign {n} {on}")

    def post(self, path, payload):
        _, n, kind = path.split("/")
        assert kind == "comments"
        with self.world.open() as w:
            w["serial"] += 1
            row = {
                "id": w["serial"],
                "body": payload["body"],
                "author": self.actor,
                "created": int(time.time()),
                "edited": False,
            }
            w["issues"][n]["comments"].append(row)
            w["log"].append(f"comment {n} {payload['body'].splitlines()[0]}")
        crash(self.world.path, "comment")
        return row

    def patch(self, path, payload):
        parts = path.split("/")
        with self.world.open() as w:
            if parts[1] == "comments":
                row = next(
                    c for i in w["issues"].values() for c in i["comments"] if c["id"] == int(parts[2])
                )
                assert row["author"] == self.actor
                row["body"] = payload["body"]
                return
            i = w["issues"][parts[1]]
            if "body" in payload:
                i["edits"].append({"by": self.actor, "at": stamp()})
                w["log"].append(f"edit {parts[1]}")
            i.update({k: v for k, v in payload.items() if k in ("body", "state")})

    def get(self, path):
        w = self.world.read()
        path = path.partition("?")[0]
        if path.startswith("commits/"):
            return {"sha": w["branches"]["dev"]}
        if path.startswith("pulls/"):
            p = w["prs"][path.split("/")[1]]
            return {
                "title": "PR",
                "body": p["body"],
                "state": "open" if p["state"] == "open" else "closed",
            }
        if path.startswith("contents/"):
            import base64
            from urllib.parse import unquote

            name = unquote(path.removeprefix("contents/"))
            if name in w["files"]:
                return {"content": base64.b64encode(w["files"][name].encode()).decode()}
            rows = [
                {"path": f, "name": f.rsplit("/", 1)[1]} for f in w["files"] if f.startswith(name + "/")
            ]
            if rows:
                return rows
        raise FileNotFoundError(path)

    def pages(self, path, key=None):
        return self.world.read()["prs"][path.split("/")[1]]["files"]


def stamp(at=None):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(at or time.time() + 1, UTC).isoformat()


class SimGit:
    def __init__(self, world):
        self.world = world

    def check_origin(self):
        pass

    def snapshot(self):
        w = self.world.read()
        return {"branch": w["head"], "head": w["branches"][w["head"]], "clean": not w["dirty"], "operation": False,
                "fingerprint": f"{w['head']}{w['branches'][w['head']]}{w['dirty']}", "files": ["M x"] if w["dirty"] else []}  # fmt: skip

    def remote(self, branch):
        w = self.world.read()
        return w["branches"].get(branch) if w["pushed"] or branch != w["head"] else "0" * 40

    def exists(self, branch):
        return branch in self.world.read()["branches"]

    def start(self, branch):
        with self.world.open() as w:
            assert branch not in w["branches"] and not w["dirty"]
            w["branches"][branch] = w["branches"]["dev"]
            w["head"] = branch
            return w["branches"][branch]

    def adopt(self, branch, sha):
        with self.world.open() as w:
            assert w["branches"][branch] == sha and not w["dirty"]
            w["head"] = branch
        return sha


class SimPaseo:
    def __init__(self, world):
        self.world = world

    def _agents(self):
        return {k: {"labels": s["labels"]} for k, s in self.world.read()["sessions"].items()}

    def find(self, run):
        return [
            k
            for k, s in self.world.read()["sessions"].items()
            if s["run"] == run["id"] and not s.get("reviewer")
        ]

    def quiet(self, run=None):
        return not any(s["busy"] for s in self.world.read()["sessions"].values())

    def errored(self, run):
        return bool(self.world.read()["sessions"][run["agent"]].get("error"))

    def start(self, run):
        with self.world.open() as w:
            w["serial"] += 1
            key = f"s{w['serial']}"
            w["sessions"][key] = {"run": run["id"], "issue": run["issue"], "busy": True, "labels": {}}
            w["log"].append(f"start {run['issue']}")
        crash(self.world.path, "launch")
        return key

    def send(self, run, text):
        with self.world.open() as w:
            assert not any(s["busy"] for s in w["sessions"].values())
            w["sessions"][run["agent"]].update(busy=True, error=False)
            w["log"].append(f"resume {run['issue']} {text}")
        return "sent"


class SimPreview:
    def __init__(self, world):
        self.world = world

    def preflight(self, run):
        pass

    def status(self, run):
        return "ready"

    def start(self, run):
        with self.world.open() as w:
            w["log"].append(f"preview {run['issue']}")

    def stop(self, run):
        with self.world.open() as w:
            w["log"].append("preview stopped")


def host(folder):
    """The real implementation-host program on top of the simulated tools."""
    from flow.agent import Agent, blank, remote
    from state import locked

    world = World(Path(folder, "world.json"))

    @contextlib.contextmanager
    def agent():
        with locked(Path(folder, "agent"), blank=blank) as (s, save):
            yield Agent(s, save, SimGitHub(world, BOT), SimGit(world), SimPaseo(world), SimPreview(world))

    def call(op, data):
        if "ssh" in world.read()["down"]:
            raise RuntimeError("simulated outage: ssh")
        with agent() as a:
            try:
                return json.loads(json.dumps(remote(a, op, data)))
            except (ValueError, KeyError, TypeError, OSError, AssertionError) as exc:
                raise RuntimeError(f"實作機 {op}：{exc}") from None

    return agent, call


ZERO = {"clarity": 0, "change": 0, "breadth": 0, "rework": 0}


def sheet(prompt, scores=None, **extra):
    data = json.loads(prompt.partition("\nINPUT\n")[2])
    values = {**ZERO, **(scores or {})}
    cite = extra.pop("evidence", None) or f"#{data['event']['n']}「驗收條件」"
    base = {
        "scores": {k: {"score": v, "evidence": cite if v else "diff"} for k, v in values.items()},
        "affected": [], "needs": [], "sensitive": [], "unclear": False, "answer": None, "summary": "差額摘要",
        "paths": [{"path": p, "verdict": "approved"} for p in data["sensitive_files"]],
    }  # fmt: skip
    return {**base, **extra}


class SimEnv:
    interval, busy = 1, 0.2
    legacy = True

    def __init__(self, folder):
        from flow import rules
        from flow.hub import Hub

        rules.IDLE_GRACE = 2
        rules.MERGE_GRACE = 3
        rules.QUOTA_RETRY = 2
        world = self.world = World(Path(folder, "world.json"))
        _, call = host(folder)

        def mail(subject, text, key):
            if "mail" in world.read()["down"]:
                raise RuntimeError("simulated outage: mail")
            with world.open() as w:
                w["mails"].append({"subject": subject, "text": text, "key": key})

        self.hub = Hub(SimGitHub(world, APP), call, mail)
        self.reader = Hub(SimGitHub(world, APP), call, mail)

    async def score(self, vendor, prompt, schema):
        """Scripted answers: scores[issue][vendor] is a list used in order, the last one repeats."""
        await asyncio.sleep(0.05)
        from flow import impact

        data = json.loads(prompt.partition("\nINPUT\n")[2])
        if schema is impact.LEGACY_SCHEMA:
            with self.world.open() as w:
                w["asked"].append(["legacy", vendor])
                return w["scores"].get("legacy") or {
                    "ok": {"points": [{"text": "舊系統不分大小寫", "file": "a.php", "line": 3}]}
                }
        if schema is impact.REVISE_SCHEMA:
            with self.world.open() as w:
                w["asked"].append(["revise", vendor])
                return w["scores"].get("revise") or {"ok": {"patches": []}}
        with self.world.open() as w:
            n = str(data["event"]["n"])
            w["asked"].append([n, vendor, data["event"]["type"]])
            plan = w["scores"].get(f"{n}/{data['event']['type']}") or w["scores"].get(n) or {}
            steps = plan.get(vendor) or [{}]
            now = steps.pop(0) if len(steps) > 1 else steps[0]
        if "wait" in now:
            await asyncio.sleep(now["wait"])
        if "bad" in now or "quota" in now:
            return now
        return {"ok": sheet(prompt, **{k: v for k, v in now.items() if k != "wait"})}


def serve(folder, port, identity):
    from hypercorn.asyncio import serve as run
    from hypercorn.config import Config

    from flow import service

    service.env = SimEnv(folder)
    c = Config()
    c.bind = [f"127.0.0.1:{port}"]
    asyncio.run(run(service.app(identity), c))


class Stack:
    """A real Restate server and the real service process in a private folder."""

    def __init__(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.folder = Path(tempfile.mkdtemp(prefix="flow-", dir="/tmp"))
        self.port = port
        self.world = World(self.folder / "world.json")
        self.world.path.write_text(json.dumps(World.blank()))
        self.agent, self.call = host(self.folder)
        self.server = self.app = None
        self.key = self.folder / "identity.pem"
        subprocess.run(
            ["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(self.key)],
            check=True,
            capture_output=True,
        )
        self.start_server()
        self.identity = re.search(
            rb'kid: "(publickeyv1_\w+)"', (self.folder / "server.log").read_bytes()
        )[1].decode()
        self.start_app()
        from flow.ctl import http_json

        http_json(self.sock("admin"), "POST", "/deployments", {"uri": f"http://127.0.0.1:{port}"})

    def sock(self, name):
        return str(self.folder / "r" / "n1" / f"{name}.sock")

    def start_server(self, signed=True):
        env = {
            **os.environ, "RESTATE_LISTEN_MODE": "unix", "RESTATE_NODE_NAME": "n1", "RESTATE_BASE_DIR": str(self.folder / "r"),
            "RESTATE_DEFAULT_NUM_PARTITIONS": "1", "RESTATE_ROCKSDB_TOTAL_MEMORY_SIZE": "128 MiB", "RESTATE_DISABLE_TELEMETRY": "true", "RESTATE_WORKER__INVOKER__REQUEST_IDENTITY_PRIVATE_KEY_PEM_FILE": str(self.key),
        }  # fmt: skip
        if not signed:
            del env["RESTATE_WORKER__INVOKER__REQUEST_IDENTITY_PRIVATE_KEY_PEM_FILE"]
        with open(self.folder / "server.log", "ab") as log:
            self.server = subprocess.Popen(
                [SERVER, "--no-logo"], env=env, stdout=log, stderr=log, start_new_session=True
            )
        self.until(lambda: self._healthy(), 60)

    def _healthy(self):
        from flow.ctl import http_json

        try:
            http_json(self.sock("admin"), "GET", "/health")
            return http_json(self.sock("ingress"), "GET", "/restate/health") is not None
        except (RuntimeError, FileNotFoundError):
            return False

    def start_app(self):
        code = f"import flowsim; flowsim.serve({str(self.folder)!r}, {self.port}, {self.identity!r})"
        with open(self.folder / "app.log", "ab") as log:
            self.app = subprocess.Popen(
                [sys.executable, "-B", "-c", code],
                cwd=ROOT,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )

    @staticmethod
    def kill(p):
        if p and p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        if p:
            p.wait()

    def close(self, keep=False):
        self.kill(self.app)
        self.kill(self.server)
        if not keep:
            shutil.rmtree(self.folder, ignore_errors=True)

    def request(self, handler, payload=None):
        from flow.ctl import http_json

        return http_json(self.sock("ingress"), "POST", f"/Project/STDS/{handler}", payload)

    @staticmethod
    def until(test, limit=30):
        end = time.time() + limit
        while time.time() < end:
            if test():
                return True
            time.sleep(0.1)
        raise AssertionError("timed out waiting for the expected state")


assert REPO
