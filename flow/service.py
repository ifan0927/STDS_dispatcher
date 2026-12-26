"""The Restate deployment: one Project object, one short Impact workflow.

Restate owns ordering, retries, waiting and recovery. rules.Engine owns the decisions.
"""

import asyncio
import json
import logging
import os
import time
import tomllib
from datetime import timedelta
from pathlib import Path

import restate
from restate import (
    ObjectContext,
    ObjectSharedContext,
    RunOptions,
    TerminalError,
    VirtualObject,
    Workflow,
    WorkflowContext,
)

from flow import impact, rules, spec
from flow.chat import Discord
from flow.hub import App, Hub, rouser, smtp, ssh
from flow.mail import alarm

log = logging.getLogger("stds-flow")
KEY = "STDS"
QUIET, BUSY = 60, 2
SCORE_LIMIT = 300
# How long one attempt waits for its turn. Together with SCORE_LIMIT it stays below SHORT.
QUEUE_LIMIT = 290
# The previous scorer exits a moment after its answer arrives. Until then its socket drops the next one.
PAUSES = (0.1, 0.5, 2)
DROPPED = 1
FACTS_NEED = ("phase", "pr", "passed", "spec", "batch", "branch", "trusted_at")
REMOTE = {"start", "resume", "ready", "draft", "review", "ack", "forget", "preview_start", "preview_stop"}
SHORT = timedelta(minutes=10)

project = VirtualObject(
    "Project", inactivity_timeout=SHORT, abort_timeout=SHORT, journal_retention=timedelta(hours=1)
)
analysis = Workflow("Impact", inactivity_timeout=SHORT, abort_timeout=SHORT)
old_system = Workflow("Legacy", inactivity_timeout=SHORT, abort_timeout=SHORT)


class Env:
    """Built once per process from the control account's own files. Tests replace it."""

    interval = QUIET
    busy = BUSY
    legacy = False
    preview_url = None
    rouse = None

    def __init__(self, path):
        c = self.c = tomllib.loads(Path(path).read_text())
        folder = Path(c.get("secrets", "/etc/stds-flow/secrets"))
        mail = dict(c["mail"])
        if mail.get("user"):
            mail["password"] = (folder / "smtp-password").read_text().strip()
        call = ssh(
            c["agent"]["host"], ["-i", str(folder / "dispatch-key"), *c["agent"].get("options", [])]
        )

        def hub():
            return Hub(App(c["github"]["app_id"], folder / "app-key.pem"), call, smtp(mail))

        self.legacy = "legacy" in c["score"]
        self.preview_url = c.get("preview", {}).get("url")
        if c.get("wake", {}).get("url"):
            self.rouse = rouser(c["wake"]["url"], (folder / "wake-token").read_text().strip())
        chat = c.get("discord")
        if chat:
            chat = Discord(
                (folder / "discord-webhook").read_text().strip(), chat["user"], chat.get("alarm_post")
            )
        # Separate clients: an analysis may read while the project object writes.
        self.hub, self.reader = hub(), hub()
        self.hub.chat = chat

    async def score(self, vendor, prompt, schema):
        return await ask_model(self.c["score"][vendor], prompt, schema)


# One line per scoring service. Its socket takes a single connection and drops any other (MaxConnections=1).
_lines = {}


async def ask_model(socket, prompt, schema):
    line = _lines.setdefault(socket, asyncio.Lock())
    try:
        await asyncio.wait_for(line.acquire(), QUEUE_LIMIT)
    except TimeoutError:
        return {"bad": "排隊逾時"}
    try:
        for pause in (*PAUSES, None):
            started = time.monotonic()
            try:
                return await _ask(socket, prompt, schema)
            except ConnectionError as exc:
                # A later loss is a scorer that died at work. That one counts as an attempt.
                if pause is None or time.monotonic() - started > DROPPED:
                    return {"bad": "評分服務無法使用：" + type(exc).__name__}
            await asyncio.sleep(pause)
    finally:
        line.release()


async def _ask(socket, prompt, schema):
    async def talk():
        reader, writer = await asyncio.open_unix_connection(socket, limit=2**22)
        try:
            writer.write(json.dumps({"prompt": prompt, "schema": schema}, ensure_ascii=False).encode())
            writer.write_eof()
            await writer.drain()
            answer = await reader.read(2**21)
            if not answer:
                raise ConnectionResetError
            return json.loads(answer)
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(talk(), SCORE_LIMIT)
    except TimeoutError:
        return {"bad": "逾時"}
    except ConnectionError:
        raise
    except (OSError, ValueError) as exc:
        return {"bad": "評分服務無法使用：" + type(exc).__name__}


env: Env = None


