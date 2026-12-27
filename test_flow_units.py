"""Formats, impact rules, the implementation host and the model runner without Restate."""

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import flowsim
from flow import agent as host
from flow import impact, rules, service, spec, stats
from flow.hub import App, edited_only_by, neutral, public, reply
from target import APP, BOT, OWNER

BODY = (
    "## 目標\n\nx\n\n## 參考\n\n舊\n\n## 相依\n\nDepends-on: #99 merged\n\n說明。\n\n## 等級\n\nhard。\n"
)


class Formats(unittest.TestCase):
    def test_batch(self):
        text = "<!-- stds:batch v=2 count=3 -->\n1. #98\n2. #100\n3. #127\n"
        self.assertEqual(spec.batch(text), [98, 100, 127])
        for bad in (text.replace("3 -->", "4 -->"), text.replace("v=2", "v=1"), text.replace("#127", "#98"),
                    text + "4. 之後再說\n", text.replace("2. #100", "2. #100 #5")):  # fmt: skip
            with self.assertRaises(ValueError):
                spec.batch(bad)

    def test_holds_do_not_change_the_approved_text(self):
        d = spec.digest("t", BODY)
        one = spec.add_hold(BODY, "H99-a-100", 99, "12ab34cd56")
        two = spec.add_hold(one, "H98-b-100", 98, "98ab34cd56")
        self.assertEqual(spec.add_hold(two, "H99-a-100", 99, "12ab34cd56"), two)
        self.assertEqual(spec.digest("t", two), d)
        self.assertEqual([h["key"] for h in spec.holds(spec.drop_hold(two, "H99-a-100"))], ["H98-b-100"])
        self.assertNotEqual(spec.digest("t", BODY.replace("#99 merged", "#98 merged")), d)
        self.assertNotEqual(spec.digest("t2", BODY), d)
        with self.assertRaises(ValueError):
            spec.add_hold(one, "H99-a-100", 98, "12ab34cd56")

    def test_malformed_hold_still_holds_and_counts_as_text(self):
        for line in ("Hold: H1 ref=#1", "- hold: x", "Hold H9", "HOLD：等一下"):
            body = BODY.replace("說明。", line)
            self.assertEqual(spec.holds(body), [{"key": None, "source": None, "ticket": None}])
            self.assertNotEqual(spec.digest("t", body), spec.digest("t", BODY.replace("說明。\n", "")))
        self.assertEqual(spec.holds(BODY.replace("說明。", "```\nHold: x\n```")), [])

    def test_decisions_need_the_owner_the_question_and_the_named_key(self):
        q = spec.question("12ab34cd56", 99, "標題", ["問題"], ["K1", "K2"])
        c = {"id": 5, "created": 10, "edited": False, "author": APP, "body": q}

        def said(release="K1", author=OWNER, edited=False, at=11, text="好", ticket="12ab34cd56"):
            body = f"<!-- stds:decision ticket={ticket} result=continue release={release} -->\n{text}"
            return spec.decisions(
                [c, {"id": 6, "created": at, "edited": edited, "author": author, "body": body}],
                "12ab34cd56",
                OWNER,
                APP,
            )

        self.assertEqual(said(), [{"id": 6, "result": "continue", "release": ["K1"], "text": "好"}])
        self.assertEqual(said(release="K9")[0]["release"], [])
        for no in (
            said(author=APP),
            said(author=BOT),
            said(edited=True),
            said(at=9),
            said(text=" "),
            said(ticket="0" * 10),
        ):
            self.assertEqual(no, [])
        # A question that is not the App's own is no question.
        self.assertEqual(spec.decisions([{**c, "author": "someone"}], "12ab34cd56", OWNER, APP), [])

    def test_batch_comment_round_trip(self):
        old = ["a\nb", "c", "d"]
        for n in (1, 2, 3):
            self.assertEqual(spec.item_entries(spec.item_comment(9, old[:n])), old[:n])

    def test_public_text(self):
        self.assertIn("略過", public("password: hunter2hunter2"))
        self.assertNotIn("@someone", neutral("@someone <!-- stds:decision"))
        self.assertNotIn("<!--", neutral("@someone <!-- stds:decision"))


