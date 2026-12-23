"""Safely transfer the one STDS checkout between dispatcher jobs.

The dispatcher serializes callers, verifies the current HEAD is known and
ensures every writer has stopped. No operation here resets or stashes work.
"""

import hashlib
import os
import re
import signal
import stat
import subprocess
from pathlib import Path

from target import BASE, ORIGIN

RULES = "docs/agents/coordinator.md"
OPERATIONS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "REBASE_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
    "BISECT_START",
    "BISECT_LOG",
    "index.lock",
    "HEAD.lock",
    "MERGE_AUTOSTASH",
)


def _sha(raw):
    if not re.fullmatch(rb"[0-9a-f]{40}", raw):
        raise RuntimeError("Git returned an invalid commit ID")
    return raw.decode("ascii")


def _issue_ref(branch):
    if not re.fullmatch(r"issue/[1-9][0-9]*-[0-9a-f]{8}", branch):
        raise RuntimeError("expected issue/<number>-<8 lowercase hex characters>")
    return "refs/heads/" + branch


def _field(h, data):
    h.update(len(data).to_bytes(8, "big"))
    h.update(data)


def _working_file(path):
    # Never follow a symlink or read a device/FIFO. Missing files represent
    # deletions. Nested repositories and special files require human handling.
    try:
        st = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return b"absent"
    mode = st.st_mode.to_bytes(4, "big")
    if stat.S_ISLNK(st.st_mode):
        return mode + os.readlink(os.fsencode(path))
    if not stat.S_ISREG(st.st_mode) or path.name == ".env":
        raise RuntimeError("unsupported or private dirty path; preserve the checkout")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(st, os.fstat(fd)):
            raise RuntimeError("file replaced during fingerprinting")
        digest = hashlib.file_digest(stream, "sha256").digest()
        end = os.fstat(fd)
        if (end.st_size, end.st_ctime_ns) != (st.st_size, st.st_ctime_ns):
            raise RuntimeError("file changed during fingerprinting")
    return mode + digest