async def step(ctx, name, action, attempts=3):
    """A durable outside step. After its last attempt the caller sees StepFailed, never a retry storm."""

    async def work():
        try:
            return await asyncio.to_thread(action)
        except Exception as exc:
            log.warning("%s: %s", name, exc)
            raise

    try:
        return await ctx.run_typed(
            name,
            work,
            RunOptions(max_attempts=attempts, initial_retry_interval=timedelta(seconds=env.busy / 2)),
        )
    except TerminalError as exc:
        raise rules.StepFailed(exc.message) from None


# Project


async def load(ctx):
    p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
    items = {}
    for key in sorted(await ctx.state_keys()):
        if key.startswith("item/"):
            # Fields added by a later version start with their defaults.
            old = await ctx.get(key, type_hint=dict)
            items[int(key[5:])] = {**rules.new_item(old["n"], old["batch"], old["order"], None), **old}
    return p, items


def save(ctx, p, items, before):
    ctx.set("project", p)
    for n, item in items.items():
        if before.get(n) != json.dumps(item, sort_keys=True):
            ctx.set(f"item/{n}", item)
    for n in before:
        if n not in items:
            ctx.clear(f"item/{n}")


async def wake(ctx, delay=0):
    """Replace the pending wake-up. An older one finds a newer number and stops."""
    number = (await ctx.get("wake", type_hint=int) or 0) + 1
    ctx.set("wake", number)
    ctx.object_send(tick, KEY, number, send_delay=timedelta(seconds=delay) if delay else None)


