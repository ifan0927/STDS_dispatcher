"""No systemd, Docker, application checkout or external network required."""

import http.server
import socket
import subprocess
import threading
import unittest
from unittest.mock import patch

import preview

RUN = {"id": "abcd1234abcd1234"}
UNIT = "stds-preview-abcd1234abcd1234.service"


def service(state, *, owned=True):
    if state == "absent":
        return "LoadState=not-found\nActiveState=inactive\n"
    return (
        f"LoadState=loaded\nActiveState={state}\nTransient=yes\n"
        f"Description={UNIT if owned else 'unrelated'}\n"
    )


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.p = preview.Preview({"repo": "/test/st ds", "make": "/usr/bin/make"})
        self.call = self.enterContext(patch.object(self.p, "_call", return_value=""))
        self.port = self.enterContext(patch("preview._listening", return_value=False))

    def test_launch(self):
        self.p.start(RUN)
        args = self.call.call_args.args
        self.assertEqual(args[:2], ("/usr/bin/systemd-run", "--user"))
        self.assertEqual(args[-3:], ("--", "/usr/bin/make", "dev"))
        for option in (
            "--unit=" + UNIT,
            "--working-directory=/test/st ds",
            "--property=RuntimeMaxSec=7200",
            "--property=KillMode=control-group",
            "--property=ExecStopPost=/usr/bin/make dev-down",
            "--setenv=PATH",
        ):
            self.assertIn(option, args)
        self.assertNotIn("--wait", args)

    def test_occupied_port_or_existing_unit_is_untouched(self):
        for units, busy in (("", True), ("another.service", False)):
            self.call.reset_mock()
            self.call.return_value = units
            self.port.return_value = busy
            with self.assertRaises(preview.PreviewBusy):
                self.p.start(RUN)
            self.assertEqual(self.call.call_count, 1)
            self.assertIn("list-units", self.call.call_args.args)

    def test_user_manager_inaccessible(self):
        self.call.side_effect = RuntimeError("manager unavailable")
        with self.assertRaises(preview.PreviewBusy):
            self.p.start(RUN)
        with self.assertRaises(RuntimeError):
            self.p.stop(RUN)

    def test_bad_identifiers(self):
        for rid in ("*", "abc", "--help", "", 12, None, "a" * 17):
            with self.assertRaises(RuntimeError):
                self.p.start({"id": rid})
        with self.assertRaises(RuntimeError):
            preview.Preview({"repo": "/tmp", "make": "/bin/make bad"})
        self.call.assert_not_called()

    @patch("preview._responding")
    def test_status(self, http):
        for state, response, expected in (
            ("activating", True, "starting"),
            ("active", False, "starting"),
            ("active", True, "ready"),
            ("failed", True, "failed"),
            ("absent", True, "stopped"),
            ("deactivating", False, "failed"),
        ):
            self.call.return_value = service(state)
            http.return_value = response
            self.assertEqual(self.p.status(RUN), expected)

    def test_unknown_unit_does_not_stop_or_run_make(self):
        for output in ("", service("active", owned=False), "ActiveState=active"):
            self.call.reset_mock()
            self.call.return_value = output
            with self.assertRaises(RuntimeError):
                self.p.stop(RUN)
            self.assertEqual(self.call.call_count, 1)
            self.assertIn("show", self.call.call_args.args)

    def test_stop_waits_for_cgroup_and_post_job(self):
        self.call.side_effect = [service("active"), "", service("inactive"), service("absent")]
        self.p.stop(RUN)
        args = self.call.call_args_list[1].args
        self.assertEqual(args[1:], ("--user", "stop", UNIT))
        self.assertFalse(any("dev-down" in c.args for c in self.call.call_args_list))

    def test_failed_service_reconciles_cleanup(self):
        self.call.side_effect = [service("failed"), service("failed"), "", "", service("absent")]
        self.p.stop(RUN)
        self.assertEqual(self.call.call_args_list[2].args, ("/usr/bin/make", "dev-down"))
        self.assertIn("reset-failed", self.call.call_args_list[3].args)

    def test_restart_with_unit_already_gone(self):
        self.call.side_effect = [service("absent"), service("absent"), "", service("absent")]
        self.p.stop(RUN)
        self.assertEqual(self.call.call_args_list[2].args, ("/usr/bin/make", "dev-down"))

    def test_stop_never_accepts_leftover_service_or_listener(self):
        for state, busy in (("active", False), ("absent", True)):
            self.port.return_value = busy
            self.call.side_effect = [service("active"), "", service(state)]
            with self.assertRaisesRegex(RuntimeError, "reserved"):
                self.p.stop(RUN)

    def test_timeout_preserves_uncertainty(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 1)):
            with self.assertRaisesRegex(RuntimeError, "systemctl"):
                preview.Preview({"repo": "/tmp"}).stop(RUN)


class LocalHttpTests(unittest.TestCase):
    def test_port_and_http_probes(self):
        class App(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(self.server.code)
                self.end_headers()

            def log_message(self, *args):
                pass

        with http.server.HTTPServer(("127.0.0.1", 0), App) as app:
            worker = threading.Thread(target=app.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            try:
                with patch("preview._PORT", app.server_port):
                    self.assertTrue(preview._listening())
                    app.code = 503
                    self.assertFalse(preview._responding())
                    app.code = 200
                    self.assertTrue(preview._responding())
            finally:
                app.shutdown()
                worker.join(timeout=2)

    def test_uncertain_tcp_probe_fails_closed(self):
        with patch("socket.create_connection", side_effect=socket.timeout()):
            with self.assertRaises(RuntimeError):
                preview._listening()


if __name__ == "__main__":
    unittest.main()
