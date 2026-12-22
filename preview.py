"""An independently supervised STDS walkthrough. The dispatcher owns the lease.

Run as the same unprivileged user as the systemd user manager. The scheduler
must persist the reservation before start and verify the checkout after stop.
"""

import errno
import http.client
import os
import re
import socket
import subprocess


class PreviewBusy(RuntimeError):
    """Preflight rejected a launch. Do not stop somebody else's services."""


_PORT = 4200
_HOSTS = ("127.0.0.1", "::1")


def _listening():
    """A TCP listener is enough to block launch, even if HTTP is broken."""
    for host in _HOSTS:
        try:
            with socket.create_connection((host, _PORT), timeout=1):
                return True
        except OSError as exc:
            if exc.errno == errno.ECONNREFUSED:
                continue
            if host == "::1" and exc.errno in (
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
                errno.ENETUNREACH,
                socket.EAI_ADDRFAMILY,
                socket.EAI_NONAME,
            ):
                continue  # The host may have IPv6 disabled.
            raise RuntimeError("Cannot verify preview port") from exc
    return False


def _responding():
    # Never use proxies, follow redirects or read the app's response body.
    for host in _HOSTS:
        conn = http.client.HTTPConnection(host, _PORT, timeout=1)
        try:
            conn.request("GET", "/", headers={"Host": f"localhost:{_PORT}"})
            with conn.getresponse() as response:
                if 200 <= response.status < 400:
                    return True
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
    return False


def _unit(run):
    rid = run.get("id")
    if not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{16}", rid):
        raise RuntimeError("Invalid preview run ID")
    return f"stds-preview-{rid}.service"


class Preview:
    def __init__(self, c):
        self.repo = os.fspath(c["repo"])
        self.make = os.fspath(c.get("make", "/usr/bin/make"))
        self.ctl = os.fspath(c.get("systemctl", "/usr/bin/systemctl"))
        self.launch = os.fspath(c.get("systemd_run", "/usr/bin/systemd-run"))
        if not all(os.path.isabs(p) for p in (self.repo, self.make, self.ctl, self.launch)):
            raise RuntimeError("Preview requires absolute paths")
        # ExecStopPost uses systemd's command parser. Only accept a plain path.
        if not re.fullmatch(r"/[a-zA-Z0-9_./+-]+", self.make):
            raise RuntimeError("Invalid preview make path")

    def _call(self, *args, timeout=12):
        try:
            p = subprocess.run(
                args,
                cwd=self.repo,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=True,
                text=True,
                errors="replace",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            # Journal output and process environments must never reach issues.
            raise RuntimeError(f"Preview command failed: {os.path.basename(args[0])}") from exc
        return p.stdout.strip()

    def _state(self, unit):
        out = self._call(
            self.ctl,
            "--user",
            "show",
            "--no-pager",
            "--property=LoadState,ActiveState,Transient,Description",
            unit,
        )
        props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        load, active = props.get("LoadState"), props.get("ActiveState")
        if load == "not-found" and active == "inactive":
            return "inactive"
        if (
            load != "loaded"
            or props.get("Transient") != "yes"
            or props.get("Description") != unit
            or active not in {"inactive", "activating", "active", "deactivating", "failed"}
        ):
            raise RuntimeError("Cannot identify transient preview service")
        return active

    def preflight(self, run):
        _unit(run)
        try:
            existing = self._call(
                self.ctl,
                "--user",
                "list-units",
                "--plain",
                "--all",
                "--no-pager",
                "--no-legend",
                "stds-preview-*.service",
            )
            if existing:
                raise PreviewBusy("An existing preview unit must be checked first")
            if _listening():
                raise PreviewBusy("Port 4200 is already occupied")
        except PreviewBusy:
            raise
        except RuntimeError as exc:
            raise PreviewBusy("Preview preflight could not verify user systemd or port 4200") from exc

    def start(self, run):
        self.preflight(run)
        unit = _unit(run)
        # Type=exec returns after execve, not after the dev server exits. The
        # cgroup and the Docker cleanup also outlive an interrupted gate tick.
        self._call(
            self.launch,
            "--user",
            "--quiet",
            "--no-ask-password",
            f"--unit={unit}",
            f"--description={unit}",
            "--service-type=exec",
            f"--working-directory={self.repo}",
            "--setenv=PATH",
            "--property=KillMode=control-group",
            "--property=RuntimeMaxSec=7200",
            "--property=TimeoutStopSec=30",
            f"--property=ExecStopPost={self.make} dev-down",
            "--",
            self.make,
            "dev",
        )

    def status(self, run):
        active = self._state(_unit(run))
        if active == "inactive":
            return "stopped"
        if active in {"failed", "deactivating"}:
            return "failed"
        if active == "active" and _responding():
            return "ready"
        return "starting"

    def stop(self, run):
        unit = _unit(run)
        before = self._state(unit)
        # No PID files or shell process groups. systemctl stop waits for the
        # complete cgroup to exit, including ExecStopPost=make dev-down.
        if before not in {"inactive", "failed"}:
            self._call(self.ctl, "--user", "stop", unit, timeout=75)
        after = self._state(unit)
        if after not in {"inactive", "failed"} or _listening():
            raise RuntimeError("Preview still running; keep checkout reserved")
        if before in {"inactive", "failed"} or after == "failed":
            # Reconcile crashes/reboots and failed post-stop jobs. Compose
            # down is idempotent and does not delete the database volume.
            self._call(self.make, "dev-down", timeout=60)
        if after == "failed":
            self._call(self.ctl, "--user", "reset-failed", unit)
        if self._state(unit) != "inactive" or _listening():
            raise RuntimeError("Preview cleanup unconfirmed; keep checkout reserved")