@project.handler()
async def tick(ctx: ObjectContext, number: int) -> None:
    """Take new facts once, advance every issue, arrange the next look. Never waits for a person."""
    if number != (await ctx.get("wake", type_hint=int) or 0):
        return
    p, items = await load(ctx)
    before = {n: json.dumps(i, sort_keys=True) for n, i in items.items()}
    old = rules.snapshot(p, items)
    now = int(await ctx.time())
    view = {
        "items": {str(n): {k: i[k] for k in FACTS_NEED} for n, i in items.items()},
        "tickets": p["tickets"],
        "batches": p["batches"],
    }

    async def fx(name, **a):
        if name == "analyse":
            a["repo_key"] = ctx.key()
            delay = timedelta(seconds=a.pop("delay")) if a["delay"] else None
            a.pop("delay", None)
            ctx.workflow_send(run, f"{a['event']['key']}-{a['attempt']}", a, send_delay=delay)
            return None
        if name == "mail":
            if a.pop("legacy", False) and env.legacy:
                ctx.workflow_send(lookup, a["key"], a)
            else:
                ctx.object_send(notice, KEY, {**a, "attempt": 0})
            return None
        if name == "rouse":
            if env.rouse:
                ctx.object_send(rouse, KEY, a)
            return None
        if name in REMOTE:
            # Work starts at most once per look. A repeat must first pass every check again.
            tries = 1 if name in ("start", "resume") else 3
            return await step(ctx, name, lambda: env.hub.remote(name.replace("_", "-"), a), tries)
        return await step(ctx, name, lambda: getattr(env.hub, name)(**a))

    delay, spin = env.interval, await ctx.get("spin", type_hint=int) or 0
    try:
        facts = await step(ctx, "facts", lambda: env.hub.facts(view, now))
        facts["preview_url"] = env.preview_url
        facts["wakes"] = bool(env.rouse)
        engine = rules.Engine(p, items, facts, fx)
        await engine.tick()
        p["tick_error"] = None
        ctx.set("board", engine.board())
        # Something moved, so the next step is probably ready. A few quick looks, then the normal pace.
        moved = rules.snapshot(p, items) != old and spin < 6
        ctx.set("spin", spin + 1 if moved else 0)
        delay = env.busy if moved else delay
        save(ctx, p, items, before)
    except (rules.StepFailed, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        # Keep the last good state. All effects so far can be repeated.
        log.exception("tick")
        p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
        p.update(last_tick=now, tick_error=f"{type(exc).__name__}: {exc}"[:300])
        ctx.set("project", p)
        ctx.set("spin", 0)
    await wake(ctx, delay)


@project.handler()
async def concluded(ctx: ObjectContext, result: dict) -> None:
    """An answer counts only for the event it was asked about."""
    item = await ctx.get(f"item/{result['n']}", type_hint=dict)
    if item and item["phase"] == "analysing" and item["event"]["key"] == result["event"]:
        ctx.set(f"item/{result['n']}", {**item, "result": result})
        ctx.set("spin", 0)
        await wake(ctx)


@project.handler()
async def notice(ctx: ObjectContext, m: dict) -> None:
    """One notice. The assignment does not wait for it.

    With Discord a request goes there and is mailed only if that failed. An alarm always goes both ways.
    """
    if env.hub.chat and not m.get("posted"):
        p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
        m = {**m, "posted": True}  # a mail that is tried again does not ring again
        try:
            key, post = await step(ctx, "discord", lambda: env.hub.chat.send(m, p["posts"]), attempts=1)
            p["posts"][key] = post
            p["faults"].pop("discord", None)
            ctx.set("project", p)
            if not alarm(m["key"]):
                return
        except rules.StepFailed as exc:
            row = p["faults"].setdefault("discord", {"since": int(await ctx.time()), "count": 0})
            row.update(count=row["count"] + 1, error=str(exc)[:300])
            ctx.set("project", p)
    try:
        await step(
            ctx,
            "mail",
            lambda: env.hub.send_mail(m["key"], m["n"], m["subject"], m["lines"], m.get("steps", ())),
            attempts=2,
        )
        p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
        if p["faults"].pop("mail " + m["key"], None):
            ctx.set("project", p)
    except rules.StepFailed as exc:
        p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
        p["faults"]["mail " + m["key"]] = {
            "since": int(await ctx.time()),
            "count": m["attempt"] + 1,
            "error": str(exc)[:300],
        }
        ctx.set("project", p)
        # Without end: after a long outage every mail still arrives. The heartbeat stays silent until then.
        again = timedelta(seconds=env.interval * 5)
        ctx.object_send(notice, KEY, {**m, "attempt": m["attempt"] + 1}, send_delay=again)


@project.handler()
async def rouse(ctx: ObjectContext, m: dict) -> None:
    """Best effort. The mail went out already. A failure is shown until the matter is settled."""
    try:
        await step(ctx, "rouse", lambda: env.rouse(m["text"]), attempts=2)
    except rules.StepFailed as exc:
        p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
        p["unroused"][m["key"]] = {"n": m["n"], "error": str(exc)[:300]}
        ctx.set("project", p)


@project.handler()
async def control(ctx: ObjectContext, order: dict) -> dict:
    """Maintenance orders from the control account: pause, unpause, preview, wake, mail."""
    p, items = await load(ctx)
    op = order.get("op")
    if op in ("pause", "unpause"):
        p["paused"] = op == "pause"
    elif op == "preview":
        n = order["issue"]
        if n in items and items[n]["phase"] == "analysing":
            raise TerminalError(f"#{n} 還在影響分析，稍等再試", status_code=400)
        if n != "stop" and (
            n not in items or items[n]["phase"] != "gate" or items[n]["gate"] != "prototype"
        ):
            raise TerminalError("只有等原型走查的單可以預覽", status_code=400)
        p["preview_request"] = n
        if n != "stop":
            items[n].update(no_preview=None, balked=0)
            ctx.set(f"item/{n}", items[n])
    elif op == "recover":
        # Claimed before anything is written on GitHub. Repeating it returns the same claim.
        busy = [n for n, i in items.items() if i["run"] or i["phase"] != "queued"]
        if busy and not p["recovering"]:
            raise TerminalError("已有進行中的流程資料，不能重建", status_code=400)
        for n in items:
            ctx.clear(f"item/{n}")
        p = {**rules.project(), "recovering": p["recovering"] or str(int(await ctx.time()))}
    elif op == "rebuild":
        if p["recovering"] != order["claim"]:
            raise TerminalError("重建識別不符，請重新執行 flowctl rebuild", status_code=400)
        for n, item in order["items"].items():
            ctx.set(f"item/{n}", item)
        p.update(paused=True, recovering=None, tickets=order["tickets"])
    elif op == "fault":
        p["faults"][order["name"]] = {
            "since": int(await ctx.time()),
            "count": 1,
            "error": order["error"][:300],
        }
    elif op == "clear-fault":
        p["faults"].pop(order["name"], None)
    elif op == "mail":
        ctx.object_send(notice, KEY, {**order["mail"], "attempt": 0})
    elif op != "wake":
        raise TerminalError("Unknown order", status_code=400)
    ctx.set("project", p)
    ctx.set("spin", 0)
    await wake(ctx)
    return {"ok": True, "paused": p["paused"], "recovering": p["recovering"]}


@project.handler(kind="shared")
async def status(ctx: ObjectSharedContext) -> dict:
    p = {**rules.project(), **(await ctx.get("project", type_hint=dict) or {})}
    board = await ctx.get("board", type_hint=dict) or {"waiting": "尚未讀取 GitHub", "issues": []}
    keys = (
        "paused",
        "recovering",
        "last_ok",
        "offline",
        "owner",
        "preview",
        "preview_request",
        "tickets",
        "faults",
        "unroused",
        "last_tick",
        "tick_error",
    )
    return {**{k: p[k] for k in keys}, **board}


@project.handler(kind="shared")
async def dump(ctx: ObjectSharedContext) -> dict:
    """Everything, for rescue work on the host."""
    p, items = await load(ctx)
    return {"project": p, "items": {str(n): i for n, i in items.items()}}


# Impact


@analysis.main()
async def run(ctx: WorkflowContext, order: dict) -> dict:
    """Score one event twice, blind, and hand the outcome back. Writes nothing on GitHub."""
    event = order["event"]
    try:
        got = await step(ctx, "material", lambda: env.reader.material(event, order["view"]))
        if got.get("stale"):
            result = {"event": event["key"], "n": event["n"], "status": "stale"}
        else:
            result = await score(ctx, event, got, order.get("sheets"))
    except rules.StepFailed as exc:
        result = {
            "event": event["key"], "n": event["n"], "status": "incomplete", "notify": True, "missing": list(impact.VENDORS),
            "own": True, "hard": ["無法備齊分析材料：" + str(exc)[:200]], "sheets": {}, "affected": known_targets(event),
            "axes": None, "total": None, "threshold": impact.DEFAULTS["threshold"], "answer": None, "commit": "",
        }  # fmt: skip
    ctx.object_send(concluded, order["repo_key"], result)
    return {"event": event["key"], "status": result["status"]}


def known_targets(event):
    targets = {n for f in event.get("findings") or [] for n in f["targets"]} | set(
        event.get("dependents") or []
    )
    return [{"issue": n, "sections": []} for n in sorted(targets - {event["n"]})]


async def model(ctx, name, vendor, prompt, schema, check):
    """At most two attempts for one model. A used-up quota is not an attempt."""
    for attempt in (1, 2):

        async def once():
            started = time.monotonic()
            answer = await env.score(vendor, prompt, schema)
            if "ok" in answer:
                try:
                    return {"ok": check(answer["ok"])}
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    answer = {"bad": f"格式或證據不符：{exc}"[:200]}
            log.info("%s %s %.0fs %s", name, vendor, time.monotonic() - started, answer)
            return answer

        answer = await ctx.run_typed(f"{name} {vendor} {attempt}", once, RunOptions(type_hint=dict))
        if "ok" in answer or answer.get("quota"):
            break
    return answer


async def score(ctx, event, got, kept=None):
    data, c = got["data"], got["settings"]
    prompt, version = impact.score_prompt(data), spec.sha([got["data"], got["settings"]])
    # A model that answered, or failed, before the other ran out of quota is not asked again.
    if not kept or kept["version"] != version:
        kept = {"version": version, "sheets": {}, "failed": []}
    sheets, failed, why = dict(kept["sheets"]), list(kept["failed"]), dict(kept.get("why") or {})
    for vendor in impact.VENDORS:
        if vendor in sheets or vendor in failed:
            continue
        answer = await model(
            ctx, "score", vendor, prompt, impact.SCORE_SCHEMA, lambda s: impact.check_sheet(s, data)
        )
        if answer.get("quota"):
            kept = {"version": version, "sheets": sheets, "failed": failed, "why": why}
            return {"event": event["key"], "n": event["n"], "status": "quota", "kept": kept}
        if "ok" in answer:
            sheets[vendor] = answer["ok"]
        else:
            failed.append(vendor)
            why[vendor] = answer.get("bad")
    return {**impact.combine(sheets, data, got["hard"], c), "why": why}


@old_system.main()
async def lookup(ctx: WorkflowContext, m: dict) -> None:
    """Add what the old system does to one mail. It never changes a score, and never reaches GitHub."""
    try:
        issue = await step(ctx, "issue", lambda: env.reader.gh.issue(m["n"]))
        prompt = impact.legacy_prompt(
            {"question": [m["subject"], *m["lines"]], "issue": issue and issue["body"]}
        )
        answer = await model(ctx, "legacy", "legacy", prompt, impact.LEGACY_SCHEMA, impact.check_legacy)
    except rules.StepFailed:
        answer = {}
    found = answer.get("ok")
    lines = found or ["沒有找到相關的處理。" if found == [] else "未查到（查詢失敗）。"]
    ctx.object_send(
        notice, KEY, {**m, "lines": [*m["lines"], "", "舊系統現況（僅供參考）：", *lines], "attempt": 0}
    )


def app(identity=None):
    return restate.app([project, analysis, old_system], identity_keys=[identity] if identity else None)


def main():
    from hypercorn.asyncio import serve
    from hypercorn.config import Config

    global env
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    env = Env(os.environ.get("STDS_CONTROL_CONFIG", "/etc/stds-flow/control.toml"))
    c = Config()
    c.bind = [env.c.get("listen", "127.0.0.1:9080")]
    identity = env.c.get("restate_identity")
    if not identity:
        raise SystemExit(
            "restate_identity is required: the endpoint must only accept our own Restate server"
        )
    asyncio.run(serve(app(identity), c))


if __name__ == "__main__":
    main()
