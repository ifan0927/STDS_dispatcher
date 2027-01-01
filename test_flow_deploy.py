"""The nightly backup with stand-ins for the system commands: what it resumes and what it reports.
Also the check that stops an upgrade of a running flow."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "deploy/planner/backup.sh"
STUBS = {
    "flowctl": """
echo "flowctl $*" >> "$LOG"
case "$1 ${2:-}" in
  "status --json") [[ $STATUS != broken ]] || exit 1; echo "{\\"paused\\": $STATUS}" ;;
  "alert "*) cat >> "$LOG" ;;
esac""",
    "systemctl": 'echo "systemctl $*" >> "$LOG"',
    "tar": "[[ $BREAK != tar ]] || exit 1; echo data",
    "age": 'cat > "$4"',
    "rclone": """
echo "rclone $*" >> "$LOG"
if [[ $1 == copyto ]]; then [[ $BREAK != rclone ]] || exit 1; fi
if [[ $1 == lsf && $2 == *.tar.age ]]; then basename "$2"; fi""",
}


class Backup(unittest.TestCase):
    def run_with(self, status="false", stop="", **env):
        with tempfile.TemporaryDirectory() as d:
            for name, body in STUBS.items():
                p = Path(d, name)
                p.write_text("#!/bin/bash\n" + body.strip() + "\n")
                p.chmod(0o755)
            log = Path(d, "log")
            log.touch()
            full = {
                "PATH": f"{d}:{os.environ['PATH']}", "LOG": str(log), "STATUS": status, "BREAK": stop, "TMPDIR": d,
                "BACKUP_RECIPIENT": "age1", "BACKUP_REMOTE": "r:x", "BACKUP_WAIT": "1", "BACKUP_SLEEP": "0", **env,
            }  # fmt: skip
            code = subprocess.run(["bash", str(SCRIPT)], env=full, capture_output=True).returncode
            return code, log.read_text()

    def test_resumes_only_what_it_paused(self):
        code, log = self.run_with("false")
        self.assertEqual((code, log.count("flowctl unpause")), (0, 1))
        self.assertLess(log.index("flowctl pause"), log.index("systemctl stop"))
        code, log = self.run_with("true")
        self.assertEqual((code, log.count("unpause")), (0, 0))

    def test_s19_unknown_state_is_left_alone(self):
        code, log = self.run_with("broken")
        self.assertNotEqual(code, 0)
        self.assertNotIn("unpause", log)
        self.assertNotIn("flowctl pause", log)
        self.assertNotIn("systemctl", log)
        self.assertIn("讀取狀態", log)

    def test_r09_every_failure_is_reported_and_the_service_returns(self):
        for kind, words in (("tar", "打包"), ("rclone", "異機保存")):
            code, log = self.run_with("false", kind)
            self.assertNotEqual(code, 0)
            self.assertIn(words, log)
            self.assertIn("systemctl start", log)
            self.assertEqual(log.count("flowctl unpause"), 1)
        code, log = self.run_with(BACKUP_REMOTE="")
        self.assertNotEqual(code, 0)
        self.assertIn("檢查設定", log)


class Install(unittest.TestCase):
    def check(self, paused, active=True):
        """Only the check itself. The rest of the script changes the host."""
        script = SCRIPT.with_name("install.sh").read_text()
        start = script.index("if systemctl is-active")
        check = script[start : script.index("\nfi\n", start) + 4]
        stubs = {
            "systemctl": f"exit {0 if active else 3}",
            # A long status arrives in pieces, after a reader that found its line may have left.
            "flowctl": f"""trap '' PIPE
echo '{{"paused": {paused},'
sleep 0.2
echo '"issues": []}}' || exit 120""",
        }
        with tempfile.TemporaryDirectory() as d:
            for name, body in stubs.items():
                p = Path(d, name)
                p.write_text(f"#!/bin/bash\n{body}\n")
                p.chmod(0o755)
            env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}
            args = ["bash", "-c", f"set -euo pipefail\n{check}echo installing"]
            return subprocess.run(args, env=env, capture_output=True, text=True).stdout

    def test_only_a_running_flow_that_is_not_paused_stops_the_upgrade(self):
        self.assertEqual(self.check("true"), "installing\n")
        self.assertEqual(self.check("false"), "")
        self.assertEqual(self.check("false", active=False), "installing\n")


if __name__ == "__main__":
    unittest.main()
