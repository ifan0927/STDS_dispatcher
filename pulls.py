"""STDS pull request adapter. The only mutations switch an eligible PR between draft and ready."""

import re
from datetime import datetime
from urllib.parse import urlencode

from issues import _login, _repo
from target import BASE, BOT, ORG, OWNER, REPO

WORKFLOWS = {
    ".github/workflows/ci.yml": ("快段", "慢段"),
    ".github/workflows/pr-checks.yml": ("PR 層級檢查",),
}
PR_QUERY = _repo("""
query($number:Int!, $cursor:String) {
  repository(owner:"@ORG",name:"@NAME") {
    pullRequest(number:$number) {
      id number state isDraft mergeable createdAt headRefOid headRefName baseRefName
      headRepository { nameWithOwner }
      repository { nameWithOwner }
      author { ...Who } mergedBy { ...Who } body
      closingIssuesReferences(first:100,after:$cursor) {
        nodes { number repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}""")
REVIEW_QUERY = _repo("""
query($number:Int!, $cursor:String) {
  repository(owner:"@ORG",name:"@NAME") {
    pullRequest(number:$number) {
      number
      reviews(first:100,after:$cursor) {
        nodes {
          fullDatabaseId author { ...Who } commit { oid } state body
          submittedAt lastEditedAt
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}""")
MARK_READY = """
mutation($pr:ID!) {
  markPullRequestReadyForReview(input:{pullRequestId:$pr}) {
    pullRequest { id isDraft headRefOid state }
  }
}"""

MARK_DRAFT = """
mutation($pr:ID!) {
  convertPullRequestToDraft(input:{pullRequestId:$pr}) {
    pullRequest { id isDraft headRefOid state }
  }
}"""


def _require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _time(value):
    return int(datetime.fromisoformat(value).timestamp()) if value else 0


def _result(status, failed=(), key=""):
    return {"status": status, "failed": list(failed), "key": key}


