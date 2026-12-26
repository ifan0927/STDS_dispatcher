"""Runs as score-c or score-x, once per request, behind a private socket.

Reads {prompt, schema} on stdin, starts that account's own model CLI without tools in an empty
directory (the legacy lookup may read one source tree), and prints {ok}, {quota} or {bad}. It holds no GitHub, mail or dispatch credential.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

LIMIT = 290
# A score needs no tool at all. An unknown name fails under --strict-config instead of being ignored.
TOOLS = (
    "shell_tool", "unified_exec", "code_mode_host", "view_image", "browser_use", "computer_use", "apps",
    "plugins", "multi_agent", "image_generation", "hooks",
)  # fmt: skip
# Seen on usage or rate limits. Anything else counts as a failed attempt.
QUOTA = re.compile(
    r"(?i)usage limit|rate.?limit|hit your limit|limit reached|quota|too many requests|\b429\b|out of credits"
)


def legacy(model, prompt, schema, folder):
    """Look through the read-only copy of the old system. The only task with tools, and they only read."""
    source = Path(os.environ["LEGACY_DIR"])
    got = claude(model, prompt, schema, source, "Read,Grep,Glob")
    if "ok" in got:
        root = source.resolve()
        got["ok"]["points"] = [
            p
            for p in got["ok"]["points"]
            if (root / p["file"]).resolve().is_relative_to(root) and (root / p["file"]).is_file()
        ]
    return got


def claude(model, prompt, schema, folder, tools=""):
    args = [
        os.environ.get("CLAUDE_BIN", "claude"), "-p", "--safe-mode", "--tools", tools, "--strict-mcp-config",
        "--no-session-persistence", "--output-format", "json", "--json-schema", json.dumps(schema),
    ]  # fmt: skip
    p = run(args + (["--model", model] if model else []), prompt, folder)
    try:
        row = json.loads(p.stdout)
    except ValueError:
        return failed(p.stdout + p.stderr)
    if p.returncode or row.get("is_error"):
        return failed(str(row.get("result", "")) + p.stderr)
    value = row.get("structured_output")
    return {"ok": value if value is not None else json.loads(row["result"])}


def codex(model, prompt, schema, folder):
    Path(folder, "schema.json").write_text(json.dumps(schema))
    out = Path(folder, "answer.json")
    args = [
        os.environ.get("CODEX_BIN", "codex"), "exec", "--strict-config", "--ignore-user-config", "--sandbox", "read-only",
        "--skip-git-repo-check", *(x for name in TOOLS for x in ("--disable", name)), "--ephemeral", "--color", "never", "--output-schema", "schema.json", "-o", str(out),
    ]  # fmt: skip
    p = run(args + (["--model", model] if model else []) + ["-"], prompt, folder)
    if p.returncode or not out.exists() or not out.read_text().strip():
        return failed(p.stdout + p.stderr)
    return {"ok": json.loads(out.read_text())}


def run(args, prompt, folder):
    return subprocess.run(args, input=prompt, cwd=folder, capture_output=True, text=True, timeout=LIMIT)


def failed(text):
    if QUOTA.search(text):
        return {"quota": True}
    # The end of the output says why. Anything long enough to be a key is left out.
    last = " / ".join([x.strip() for x in text.splitlines() if x.strip()][-2:])
    last = re.sub(r"[A-Za-z0-9_+/=.-]{32,}", "…", last)[-200:]
    return {"bad": "模型執行失敗" + (f"：{last}" if last else "")}


def main():
    vendor = {"claude": claude, "codex": codex, "legacy": legacy}[sys.argv[1]]
    request = json.loads(sys.stdin.read())
    with tempfile.TemporaryDirectory(prefix="score-") as folder:
        try:
            return vendor(os.environ.get("SCORE_MODEL"), request["prompt"], request["schema"], folder)
        except subprocess.TimeoutExpired:
            return {"bad": "逾時"}
        except (ValueError, KeyError, OSError) as exc:
            return {"bad": type(exc).__name__}


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False))
