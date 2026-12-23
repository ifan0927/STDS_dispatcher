"""Narrow transport for the STDS bot. Never interprets text as argv or a shell command."""

import json
import os
import subprocess
from urllib.parse import quote

from issues import Issues
from pulls import Pulls
from target import BASE, BOT, OWNER, REPO

__all__ = ["Api", "GitHub", "BOT", "OWNER", "REPO"]


class Api(Issues, Pulls):
    """Everything above the transport. Subclasses provide _request(method, path, payload)."""

    def graph(self, query, **variables):
        result = self._request("POST", "/graphql", {"query": query, "variables": variables})
        if not isinstance(result, dict) or result.get("errors") or not result.get("data"):
            raise RuntimeError("Incomplete GitHub GraphQL response")
        return result["data"]

    def get(self, path):
        return self._request("GET", path)

    def post(self, path, payload):
        return self._request("POST", path, payload)

    def delete(self, path, payload=None):
        return self._request("DELETE", path, payload)

    def pages(self, path, key=None):
        rows = []
        for page in range(1, 101):
            value = self.get(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
            if key and (not isinstance(value, dict) or key not in value):
                raise RuntimeError("Missing GitHub page data")
            items = value[key] if key else value
            if not isinstance(items, list):
                raise RuntimeError("Incomplete GitHub page")
            rows.extend(items)
            if len(items) < 100:
                if key and value.get("total_count", 0) > len(rows):
                    raise RuntimeError("GitHub truncated results")
                return rows
        raise RuntimeError("Excessive GitHub pagination")

    def exists(self, path):
        try:
            row = self.get("contents/" + quote(path, safe="/") + "?ref=" + BASE)
            return isinstance(row, dict) and row.get("type") == "file"
        except FileNotFoundError:
            return False


class GitHub(Api):
    def __init__(self, config):
        self.c = config
        self.verified = False

    def _request(self, method, path, payload=None):
        is_graph = path == "/graphql"
        if method != "GET" and (not is_graph or not payload["query"].lstrip().startswith("query")):
            if not self.verified:
                raise RuntimeError("Refusing mutation before verifying bot identity")
        if path.startswith("/") and path not in ("/user", "/graphql"):
            raise ValueError("Unexpected absolute GitHub API path")
        target = path[1:] if path.startswith("/") else ("repos/" + REPO + ("/" + path if path else ""))
        args = [self.c["gh"], "api", "--hostname", "github.com", "--method", method, target]
        data = None
        if payload is not None:
            args.extend(["--input", "-"])
            data = json.dumps(payload).encode()
        try:
            p = subprocess.run(
                args,
                cwd=self.c["repo"],
                input=data,
                capture_output=True,
                timeout=35,
                env={
                    **os.environ,
                    "GH_PROMPT_DISABLED": "1",
                    "GH_HOST": "github.com",
                    "GH_NO_UPDATE_NOTIFIER": "1",
                },
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("GitHub API timeout; recheck before retry") from None
        if p.returncode:
            if b"HTTP 404" in p.stderr:
                raise FileNotFoundError("GitHub object not found")
            raise RuntimeError("GitHub API failure on " + method + " " + target.split("?")[0])
        return json.loads(p.stdout) if p.stdout.strip() else None

    def identity(self):
        self.verified = False
        super().identity()
        self.verified = True
