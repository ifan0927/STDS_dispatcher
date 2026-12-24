"""The implementation host's installer turns off question dialogs, and doctor sees whether that works."""

import json
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from flow import questions

ROOT = Path(__file__).resolve().parent
OFF = {"claude": True, "codex": True}
# Like codex 0.180.0: one model has the tool, and an untrusted checkout's setting is ignored.
CODEX = """
[[ -z ${BROKEN:-} ]] || exit 1
if [[ $* == "debug models" ]]; then echo '{"models": [{"slug": "old"}, {"slug": "new"}]}'; exit; fi
[[ $* == '-c model="'*'" debug prompt-input x' ]] || exit 2
if [[ $2 == 'model="new"' ]] && { [[ -n ${UNTRUSTED:-} ]] || ! grep -qs 'enabled = false' .codex/config.toml; }
then echo '[{"name": "request_user_input_async"}]'; else echo '[{"name": "exec"}]'; fi"""


class Questions(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home, self.bin = Path(d.name), Path(d.name, "stubs")
        self.repo = self.home / "STDS"
        self.bin.mkdir()
        for name, body in {
            "codex": CODEX, "id": "echo 1000", "gh": "", "paseo": "", "systemctl": "", "systemd-run": "",
        }.items():  # fmt: skip
            (self.bin / name).write_text(f"#!/bin/bash\n{body.strip()}\n")
            (self.bin / name).chmod(0o755)
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.home)}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("STDS_REPO", None)
        self.git("init", "-q", str(self.repo), cwd=self.home)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo, check=True, capture_output=True
        ).stdout

    def install(self):
        return subprocess.run(
            ["bash", str(ROOT / "deploy/agent/install.sh")], capture_output=True, text=True
        )

    def put(self, name, text):
        (self.repo / name).parent.mkdir(exist_ok=True)
        (self.repo / name).write_text(text)

    def test_the_installer_turns_them_off_and_the_checkout_stays_clean(self):
        self.assertEqual(questions.off(self.repo), {"claude": False, "codex": False})
        for _ in range(2):  # an update runs it again
            p = self.install()
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(questions.off(self.repo), OFF)
            self.assertEqual(self.git("status", "--short"), b"")
        exclude = (self.repo / ".git/info/exclude").read_text()
        self.assertEqual(exclude.count(questions.CODEX), 1)

    def test_existing_settings_are_kept(self):
        self.put(questions.CLAUDE, '{"model": "x", "permissions": {"allow": ["A"], "deny": ["B"]}}')
        self.put(questions.CODEX, 'model = "x"\n[tools]\nweb_search = true')
        questions.write(self.repo)
        self.assertEqual(
            json.loads((self.repo / questions.CLAUDE).read_text()),
            {"model": "x", "permissions": {"allow": ["A"], "deny": ["B", "AskUserQuestion"]}},
        )
        self.assertEqual(
            tomllib.loads((self.repo / questions.CODEX).read_text()),
            {
                "model": "x",
                "tools": {"web_search": True, "experimental_request_user_input": {"enabled": False}},
            },
        )

    def test_a_file_it_cannot_extend_stops_the_installer_and_nothing_is_written(self):
        for text in (
            "tools = {}\n",
            "broken",
            "[tools.experimental_request_user_input]\nenabled = true\n",
        ):
            self.put(questions.CODEX, text)
            p = self.install()
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("can still ask", p.stderr)
            self.assertEqual((self.repo / questions.CODEX).read_text(), text)
            self.assertFalse((self.repo / questions.CLAUDE).exists())

    def test_tracked_settings_are_not_changed(self):
        self.put(questions.CODEX, "")
        self.git("add", questions.CODEX)
        with self.assertRaisesRegex(RuntimeError, "tracked by git"):
            questions.write(self.repo)

    def test_a_setting_without_effect_is_not_reported_as_off(self):
        questions.write(self.repo)
        for name in ("UNTRUSTED", "BROKEN"):
            with mock.patch.dict(os.environ, {name: "1"}):
                self.assertEqual(questions.off(self.repo), {"claude": True, "codex": False})


if __name__ == "__main__":
    unittest.main()