class Checkout:
    def __init__(self, c):
        self.root = Path(c["repo"]).resolve()
        self.git = str(c["git"])
        if not os.path.isabs(self.git):
            raise RuntimeError("git must be an absolute executable path")
        self.origin = c.get("origin", ORIGIN)
        self.timeout = int(c.get("git_timeout", 60))

    def _git(self, *args, missing=False):
        # A tool invoked from a hook may inherit an unrelated index or worktree.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
        try:
            with subprocess.Popen(
                [self.git, *args],
                cwd=self.root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as proc:
                try:
                    out, _ = proc.communicate(timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.communicate()
                    raise RuntimeError(f"git {args[0]} timed out") from None
        except OSError as exc:
            raise RuntimeError(f"cannot run git {args[0]}: {exc.strerror}") from None
        if missing and proc.returncode == 1:
            return None
        if proc.returncode:
            # Never relay stderr. It can contain credential-bearing URLs.
            raise RuntimeError(f"git {args[0]} failed (exit {proc.returncode})")
        return out

    def _root(self):
        path = self._git("rev-parse", "--show-toplevel").removesuffix(b"\n")
        if os.fsdecode(path) != str(self.root):
            raise RuntimeError("repo must be the checkout root")

    def check_origin(self):
        self._root()
        accepted = {ORIGIN, ORIGIN.removesuffix(".git")}
        if self.origin not in accepted:
            # Explicit local bare repository for offline integration tests only.
            if not os.path.isabs(self.origin):
                raise RuntimeError("invalid STDS origin")
            accepted = {self.origin}
        for opts in ((), ("--push",)):
            urls = self._git("remote", "get-url", *opts, "--all", "origin").splitlines()
            if len(urls) != 1 or os.fsdecode(urls[0]) not in accepted:
                raise RuntimeError("origin fetch and push URLs must both point only to STDS")

    def _identity(self):
        ref = self._git("symbolic-ref", "--quiet", "HEAD", missing=True)
        branch = os.fsdecode(ref.removeprefix(b"refs/heads/").rstrip(b"\n")) if ref else ""
        head = _sha(self._git("rev-parse", "--verify", "HEAD^{commit}").strip())
        return branch, head

    def _status(self):
        return self._git(
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )

    def snapshot(self):
        """Fingerprint HEAD, branch, staged entries and exact nonignored changes."""
        self._root()
        branch, head = self._identity()
        directory = Path(os.fsdecode(self._git("rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
        status = self._status()
        digest = hashlib.sha256()
        for data in (os.fsencode(branch), head.encode(), status, self._git("ls-files", "--stage", "-z")):
            _field(digest, data)
        try:
            for row in status.split(b"\0"):
                if not row:
                    continue
                rel = Path(os.fsdecode(row[3:]))
                if row[2:3] != b" " or not rel.parts or rel.is_absolute() or ".." in rel.parts:
                    raise RuntimeError("unexpected git status path")
                if row[1:2] == b"D" or row[:2] == b"D ":
                    # A deleted directory may now point outside the worktree.
                    # Git reports its replacement separately. Never traverse it.
                    _field(digest, b"deleted")
                    continue
                _field(digest, _working_file(self.root / rel))
        except OSError as exc:
            raise RuntimeError(f"unable to fingerprint changed files: {exc.strerror}") from None
        # The coordinator compares this display verbatim. For the fingerprint
        # above we always expand every file, even if the display groups a folder.
        files = self._git("status", "--short") if status else b""
        if self._identity() != (branch, head) or self._status() != status:
            raise RuntimeError("checkout changed while recording fingerprint")
        operation = any((directory / name).exists() for name in OPERATIONS)
        return {
            "branch": branch,
            "head": head,
            "clean": not status,
            "operation": operation,
            "fingerprint": digest.hexdigest(),
            "files": [line.decode("utf-8", "replace") for line in files.splitlines()],
        }

    def remote(self, branch):
        self.check_origin()
        ref = "refs/heads/" + branch
        self._git("check-ref-format", ref)
        lines = self._git("ls-remote", "--refs", "origin", ref).splitlines()
        if not lines:
            return None
        if len(lines) != 1 or lines[0].partition(b"\t")[2] != os.fsencode(ref):
            raise RuntimeError("ambiguous remote reference")
        return _sha(lines[0].partition(b"\t")[0])

    def _clean(self):
        snap = self.snapshot()
        if not snap["branch"] or not snap["clean"] or snap["operation"]:
            raise RuntimeError("checkout is dirty, detached or has an unfinished operation")
        return snap["branch"], snap["head"]

    def _fetch(self, branch):
        self.check_origin()
        remote = f"refs/remotes/origin/{branch}"
        self._git(
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--refmap=",
            "origin",
            f"refs/heads/{branch}:{remote}",
        )
        return _sha(self._git("rev-parse", "--verify", remote).strip())

    def _rules_at(self, sha):
        entry = self._git("ls-tree", "-z", sha, "--", RULES)
        return entry.startswith((b"100644 blob ", b"100755 blob "))

    def has_rules(self, readonly=False):
        if readonly:
            self.check_origin()
            cached = self._local("refs/remotes/origin/" + BASE)
            return cached is not None and self._rules_at(cached)
        return self._rules_at(self._fetch(BASE))

    def _local(self, ref):
        raw = self._git("rev-parse", "--verify", "--quiet", ref, missing=True)
        return _sha(raw.strip()) if raw else None

    def exists(self, branch):
        ref = _issue_ref(branch)
        return bool(self._local(ref) or self.remote(branch))

    def _fast_forward(self, branch, sha, before):
        local = self._local("refs/heads/" + branch)
        if local is None:
            raise RuntimeError("cannot fast-forward a missing local branch")
        if self._git("merge-base", "--is-ancestor", local, sha, missing=True) is None:
            raise RuntimeError("local branch has unpublished or divergent commits")
        if self._clean() != before:
            raise RuntimeError("checkout moved during preparation")
        if before[0] != branch:
            self._git("switch", "--no-overwrite-ignore", "--no-guess", branch)
        if self._clean() != (branch, local):
            raise RuntimeError("checkout changed before fast-forward")
        if local != sha:
            self._git("merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", sha)
        if self._clean() != (branch, sha):
            raise RuntimeError("checkout changed during fast-forward")

    def adopt(self, branch, sha):
        """Owner accepts a specific remote head, e.g. after GitHub Update branch."""
        _issue_ref(branch)
        before = self._clean()
        if self._fetch(branch) != sha:
            raise RuntimeError("remote branch is not at the requested SHA")
        self._fast_forward(branch, sha, before)
        if self.remote(branch) != sha or self._clean() != (branch, sha):
            raise RuntimeError("branch changed during adoption")
        return sha

    def start(self, branch):
        ref = _issue_ref(branch)
        before = self._clean()
        sha = self._fetch(BASE)
        if not self._rules_at(sha):
            raise RuntimeError(f"origin/{BASE} is missing {RULES}")
        if self._local(ref) or self.remote(branch):
            raise RuntimeError("issue branch already exists")
        self._fast_forward(BASE, sha, before)
        self._git("switch", "--no-overwrite-ignore", "--no-track", "-c", branch, sha)
        if self._clean() != (branch, sha):
            raise RuntimeError("checkout changed before initial push")
        self.check_origin()
        # An EMPTY expected value is a create-only compare-and-swap. Even an
        # existing ref that could be fast-forwarded must never be updated.
        result = self._git(
            "push",
            "--porcelain",
            "--no-follow-tags",
            "--no-recurse-submodules",
            f"--force-with-lease={ref}:",
            "origin",
            f"{sha}:{ref}",
        )
        if not any(line.startswith(b"*\t") for line in result.splitlines()):
            raise RuntimeError("remote did not create a new branch")
        self._git("branch", "--set-upstream-to=origin/" + branch, branch)
        if self.remote(branch) != sha or self._clean() != (branch, sha):
            raise RuntimeError("branch changed after initial push")
        return sha

    def switch(self, branch, sha):
        ref = _issue_ref(branch)
        before = self._clean()
        if not sha or self._local(ref) != sha or self.remote(branch) != sha:
            raise RuntimeError("saved SHA does not match both local and remote branch")
        if self._clean() != before:
            raise RuntimeError("checkout moved during resume")
        if before[0] != branch:
            self._git("switch", "--no-overwrite-ignore", "--no-guess", branch)
        if self.remote(branch) != sha or self._clean() != (branch, sha):
            raise RuntimeError("branch changed during resume")