def material(**event):
    event = {"key": "a" * 16, "n": 99, "type": "pr", "findings": [], **event}
    row = {"title": "t", "body": BODY, "closed": False, "started": False}
    return {
        "event": event, "issues": {"100": row, "98": {**row, "started": True}}, "commit": "c" * 40, "truncated": False,
        "files": [{"path": "backend/a.go", "patch": "+x"}], "docs": {"docs/rules/leasing.md": flowsim.RULE}, "sensitive_files": [],
        "approved": {"issue": 99, "title": "t", "body": BODY, "decisions": []},
    }  # fmt: skip


def answer(data, **more):
    return flowsim.sheet("\nINPUT\n" + json.dumps(data), **more)


class Impact(unittest.TestCase):
    c = impact.settings(None)

    def score(self, a=None, b=None, hard=(), **event):
        data = material(**event)
        sheets = {
            v: impact.check_sheet(answer(data, **(x or {})), data)
            for v, x in (("claude", a), ("codex", b))
        }
        return impact.combine(sheets, data, list(hard), self.c), data

    def test_axis_maximum_and_threshold(self):
        r, _ = self.score(
            {"scores": {"clarity": 2, "change": 1}}, {"scores": {"clarity": 1, "breadth": 1}}
        )
        self.assertEqual((r["axes"], r["total"], r["notify"]), ([2, 1, 1, 0], 4, True))
        r, _ = self.score({"scores": {"clarity": 1}}, {"scores": {"change": 2}})
        self.assertEqual((r["total"], r["notify"]), (3, False))
        self.assertTrue(self.score({"scores": {"rework": 3}})[0]["notify"])
        self.assertFalse(self.score()[0]["notify"])

    def test_hard_rules_win_over_a_zero_score(self):
        for extra in (
            {"needs": [{"kind": "add-issue", "evidence": "#100「目標」"}]},
            {"sensitive": [{"kind": "permission", "evidence": "backend/a.go"}]},
            {"affected": [{"issue": 98, "sections": ["參考"], "reason": "x"}]},
            {"affected": [{"issue": 555, "sections": ["參考"], "reason": "x"}]},
            {"affected": [{"issue": 100, "sections": ["驗收條件"], "reason": "x"}]},
            {"unclear": True},
        ):
            r, _ = self.score(None, extra)
            self.assertEqual((r["total"], r["notify"]), (0, True), extra)

    def test_program_rules(self):
        def rules_for(**event):
            return impact.program_rules({"n": 99, "type": "pr", **event}, material()["issues"])

        found = {"ref": "x", "targets": [100], "sections": ["驗收條件"], "kind": "decision"}
        self.assertEqual(rules_for(), [])
        self.assertEqual(rules_for(findings=[found]), ["發現要改 #100 的驗收條件"])
        # #98 is under way and says itself that it waits for #99.
        ready = {**found, "sections": [], "targets": [98], "kind": "change"}
        self.assertEqual(rules_for(findings=[ready]), [])
        self.assertTrue(rules_for(findings=[{**ready, "kind": "decision"}]))
        self.assertTrue(rules_for(findings=[{**ready, "sections": ["驗收條件"]}]))
        self.assertTrue(rules_for(n=97, findings=[ready]))

    def test_r04_data_operations_are_found_and_must_be_judged(self):
        def operations(up):
            text = "@@ -0,0 +1 @@\n+-- +goose Up\n" + up + "\n+-- +goose Down\n+DROP TABLE a;"
            return impact.operations([{"path": "backend/migrations/1_a.sql", "patch": text}])

        self.assertEqual(operations("+CREATE TABLE a (id int); -- drop table x"), {})
        for up in (
            "+DELETE FROM b;",
            "+DELETE\n+  FROM b;",
            "+drop\n+table b;",
            "+UPDATE b\n+SET c = 1;",
            "+UPDATE b AS x SET c = 1;",
        ):
            self.assertEqual(len(operations(up)), 1, up)
        data = material()
        place = next(iter(operations("+DELETE FROM b;")))
        data["sensitive_files"] = [place]
        for verdict, stops in (("approved", False), ("extra", True)):
            answer_ = answer(data, paths=[{"path": place, "verdict": verdict}])
            sheets = {v: impact.check_sheet(answer_, data) for v in impact.VENDORS}
            r = impact.combine(sheets, data, [], self.c)
            self.assertEqual((r["notify"], r["own"]), (stops, stops))

    def test_s13_two_verdicts_for_one_file_are_no_verdict(self):
        data = material()
        data["sensitive_files"] = ["p.go"]
        both = [{"path": "p.go", "verdict": v} for v in ("extra", "approved")]
        with self.assertRaises(ValueError):
            impact.check_sheet(answer(data, paths=both), data)

    def test_r11_nothing_that_looks_secret_is_published(self):
        text = "\n".join(public(x) for x in ["結論", "硬規則  password=placeholder123", "@someone"])
        self.assertNotIn("placeholder123", text)
        self.assertIn("結論", text)
        ops = impact.operations(
            [{"path": "migrations/1.sql", "patch": "+DELETE FROM t WHERE k='placeholder123';"}]
        )
        self.assertNotIn("placeholder123", json.dumps(ops))

    def test_sheets_without_real_evidence_are_rejected(self):
        data = material()
        data["sensitive_files"] = ["backend/migrations/1.sql"]
        good = answer(data, scores={"clarity": 1})
        impact.check_sheet(good, data)
        for change in (
            {"scores": {**good["scores"], "clarity": {"score": 4, "evidence": "#99"}}},
            {"scores": {**good["scores"], "clarity": {"score": 1, "evidence": "感覺"}}},
            {"scores": {**good["scores"], "clarity": {"score": 1, "evidence": "#777"}}},
            {"paths": []},
            {"summary": "<!-- stds:decision -->"},
            {"extra": 1},
        ):
            with self.assertRaises((ValueError, KeyError)):
                impact.check_sheet({**good, **change}, data)

    def test_a_file_named_in_the_question_is_evidence(self):
        named = "backend/internal/usecase/refused_test.go"
        ask = {
            "question": f"可以改嗎？見 AGENTS.md。{named}：斷言",
            "evidence": f"{named}:21：`got.keys != 0`",
        }
        data = {**material(type="ask", ask=ask), "files": []}

        def cite(text):
            cell = {"score": 1, "evidence": text}
            return impact.check_sheet(answer(data, scores={"clarity": 1}) | {
                "scores": {**answer(data)["scores"], "clarity": cell}}, data)  # fmt: skip

        for text in (f"{named} 斷言不留鍵", "AGENTS.md 要求先停下"):
            self.assertEqual(cite(text)["scores"]["clarity"][1], text)
        for text in ("backend/internal/usecase/other_test.go 斷言", "README.md 沒有寫", "got.keys 不同"):
            with self.assertRaises(ValueError):
                cite(text)

    def test_answers_need_the_same_verbatim_clause(self):
        clause = {"path": "docs/rules/leasing.md", "quote": "名稱比對不分大小寫"}
        ask = {"type": "ask", "ask": {}}
        self.assertEqual(self.score({"answer": clause}, {"answer": clause}, **ask)[0]["answer"], clause)
        for other in (
            None,
            {**clause, "quote": "名稱比對要分大小寫"},
            {**clause, "path": "docs/adr/1.md"},
        ):
            self.assertIsNone(self.score({"answer": clause}, {"answer": other}, **ask)[0]["answer"])

    def test_settings_come_from_the_repository_and_fail_closed(self):
        self.assertEqual(impact.settings("threshold = 6")["threshold"], 6)
        for bad in (
            "threshold = 0",
            "treshold = 4",
            'threshold = "4"',
        ):
            with self.assertRaises(ValueError):
                impact.settings(bad)

    def test_strict_schemas(self):
        def walk(s):
            if s.get("type") == "object":
                self.assertEqual(
                    (s["additionalProperties"], set(s["required"])), (False, set(s["properties"]))
                )
            for x in [
                *s.get("properties", {}).values(),
                *s.get("anyOf", []),
                *([s["items"]] if "items" in s else []),
            ]:
                walk(x)

        walk(impact.SCORE_SCHEMA)
        walk(impact.LEGACY_SCHEMA)


