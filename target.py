"""The one repository, branch and accounts this installation works for.

Set by the environment (deploy/*/environment) so a rehearsal can point at a sandbox repository.
"""

import os
import re


def _read(name, default, pattern):
    value = os.environ.get("STDS_" + name, default)
    if not re.fullmatch(pattern, value):
        raise RuntimeError("Invalid STDS_" + name)
    return value


_LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
REPO = _read("REPO_SLUG", "ifan0927/STDS", _LOGIN + r"/[A-Za-z0-9_.-]{1,100}")
BASE = _read("BASE", "dev", r"[A-Za-z0-9_-]{1,60}")
OWNER = _read("OWNER", "ifan0927", _LOGIN)
BOT = _read("BOT", "ifan0927-bot", _LOGIN)
APP = _read("APP", "stds-flow", _LOGIN) + "[bot]"  # REST spelling; see issues._login
# Account numbers survive a renamed login. 0 means "not checked".
IDS = {OWNER: int(_read("OWNER_ID", "0", r"[0-9]{1,12}")), BOT: int(_read("BOT_ID", "0", r"[0-9]{1,12}"))}
ORG, NAME = REPO.split("/")
ORIGIN = f"https://github.com/{REPO}.git"
