"""Local execution journal. Use a new directory, never import a v2 active session."""

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


def initial():
    return {
        "version": 3,
        "paused": True,
        "runs": {},
        "owner": None,
        "preview": None,
        "request": None,
        "consumed": {},
        "halt": [],
    }


@contextmanager
def locked(root, readonly=False, blank=initial):
    root = Path(root)
    if readonly and not root.exists():
        yield blank(), None
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise RuntimeError("State directory must be private (0700) and owned by the current user")
    # Lock the directory, not a state file replaced on every commit.
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
        path = root / "state.json"
        state = json.loads(path.read_text()) if path.exists() else blank()
        if state["version"] != blank()["version"] or not blank().keys() <= state.keys():
            raise RuntimeError("Unknown or incomplete state; do not reset an active queue")
        if state.get("owner") and state["owner"] not in state["runs"]:
            raise RuntimeError("Missing checkout holder")

        def save():
            if readonly:
                raise RuntimeError("Read-only transaction")
            with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as out:
                json.dump(state, out, ensure_ascii=False, indent=2)
                out.flush()
                os.fsync(out.fileno())
            os.replace(out.name, path)
            os.fsync(fd)

        yield state, save
    finally:
        os.close(fd)