class Host(unittest.TestCase):
    """The implementation host with a simulated repository and sessions."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.w = flowsim.World(Path(folder.name, "world.json"))
        self.w.path.write_text(json.dumps(flowsim.World.blank()))
        self.agent, self.call = flowsim.host(folder.name)
        self.key = "a" * 16

    def start(self):
        return self.call("start", {"issue": 99, "run": self.key, "required": None, "until": 9e9})

    def idle(self):
        with self.w.open() as w:
            for s in w["sessions"].values():
                s["busy"] = False

    def test_start_is_repeatable_and_exclusive(self):
        first = self.start()
        self.assertEqual(self.start(), first)
        self.assertEqual(self.w.read()["log"].count("start 99"), 1)
        self.assertIn(
            "refused", self.call("start", {"issue": 100, "run": "b" * 16, "required": None, "until": 9e9})
        )
        with self.assertRaises(RuntimeError):
            self.call("start", {"issue": 100, "run": self.key, "required": None, "until": 9e9})

    def test_only_fixed_operations_and_fields(self):
        for op, data in (
            ("shell", {}),
            ("start", {"issue": 99}),
            ("ack", {"id": "x", "more": 1}),
            ("report", {}),
            ("run", {"key": "x"}),
        ):
            with self.assertRaises(RuntimeError):
                self.call(op, data)
        self.start()
        self.idle()
        for bad in ({"kind": "say anything"}, {"kind": "ci", "pr": 1, "jobs": "x`rm`"}, {"kind": "decision", "comment": "1; ls"},
                    {"kind": "missing", "text": "hi"}):  # fmt: skip
            with self.assertRaises(RuntimeError):
                self.call("resume", {"run": self.key, "turn": 2, "until": 9e9, **bad})
        self.assertFalse([x for x in self.w.read()["log"] if "resume" in x])

    def test_resume_happens_once_per_turn(self):
        self.start()
        self.assertIn(
            "refused", self.call("resume", {"run": self.key, "turn": 2, "kind": "missing", "until": 9e9})
        )
        self.idle()
        for _ in range(2):
            self.assertEqual(
                self.call("resume", {"run": self.key, "turn": 2, "kind": "missing", "until": 9e9}),
                {"turn": 2},
            )
        self.assertEqual(len([x for x in self.w.read()["log"] if "resume" in x]), 1)
        with self.assertRaises(RuntimeError):
            self.call("resume", {"run": self.key, "turn": 4, "kind": "missing", "until": 9e9})

    def test_interrupted_message_is_never_repeated(self):
        self.start()
        self.idle()
        with self.agent() as a:
            a.s["runs"][self.key].update(phase="sending", turn=2)
            a.save()
        self.assertIn(
            "unsure", self.call("resume", {"run": self.key, "turn": 2, "kind": "missing", "until": 9e9})
        )

    def test_findings_are_required(self):
        for bad in (None, {}, [{"ref": "x"}], [{"ref": "x", "targets": ["100"], "sections": [], "kind": "note"}],
                    [{"ref": "token ghp_" + "a" * 20, "targets": [], "sections": [], "kind": "note"}]):  # fmt: skip
            with self.assertRaises(ValueError):
                host.findings(bad)
        self.assertEqual(host.findings([]), [])

    def test_a_review_must_belong_to_this_run(self):
        self.start()
        with self.agent() as a:
            r = a.s["runs"][self.key]
            under = {"paseo.parent-agent-id": r["agent"]}

            def session(vendor, at, status="idle", labels=under):
                return {"provider": vendor + "/m", "createdAt": at, "status": status, "labels": labels}

            sessions = {
                r["agent"]: session("claude", "0", labels={}),
                "imp": session("codex", "1"),
                "rev": session("claude", "2", labels={"paseo.parent-agent-id": "imp"}),
                "same": session("codex", "1"),
                "busy": session("claude", "4", "running"),
                "failed": session("claude", "4", "error"),
                "other": session("claude", "5", labels={}),
            }
            a.paseo._agents = Mock(return_value=sessions)
            self.assertEqual(a._reviewed(r, "rev"), "claude rev")
            for bad in ("imp", "same", "busy", "failed", "other", "none", r["agent"]):
                with self.assertRaises(ValueError, msg=bad):
                    a._reviewed(r, bad)

    def test_a_report_waits_for_every_session_below(self):
        self.start()
        with self.agent() as a:
            r = a.s["runs"][self.key]

            def session(parent, status="idle", **extra):
                return {
                    "status": status,
                    "labels": {"paseo.parent-agent-id": parent} if parent else {},
                    **extra,
                }

            a.paseo.only_empty_shells = Mock(return_value=False)
            me = r["agent"]
            shell = {"backgroundWork": {"count": 1}, "waitingOn": 1}
            for name, rows in {
                "running": {"w": session(me, "running")},
                "shell": {"w": session(me, **shell)},
                "waits": {"w": session(me, waitingOn=1)},
                "nested": {"x": session(me), "w": session("x", **shell)},
            }.items():
                with self.subTest(name):
                    a.paseo._agents = Mock(return_value={me: session(None, "running"), **rows})
                    with self.assertRaisesRegex(ValueError, r"not finished: w \("):
                        a._workers_done(r)
            # Its own turn is still running, and the sessions of others are not its business.
            others = {"done": session(me, "closed"), "other": session("else", "running", **shell)}
            a.paseo._agents = Mock(return_value={me: session(None, "running"), **others})
            a._workers_done(r)
            # A call for help is never refused.
            a.paseo._agents = Mock(return_value={me: session(None, "running"), "w": session(me, **shell)})
            a.report(self.key, "fail", reason="x")

    def test_r06_the_first_baseline_is_not_replaced(self):
        self.start()
        self.idle()
        with self.agent() as a:
            a.s["runs"][self.key].update(phase="reported")
            a.save()
        with self.w.open() as w:
            w["dirty"] = True
        self.call("inspect", {})
        with self.agent() as a:
            first = a.s["runs"][self.key]["frozen"]
        with self.w.open() as w:
            w["branches"][w["head"]] = "e" * 40
        self.call("inspect", {})
        with self.agent() as a:
            self.assertEqual(a.s["runs"][self.key]["frozen"], first)
        got = self.call(
            "resume", {"run": self.key, "turn": 2, "kind": "decision", "comment": 1, "until": 9e9}
        )
        self.assertIn("unsure", got)

    def test_s01_an_expired_call_starts_nothing(self):
        self.assertIn(
            "refused", self.call("start", {"issue": 99, "run": self.key, "required": None, "until": 5})
        )
        self.assertFalse(self.w.read()["log"])

    def test_unfinished_work_is_not_forgotten(self):
        self.start()
        self.idle()
        with self.w.open() as w:
            w["dirty"] = True
        with self.assertRaises(RuntimeError):
            self.call("forget", {"run": self.key})
        with self.w.open() as w:
            w["dirty"] = False
        self.assertEqual(self.call("forget", {"run": self.key}), {"ok": True})

    def test_failed_remote_call_is_an_error_not_an_empty_answer(self):
        for code, out in ((0, b""), (1, b'{"error":"x"}'), (0, b"[]"), (255, b"{}")):
            with self.assertRaises(RuntimeError):
                reply("inspect", code, out)
        with self.assertRaises(RuntimeError) as e:
            reply(
                "inspect", 255, b"", b"ssh: connect to host secret.example port 22: Connection timed out"
            )
        self.assertIn("SSH：timed out", str(e.exception))
        self.assertNotIn("secret.example", str(e.exception))


class Transport(unittest.TestCase):
    def test_app_identity_cannot_be_copied_by_a_person(self):
        from issues import _login

        self.assertEqual(_login({"login": "stds-flow", "__typename": "Bot"}), APP)
        self.assertEqual(_login({"login": "stds-flow", "__typename": "User"}), "stds-flow")

    def test_r13_a_taken_over_login_is_another_account(self):
        import issues

        with patch.dict(issues.IDS, {OWNER: 7}):
            self.assertEqual(issues._login({"login": OWNER, "databaseId": 7}), OWNER)
            self.assertEqual(issues._login({"login": OWNER, "id": 7}), OWNER)
            for other in ({"login": OWNER, "databaseId": 8}, {"login": OWNER}):
                self.assertNotEqual(issues._login(other), OWNER)

    def test_edit_history(self):
        def gh(*edits, total=None, names=()):
            nodes = [{"editedAt": at, "deletedAt": None, "editor": who} for who, at in edits]
            return Mock(_issue_query=lambda n, q: {
                "createdAt": "2026-01-01T00:00:00Z", "userContentEdits": {"totalCount": total or len(nodes), "nodes": nodes},
                "timelineItems": {"totalCount": len(names), "nodes": [{"createdAt": a, "actor": w} for w, a in names]},
            })  # fmt: skip

        me, bad = {"login": OWNER}, {"login": "someone"}
        since = int(datetime.fromisoformat("2026-02-01T00:00:00Z").timestamp())
        late, early = "2026-03-01T00:00:00Z", "2026-01-05T00:00:00Z"
        ok = {OWNER, APP}
        self.assertTrue(edited_only_by(gh((me, late), (bad, early)), 1, since, ok))
        self.assertFalse(edited_only_by(gh((bad, late), (me, late)), 1, since, ok))
        self.assertFalse(edited_only_by(gh((None, late)), 1, since, ok))
        self.assertFalse(edited_only_by(gh((me, late), total=101), 1, since, ok))
        self.assertFalse(edited_only_by(gh(names=[(bad, late)]), 1, since, ok))

    def test_app_token_is_limited_to_one_repository(self):
        app = App(1, "/dev/null")
        app._call = Mock(
            side_effect=[
                {"id": 7},
                {"token": "t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {}},
                {"ok": 1},
            ]
        )
        with patch("flow.hub.jwt.encode", return_value="proof"):
            app.get("issues/1")
        self.assertEqual(app._call.call_args_list[1].args[2], {"repositories": ["STDS"]})


class Runner(unittest.TestCase):
    """score.py with stand-ins for the two model programs."""

    def run_with(self, vendor, script):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d, "cli")
            exe.write_text("#!/bin/bash\n" + script)
            exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
            env = {**os.environ, "CLAUDE_BIN": str(exe), "CODEX_BIN": str(exe)}
            p = subprocess.run([sys.executable, "flow/score.py", vendor], input=json.dumps({"prompt": "p", "schema": {}}),
                               env=env, capture_output=True, text=True, cwd=flowsim.ROOT)  # fmt: skip
            return json.loads(p.stdout)

    def test_results(self):
        out = 'while [ $# -gt 0 ]; do [ "$1" = -o ] && f=$2; shift; done; cat >/dev/null; '
        self.assertEqual(
            self.run_with("claude", """cat >/dev/null; echo '{"structured_output":{"a":1}}'"""),
            {"ok": {"a": 1}},
        )
        self.assertEqual(
            self.run_with(
                "claude", """echo '{"is_error":true,"result":"usage limit reached"}'; exit 1"""
            ),
            {"quota": True},
        )
        key = "sk-" + "a1" * 30
        got = self.run_with("claude", f"echo first; echo; echo 'boom {key}'; exit 1")
        self.assertEqual(got, {"bad": "模型執行失敗：first / boom …"})
        self.assertEqual(self.run_with("claude", "exit 1"), {"bad": "模型執行失敗"})
        self.assertEqual(self.run_with("codex", out + """echo '{"a":1}' > "$f" """), {"ok": {"a": 1}})
        self.assertEqual(
            self.run_with("codex", 'echo "You\'ve hit your usage limit" >&2; exit 1'), {"quota": True}
        )
        self.assertIn("bad", self.run_with("codex", out + 'echo no > "$f"'))
        points = [
            {"text": "x", "file": f, "line": 1} for f in ("README.md", "../../etc/passwd", "none.php")
        ]
        with patch.dict(os.environ, LEGACY_DIR=str(flowsim.ROOT)):
            got = self.run_with(
                "legacy",
                f"cat >/dev/null; echo '{json.dumps({'structured_output': {'points': points}})}'",
            )
        self.assertEqual([p["file"] for p in got["ok"]["points"]], ["README.md"])


class Queue(unittest.IsolatedAsyncioTestCase):
    """Two analyses at once, against sockets that drop a second connection like systemd does."""

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = {v: f"{folder.name}/{v}.sock" for v in impact.VENDORS}
        self.stuck, self.dying = set(), set()
        self.calls = []
        for vendor, path in self.paths.items():
            server = await asyncio.start_unix_server(self.scorer(vendor), path)
            self.addCleanup(server.close)

    def scorer(self, vendor):
        busy = False

        async def answer(reader, writer):
            nonlocal busy
            if busy:
                return writer.close()
            busy = True
            self.calls.append(vendor)
            await reader.read()
            await asyncio.sleep(0.6 if vendor in self.stuck else 0.1)
            if vendor in self.dying:
                busy = False
                return writer.close()
            sheet = {
                "scores": {a: {"score": 0, "evidence": "diff"} for a in impact.AXES}, "affected": [], "needs": [],
                "sensitive": [], "paths": [], "unclear": False, "answer": None, "summary": "無差額",
            }  # fmt: skip
            writer.write(json.dumps({"ok": sheet}).encode())
            writer.close()
            # The answer is out, but systemd counts the connection until the process is gone.
            await asyncio.sleep(0.05)
            busy = False

        return answer

    async def analyse(self, n, delay):
        class Now:
            async def run_typed(self, name, action, options):
                return await action()

        await asyncio.sleep(delay)
        data = {"event": {"key": str(n), "n": n, "type": "pr"}, "commit": "c", "issues": {}, "files": [],
                "docs": {}, "approved": {}, "sensitive_files": []}  # fmt: skip
        return await service.score(
            Now(), data["event"], {"data": data, "settings": impact.DEFAULTS, "hard": []}
        )

    async def test_two_analyses_at_once_both_get_both_scores(self):
        env = Mock(score=lambda vendor, *a: service.ask_model(self.paths[vendor], *a))
        with patch.object(service, "env", env):
            results = await asyncio.gather(self.analyse(99, 0), self.analyse(100, 0.03))
        self.assertEqual([r["missing"] for r in results], [[], []])

    async def test_a_stuck_model_does_not_hold_up_the_line_for_long(self):
        self.stuck.add("claude")
        with patch.object(service, "QUEUE_LIMIT", 0.1):
            first = asyncio.create_task(service.ask_model(self.paths["claude"], "p", {}))
            await asyncio.sleep(0.03)
            late, other = await asyncio.gather(
                service.ask_model(self.paths["claude"], "p", {}),
                service.ask_model(self.paths["codex"], "p", {}),
            )
            self.assertFalse(first.done())
        self.assertEqual(late, {"bad": "排隊逾時"})
        self.assertIn("ok", other)
        self.assertIn("ok", await first)

    async def test_a_scorer_that_dies_at_work_is_not_started_again(self):
        self.dying.add("claude")
        with patch.object(service, "DROPPED", 0.05):
            answer = await service.ask_model(self.paths["claude"], "p", {})
        self.assertIn("無法使用", answer["bad"])
        self.assertEqual(self.calls, ["claude"])

    def test_a_turn_fits_into_the_time_restate_allows(self):
        reconnecting = sum(service.PAUSES) + len(service.PAUSES) * service.DROPPED
        self.assertLess(
            service.QUEUE_LIMIT + reconnecting + service.SCORE_LIMIT, service.SHORT.total_seconds()
        )


class Stats(unittest.TestCase):
    def test_every_counted_rule_is_listed_and_every_listed_rule_is_counted(self):
        text = Path(rules.__file__).read_text()
        names = set(re.findall(r'self\.hit\("([\w-]+)"\)', text))
        names |= {"resume-" + k for k in host.RESUME if k != "approved"} | {
            "gate-tests",
            "gate-prototype",
        }
        names |= {m for m in re.findall(r'f"([a-z]+)-\{', text) if m not in ("ask", "turn")}
        body = text[text.index("def count(") : text.index("async def restrain")]
        names |= set(re.findall(r'"([a-z]+(?:-[a-z]+)?)": ', body)) | {"hold"}
        for call in re.findall(r"self\.ask\((.*?)\n\s*\)", text, re.S):
            rule = re.search(r'rule="([\w-]+)"', call) or re.search(r'item,\s*"([\w-]+)"', call)
            names.add("ask-" + rule[1])
        self.assertEqual(names, {**stats.FLOW, **stats.GUARD}.keys())
        self.assertFalse(stats.FLOW.keys() & stats.GUARD.keys())

    def test_checkout_time(self):
        p, items = rules.project(), {}

        def look(at, **change):
            p.update(change)
            stats.use(p, items, True, at)
            p["last_tick"] = at

        look(1000, paused=False, owner=99)
        look(1060, owner=None)
        items[99] = {"phase": "review"}
        look(1120)
        look(1180)
        look(9000)  # the host was down
        self.assertEqual(p["use"], {"work": 60, "empty": 60, "owner": 60})
        self.assertIn("33%  使用中", stats.show(p))
        self.assertIn("    0  —            漏報", stats.show(p).replace("漏報，提醒一次", "漏報"))


class Weekly(unittest.TestCase):
    def test_monday_nine_in_taipei(self):
        p = rules.project()

        def at(text):
            facts = {"now": int(datetime.fromisoformat(text).timestamp()), "issues": {}}
            e = rules.Engine(p, {}, facts, None)
            e.weekly()
            return [m["subject"] for m in e.mail]

        at("2026-12-27T12:00:00+08:00")
        p["weekly"].append({"n": 99, "text": "x"})
        self.assertEqual(at("2026-12-28T08:59:00+08:00"), [])
        self.assertEqual(at("2026-12-28T09:00:00+08:00"), ["上週直接放行的 1 項低分影響"])
        self.assertEqual(at("2026-12-28T09:01:00+08:00"), [])


if __name__ == "__main__":
    unittest.main()
