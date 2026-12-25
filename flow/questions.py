#!/usr/bin/env python3
"""Agents in the target checkout cannot ask through a dialog. Runs on the implementation host.

Nobody watches Paseo during a run. A question there stays pending after the turn, and a pending question
keeps the checkout from every other issue. Without the tool, a worker writes its question in its reply.

Both settings are local files in the checkout that git does not list, so they apply only there.
"""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

CLAUDE, CLAUDE_TOOL = ".claude/settings.local.json", "AskUserQuestion"
CODEX, CODEX_TOOL = ".codex/config.toml", "request_user_input_async"
OFF = "[tools.experimental_request_user_input]\nenabled = false\n"


def _run(repo, *args):
    try:
        p = subprocess.run(
            args, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{args[0]} unavailable or timed out") from None
    if p.returncode:
        raise RuntimeError(f"{' '.join(args[:3])} failed ({p.returncode})")
    return p.stdout


def _read(path):
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _claude(text):
    """The settings text with the tool denied. Everything else in the file stays."""
    data = json.loads(text or "{}")
    deny = data.setdefault("permissions", {}).setdefault("deny", [])
    if CLAUDE_TOOL in deny:
        return text
    deny.append(CLAUDE_TOOL)
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _codex(text):
    def off(source):
        tool = tomllib.loads(source).get("tools", {}).get("experimental_request_user_input", {})
        return tool.get("enabled") is False

    if off(text):
        return text
    new = f"{text.rstrip()}\n\n{OFF}".lstrip()
    if not off(new):
        raise ValueError("the setting has another value")
    return new


def write(repo):
    """Both files, or neither: every problem is found before the first write."""
    repo, new = Path(repo), {}
    if _run(repo, "git", "ls-files", CLAUDE, CODEX):
        raise RuntimeError(f"{CLAUDE} or {CODEX} is tracked by git, change it there")
    for name, edit in ((CLAUDE, _claude), (CODEX, _codex)):
        old = _read(repo / name)
        try:
            text = edit(old)
        except (ValueError, AttributeError, TypeError) as exc:
            raise RuntimeError(f"cannot add the setting to {repo / name}: {exc}") from None
        if text != old:
            new[repo / name] = text
    exclude = repo / _run(repo, "git", "rev-parse", "--git-path", "info/exclude").strip()
    old = _read(exclude)
    lines = [x for x in ("/" + CLAUDE, "/" + CODEX) if x not in old.splitlines()]
    if lines:  # first, so that the checkout never looks dirty to the flow
        new = {exclude: "\n".join([*old.splitlines(), *lines]) + "\n", **new}
    for path, text in new.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def off(repo):
    """Whether the tool is really gone. Codex is asked for the tools it would show to each of its models:
    that also covers a version that does not know the setting and a checkout that it does not trust.
    No model is called."""
    repo = Path(repo)
    try:
        claude = CLAUDE_TOOL in json.loads(_read(repo / CLAUDE))["permissions"]["deny"]
    except (ValueError, KeyError, TypeError):
        claude = False
    try:
        models = [m["slug"] for m in json.loads(_run(repo, "codex", "debug", "models"))["models"]]
        shown = [
            _run(repo, "codex", "-c", f"model={json.dumps(m)}", "debug", "prompt-input", "x")
            for m in models
        ]
        codex = bool(shown) and not any(f'"name": "{CODEX_TOOL}"' in x for x in shown)
    except (RuntimeError, ValueError, KeyError, TypeError):
        codex = False
    return {"claude": claude, "codex": codex}


if __name__ == "__main__":
    os.umask(0o077)
    try:
        write(tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["repo"])
    except (RuntimeError, OSError, KeyError, ValueError) as exc:
        print("Agents can still ask through a dialog:", exc, file=sys.stderr)
        sys.exit(1)
