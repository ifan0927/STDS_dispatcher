"""stds-view with real Git and stand-ins for the builds, Docker and systemd: what it shows and what it leaves alone."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent / "deploy/view"
STUBS = {
    "mise": 'shift 2; exec "$@"',  # mise exec -- command
    "npm": 'echo "npm $*" >> "$LOG"',
    "npx": '[[ $BREAK != build ]] || exit 1; mkdir -p "$4/browser"; cp ../page "$4/browser/"',
    "go": """
echo "go $*" >> "$LOG"
if [[ $1 == build ]]; then cp "$HOME/bin/server" "$3"; else [[ $BREAK != migrate ]]; fi""",
    "server": """
env
[[ $BREAK != setting ]] || { echo "missing environment variables: MAIL_KEY"; exit 1; }
[[ $PORT != 4301 ]] || exec /bin/sleep 60""",
    "docker": 'echo "docker $*" >> "$LOG"',
    "systemctl": 'echo "systemctl $*" >> "$LOG"',
    "curl": "[[ $BREAK != setting && ( $BREAK != start || $* != *:4300/* ) ]]",
    "sleep": ":",
    "awk": "[[ $BREAK == memory ]] && echo 100 || echo 5000",
    "id": "echo 1000",
}


class View(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "bin").mkdir()
        for name, body in STUBS.items():
            p = self.home / "bin" / name
            p.write_text("#!/bin/bash\n" + body.strip() + "\n")
            p.chmod(0o755)
        self.log = self.home / "log"
        self.origin = self.home / "origin"
        self.git(self.home, "init", "-q", "-b", "dev", str(self.origin))
        for folder in ("frontend", "backend/migrations"):
            (self.origin / folder).mkdir(parents=True)
        (self.origin / "frontend/package-lock.json").write_text("{}")
        (self.origin / "backend/go.mod").write_text("module x\n")
        self.change("dev", page="one\n", other="a\n")
        self.pull(7, "issue/7", page="seven\n")
        self.change("dev", other="b\n")
        self.git(self.home, "clone", "-q", str(self.origin), str(self.home / "stds-view"))
        cfg = self.home / ".config/stds-view"
        cfg.mkdir(parents=True)
        (cfg / "environment").write_text("AUTH_TEST_LOGIN=true\nGOOGLE_CLIENT_ID='x y'\n")

    def git(self, where, *args):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"}
        who = ("-c", "user.name=t", "-c", "user.email=t@example.test")
        p = subprocess.run(["git", *who, *args], cwd=where, env=env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def change(self, branch, **files):
        for name, text in files.items():
            (self.origin / name).write_text(text)
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-q", "-m", "change " + branch)

    def pull(self, number, branch, **files):
        self.git(self.origin, "checkout", "-q", "-b", branch)
        self.change(branch, **files)
        self.git(self.origin, "update-ref", f"refs/pull/{number}/head", "HEAD")
        self.git(self.origin, "checkout", "-q", "dev")

    def run_script(self, script, *args, stop=""):
        self.log.write_text("")
        env = {
            "HOME": str(self.home), "PATH": f"{self.home}/bin:{os.environ['PATH']}", "LOG": str(self.log),
            "BREAK": stop, "GIT_CONFIG_NOSYSTEM": "1",
        }  # fmt: skip
        p = subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr, self.log.read_text()

    def view(self, *args, stop=""):
        return self.run_script(HERE / "stds-view", *args, stop=stop)

    def current(self, name):
        return (self.home / ".local/state/stds-view/current" / name).read_text()

    def test_a_pull_request_is_shown_on_top_of_dev_with_its_own_data(self):
        code, out, log = self.view()
        self.assertEqual((code, self.current("web/browser/page")), (0, "one\n"), out)
        self.assertIn("/view_dev?", self.current("target"))
        code, out, log = self.view("7")
        self.assertEqual((code, self.current("web/browser/page")), (0, "seven\n"), out)
        self.assertIn("PR 7", out)
        self.assertEqual((self.home / "stds-view/other").read_text(), "b\n")
        self.assertIn("/view_pr?", self.current("target"))
        self.assertIn("/view_next?", log)
        self.assertNotIn("/view_dev?", log)  # its migrations never reach the data of dev
        self.assertLess(log.index("/view_next?"), log.index("systemctl --user stop"))
        self.assertNotIn("npm", log)  # the packages did not change
        self.assertIn("PR 7", self.view("status")[1])
        self.assertEqual(self.view()[0], 0)
        self.assertEqual(self.current("web/browser/page"), "one\n")
        self.assertIn("/view_dev?", self.current("target"))

    def test_what_cannot_be_shown_leaves_the_current_version_running(self):
        self.pull(8, "issue/8", other="mine\n")
        self.change("dev", other="theirs\n")
        self.pull(9, "fork", page="foreign\n")
        self.git(self.origin, "branch", "-q", "-D", "fork")
        self.assertEqual(self.view()[0], 0)
        for args, stop, words in (
            (("8",), "", "衝突"),
            (("9",), "", "不是這個 repo 的分支"),
            (("404",), "", "找不到"),
            (("x; id",), "", "用法"),
            (("7",), "memory", "記憶體"),
            (("7",), "build", "切換失敗"),
            (("7",), "migrate", "切換失敗"),
            (("7",), "setting", "missing environment variables: MAIL_KEY"),
        ):
            with self.subTest(args=args, stop=stop):
                code, out, log = self.view(*args, stop=stop)
                self.assertNotEqual(code, 0)
                self.assertIn(words, out)
                self.assertNotIn("systemctl", log)
                self.assertEqual(self.current("web/browser/page"), "one\n")
        self.assertEqual(self.view("7")[0], 0)  # and nothing is left in the way of the next one

    def test_a_version_that_does_not_start_is_reported(self):
        code, out, _ = self.view("7", stop="start")
        self.assertNotEqual(code, 0)
        self.assertIn("沒有啟動", out)

    def test_settings_that_a_version_asks_for_are_named(self):
        (self.origin / ".env.example").write_text("# A=\nGOOGLE_CLIENT_ID=\nLISTEN_HOST=\nMAIL_KEY=\n")
        self.change("dev")
        code, out, _ = self.view()
        self.assertEqual(code, 0, out)  # it may be optional
        (hint,) = [line for line in out.splitlines() if line.startswith("提醒")]
        self.assertTrue(hint.endswith("沒有這些設定：MAIL_KEY"), hint)

    def test_the_service_never_offers_the_test_login(self):
        self.view()
        out = self.view("serve")[1].splitlines()
        for line in (
            "AUTH_TEST_LOGIN=false",
            "LISTEN_HOST=127.0.0.1",
            "PORT=4300",
            "APP_ENV=development",
            "GOOGLE_CLIENT_ID=x y",
        ):
            self.assertIn(line, out)

    def test_the_installer_copies_the_settings_once_and_sets_the_address(self):
        cfg = self.home / ".config/stds-view/environment"
        cfg.unlink()
        self.git(self.home, "clone", "-q", str(self.origin), str(self.home / "STDS"))
        (self.home / "STDS/.env").write_text("APP_BASE_URL=https://h.ts.net:4200\nTOKEN=a")
        self.assertNotEqual(self.run_script(HERE / "install.sh", "https://h.ts.net:4200")[0], 0)
        code, out, _ = self.run_script(HERE / "install.sh", "https://h.ts.net:4300")
        self.assertEqual(code, 0, out)
        self.assertEqual(cfg.read_text(), "TOKEN=a\nAPP_BASE_URL=https://h.ts.net:4300\n")
        self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
        cfg.write_text("TOKEN=mine\n")
        self.assertEqual(self.run_script(HERE / "install.sh", "https://h.ts.net:4300")[0], 0)
        self.assertEqual(cfg.read_text(), "TOKEN=mine\nAPP_BASE_URL=https://h.ts.net:4300\n")


if __name__ == "__main__":
    unittest.main()