class Pulls:
    """Mixin for a client with graph(query, **variables) and pages(path, key=None)."""

    def _pr_connection(self, number, query, field):
        _require(type(number) is int and number > 0, "Invalid PR number")
        variables = {"number": number}
        items, seen = [], set()
        first = None
        while True:
            result = self.graph(query, **variables)
            pr = result["repository"]["pullRequest"]
            _require(pr and pr["number"] == number, "PR not found")
            if first is None:
                first = pr
            _require(pr.get("headRefOid") == first.get("headRefOid"), "PR changed during paging")
            items.extend(pr[field]["nodes"])
            page = pr[field]["pageInfo"]
            if not page["hasNextPage"]:
                return first, items
            cursor = page["endCursor"]
            _require(cursor and cursor not in seen, "Incomplete PR pagination")
            seen.add(cursor)
            variables["cursor"] = cursor

    def pr(self, number):
        p, issues = self._pr_connection(number, PR_QUERY, "closingIssuesReferences")
        _require(
            p["repository"]["nameWithOwner"] == REPO
            and (p["headRepository"] or {}).get("nameWithOwner") == REPO
            and p["baseRefName"] == BASE,
            "Unexpected PR origin or base",
        )
        _require(
            p["state"] in ("OPEN", "MERGED", "CLOSED")
            and type(p["isDraft"]) is bool
            and p["headRefName"]
            and re.fullmatch("[0-9a-f]{40}", p["headRefOid"]),
            "Incomplete PR metadata",
        )
        return {
            "number": number,
            "node": p["id"],
            "state": p["state"].lower(),
            "draft": p["isDraft"],
            "conflict": p["state"] == "OPEN" and p["mergeable"] == "CONFLICTING",
            "by": _login(p["mergedBy"]),
            "sha": p["headRefOid"],
            "branch": p["headRefName"],
            "created": _time(p["createdAt"]),
            "author": _login(p["author"]),
            "body": p["body"] or "",
            "linked": sorted({x["number"] for x in issues if x["repository"]["nameWithOwner"] == REPO}),
        }

    def by_branch(self, branch):
        query = urlencode({"head": ORG + ":" + branch, "base": BASE, "state": "open"})
        return [
            p["number"]
            for p in self.pages("pulls?" + query)
            if p["state"] == "open"
            and p["head"]["ref"] == branch
            and (p["head"]["repo"] or {}).get("full_name") == REPO
            and p["base"]["ref"] == BASE
        ]

    def reviews(self, number):
        _, rows = self._pr_connection(number, REVIEW_QUERY, "reviews")
        records = [
            {
                "id": int(r["fullDatabaseId"]),
                "author": _login(r["author"]),
                "sha": (r["commit"] or {}).get("oid"),
                "state": r["state"],
                "body": r["body"] or "",
                "submitted": _time(r["submittedAt"]),
                "edited": r["lastEditedAt"] is not None,
            }
            for r in rows
        ]
        return sorted(records, key=lambda r: (r["submitted"], r["id"]))

    def _workflows(self, pr):
        """Pick the newest invocation per workflow; a rerun does not change run_number."""
        path = f"actions/runs?head_sha={pr['sha']}&event=pull_request"
        current = {}
        for r in self.pages(path, "workflow_runs"):
            workflow = r["path"]
            if (
                workflow not in WORKFLOWS
                or r["event"] != "pull_request"
                or r["head_sha"] != pr["sha"]
                or r["head_branch"] != pr["branch"]
                or (r["head_repository"] or {}).get("full_name") != REPO
                or _time(r["created_at"]) < pr["created"]
            ):
                continue
            # GitHub sometimes omits the PR association even for a same-repo PR.
            # If supplied, it must agree with the exact branch, repo and SHA above.
            if r["pull_requests"] and not any(
                p["number"] == pr["number"] and p["base"]["ref"] == BASE for p in r["pull_requests"]
            ):
                continue
            rank = (r["run_number"], r["id"], r["run_attempt"])
            if workflow not in current or rank > current[workflow][0]:
                current[workflow] = (rank, r["status"], r["conclusion"])
        return current

    def checks(self, number, sha, states=("open",)):
        pr = self.pr(number)
        _require(pr["sha"] == sha and pr["state"] in states, "PR closed or HEAD changed")
        runs = self._workflows(pr)
        missing = set(runs) != set(WORKFLOWS)
        pending = skipped = False
        failed, keys = [], []
        for path, ((_, run_id, attempt), status, conclusion) in runs.items():
            if status != "completed":
                pending = True
                continue
            if conclusion in ("cancelled", "skipped", "neutral", "action_required", "stale"):
                skipped = True
                continue
            names = WORKFLOWS[path]
            # A failed-jobs-only rerun retains successful siblings from earlier attempts.
            jobs = {}
            for j in self.pages(f"actions/runs/{run_id}/jobs?filter=all", "jobs"):
                name = j["name"]
                if name not in names or j["run_id"] != run_id or j["head_sha"] != sha:
                    continue
                a = j["run_attempt"]
                if a > attempt:
                    return _result("pending")  # a new attempt appeared mid-read
                if name not in jobs or a > jobs[name]["run_attempt"]:
                    jobs[name] = j
                elif a == jobs[name]["run_attempt"] and j["id"] != jobs[name]["id"]:
                    return _result("missing")  # ambiguous duplicate job name
            for name in names:
                j = jobs.get(name)
                if not j or (j["run_attempt"] != attempt and j["conclusion"] != "success"):
                    missing = True
                elif j["status"] != "completed":
                    pending = True
                elif j["conclusion"] in ("failure", "timed_out"):
                    failed.append(name)
                    keys.append(f"{run_id}/{attempt}/{j['id']}")
                elif j["conclusion"] != "success":
                    skipped = True
            if conclusion != "success" and not any(n in failed for n in names):
                missing = True
            if not any(j["run_attempt"] == attempt for j in jobs.values()):
                missing = True
        if pending:
            return _result("pending")
        if skipped:
            return _result("skipped")
        if missing:
            return _result("missing")
        if self._workflows(pr) != runs:
            return _result("pending")
        if failed:
            return _result("failed", sorted(failed), sha + ":" + ",".join(sorted(keys)))
        return _result("green")

    def ready(self, number, expected_sha=None):
        p = self.pr(number)
        _require(
            p["state"] == "open"
            and p["author"] == BOT
            and (expected_sha is None or p["sha"] == expected_sha),
            "Unexpected PR before ready",
        )
        if not p["draft"]:
            return
        _require(self.checks(number, p["sha"])["status"] == "green", "Not all PR jobs succeeded")
        fresh = self.pr(number)
        _require(fresh == p, "PR changed during checks")
        updated = self.graph(MARK_READY, pr=p["node"])["markPullRequestReadyForReview"]["pullRequest"]
        # The mutation does not accept expectedHeadOid. Detect a concurrent update.
        _require(
            updated["id"] == p["node"]
            and updated["headRefOid"] == p["sha"]
            and updated["isDraft"] is False
            and updated["state"] == "OPEN",
            "Unexpected PR after ready; verify on GitHub",
        )

    def request(self, number):
        """Put the PR on the owner's review list, also when an earlier review was already given."""
        p = self.pr(number)
        _require(p["author"] == BOT, "Unexpected PR before the review request")
        if p["state"] == "open":
            row = self.post(f"pulls/{number}/requested_reviewers", {"reviewers": [OWNER]}) or {}
            _require(
                OWNER in [_login(x) for x in row.get("requested_reviewers") or []],
                "Reviewer not requested",
            )

    def draft(self, number):
        """Take a PR back from formal review. Repeating it is harmless."""
        p = self.pr(number)
        _require(p["state"] == "open" and p["author"] == BOT, "Unexpected PR before draft")
        if p["draft"]:
            return
        updated = self.graph(MARK_DRAFT, pr=p["node"])["convertPullRequestToDraft"]["pullRequest"]
        _require(
            updated["id"] == p["node"] and updated["isDraft"] is True and updated["state"] == "OPEN",
            "Unexpected PR after draft; verify on GitHub",
        )
