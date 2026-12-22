"""STDS issue data and the permitted issue mutations: labels, comments and the owner as assignee."""

from datetime import datetime

from target import BASE, BOT, IDS, NAME, ORG, OWNER, REPO

MANAGED = {
    "ready",
    "in-progress",
    "needs-planning",
    "needs-owner",
    "waiting-deps",
    "in-review",
    "failed",
    "blocking",
}


def _repo(query):
    who = (
        "fragment Who on Actor { __typename login ... on User { databaseId } ... on Bot { databaseId } }"
    )
    return query.replace("@ORG", ORG).replace("@NAME", NAME) + (who if "...Who" in query else "")


EDITOR = _repo("""
query($number:Int!) {
  repository(owner:"@ORG",name:"@NAME") {
    issue(number:$number) { number editor { ...Who } }
  }
}""")
LINKS = _repo("""
query($number:Int!, $cursor:String) {
  repository(owner:"@ORG",name:"@NAME") {
    issue(number:$number) {
      number
      closedByPullRequestsReferences(first:100,after:$cursor,includeClosedPrs:true) {
        nodes { number repository { nameWithOwner } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}""")
CLOSURE = _repo("""
query($number:Int!) {
  repository(owner:"@ORG",name:"@NAME") {
    issue(number:$number) {
      number state
      timelineItems(last:1,itemTypes:[CLOSED_EVENT]) {
        nodes {
          ... on ClosedEvent {
            closer {
              __typename
              ... on PullRequest { ...Proof }
              ... on Commit {
                oid
                associatedPullRequests(first:100) {
                  nodes { ...Proof mergeCommit { oid } }
                }
              }
            }
          }
        }
      }
    }
  }
}
fragment Proof on PullRequest {
  number merged mergedBy { ...Who } baseRefName repository { nameWithOwner }
}""")
COMMENTS = _repo("""
query($number:Int!, $cursor:String) {
  repository(owner:"@ORG",name:"@NAME") {
    issue(number:$number) {
      number
      comments(first:100,after:$cursor) {
        nodes {
          fullDatabaseId body author { ...Who } createdAt lastEditedAt editor { ...Who }
          userContentEdits(first:100) {
            totalCount nodes { editor { ...Who } deletedAt }
            pageInfo { hasNextPage }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}""")


def _require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _login(user):
    """The name to compare with the configured accounts.

    GraphQL drops the "[bot]" suffix that REST keeps. Restore it, or a person could pose as the App.
    A released login can be taken by somebody else, so a known account must also have its number.
    """
    login = (user or {}).get("login")
    if not login:
        return None
    number = user.get("databaseId") or user.get("id")
    if IDS.get(login) and number != IDS[login]:
        return login + " (other account)"
    return login + "[bot]" if user.get("__typename") == "Bot" else login


def _author_only(comment):
    """A final owner edit must not mask an intermediate edit by another actor."""
    if comment["lastEditedAt"] is None:
        return True
    author = _login(comment["author"])
    history = comment.get("userContentEdits") or {}
    edits = history.get("nodes") or []
    return bool(
        author
        and _login(comment["editor"]) == author
        and edits
        and history.get("totalCount") == len(edits)
        and (history.get("pageInfo") or {}).get("hasNextPage") is False
        and all(e and e["deletedAt"] is None and _login(e["editor"]) == author for e in edits)
    )


def _owner_merge(pr, expected=None):
    return (
        (expected is None or pr["number"] == expected)
        and pr["merged"] is True
        and pr["repository"]["nameWithOwner"] == REPO
        and pr["baseRefName"] == BASE
        and _login(pr["mergedBy"]) == OWNER
    )


class Issues:
    """Mixin for the authenticated GitHub transport. All REST paths are repo-local."""

    def identity(self):
        _require(self.get("/user")["login"] == BOT, "gh must authenticate as " + BOT)
        repo = self.get("")
        _require(
            repo["full_name"] == REPO and repo["default_branch"] == BASE,
            "Unexpected repository or default branch",
        )

    def _read_issue(self, item):
        n = item["number"]
        # Only a known zero *total* can avoid a second request. Closed blockers
        # still need evidence of an owner merge, even if blocked_by is zero.
        summary = item.get("issue_dependencies_summary") or {}
        self.__dict__.setdefault("_blocker_counts", {})[n] = summary.get("total_blocked_by")
        return {
            "number": n,
            "title": item["title"],
            "body": item["body"] or "",
            "author": _login(item["user"]),
            "state": item["state"].lower(),
            "labels": [x["name"] for x in item["labels"]],
        }

    def board(self):
        self._blocker_counts = {}
        return {
            item["number"]: self._read_issue(item)
            for item in self.pages("issues?state=open")
            if "pull_request" not in item and item["state"] == "open"
        }

    def issue(self, n):
        try:
            item = self.get(f"issues/{n}")
        except FileNotFoundError:
            return None
        _require(item["number"] == n, "Unexpected issue number")
        return None if "pull_request" in item else self._read_issue(item)

    def _issue_query(self, n, query, **variables):
        data = self.graph(query, number=n, **variables)["repository"]["issue"]
        _require(data and data["number"] == n, "Missing or unexpected issue")
        return data

    def _issue_pages(self, n, query, field):
        seen, variables = set(), {}
        while True:
            result = self._issue_query(n, query, **variables)[field]
            yield from result["nodes"]
            page = result["pageInfo"]
            if not page["hasNextPage"]:
                return
            cursor = page["endCursor"]
            _require(cursor and cursor not in seen, "Incomplete issue pagination")
            seen.add(cursor)
            variables["cursor"] = cursor

    def editor(self, n):
        return _login(self._issue_query(n, EDITOR)["editor"])

    def native(self, n):
        total = getattr(self, "_blocker_counts", {}).get(n)
        if total == 0:
            return []
        rows = self.pages(f"issues/{n}/dependencies/blocked_by")
        blockers = set()
        for item in rows:
            if (
                item.get("repository_url") != f"https://api.github.com/repos/{REPO}"
                or "pull_request" in item
            ):
                raise ValueError(f"#{n} has an invalid or external blocker")
            blockers.add(item["number"])
        _require(total is None or len(blockers) == total, "Incomplete native dependencies")
        return sorted(blockers)

    def ticket(self, n):
        """Return the actor-verified, one-use REST event ID, not the label ID."""
        events = (
            e
            for e in self.pages(f"issues/{n}/events")
            if e["event"] in ("labeled", "unlabeled") and e["label"]["name"] == "ready"
        )
        last = max(events, key=lambda e: (e["created_at"], e["id"]), default=None)
        if last and last["event"] == "labeled" and _login(last["actor"]) == OWNER:
            return int(last["id"])
        return None

    def linked(self, n):
        numbers = []
        for pr in self._issue_pages(n, LINKS, "closedByPullRequestsReferences"):
            _require(pr["repository"]["nameWithOwner"] == REPO, "External linked PR")
            numbers.append(pr["number"])
        return sorted(set(numbers))

    def merged(self, n, expected=None):
        """Use the actual last close event. A cross-reference alone proves nothing."""
        issue = self._issue_query(n, CLOSURE)
        events = issue["timelineItems"]["nodes"]
        if issue["state"] != "CLOSED" or not events:
            return False
        closer = events[0]["closer"] or {}
        if closer.get("__typename") == "PullRequest":
            return _owner_merge(closer, expected)
        if closer.get("__typename") == "Commit":
            refs = closer.get("associatedPullRequests") or {}
            return any(
                (pr["mergeCommit"] or {}).get("oid") == closer["oid"] and _owner_merge(pr, expected)
                for pr in refs.get("nodes", [])
            )
        return False

    def label_names(self):
        return {item["name"] for item in self.pages("labels")}

    def labels(self, n, old, new):
        add, remove = (set(new) - set(old)) & MANAGED, (set(old) - set(new)) & MANAGED
        if add:
            _require(
                "ready" not in add and add <= self.label_names(), "Missing or unauthorized dispatch label"
            )
        path = f"issues/{n}/labels"
        for name in sorted(remove):
            try:
                self.delete(f"{path}/{name}")
            except FileNotFoundError:
                current = self.issue(n)
                _require(current and name not in current["labels"], "Cannot remove label")
        if add:
            self.post(path, {"labels": sorted(add)})

    def assign(self, n, on):
        """GitHub ignores an assignee it does not accept, so check the result."""
        change = self.post if on else self.delete
        row = change(f"issues/{n}/assignees", {"assignees": [OWNER]}) or {}
        found = OWNER in [_login(user) for user in row.get("assignees") or []]
        _require(found is on, "Assignee not updated")

    def comments(self, n):
        records = [
            {
                "id": int(row["fullDatabaseId"]),
                "body": row["body"],
                "author": _login(row["author"]),
                "created": int(datetime.fromisoformat(row["createdAt"]).timestamp()),
                "edited": not _author_only(row),
            }
            for row in self._issue_pages(n, COMMENTS, "comments")
        ]
        return sorted(records, key=lambda row: (row["created"], row["id"]))

    def comment(self, n, text):
        row = self.post(f"issues/{n}/comments", {"body": text})
        _require(
            _login(row["user"]) == BOT and row["body"] == text,
            "Unexpected comment result; reconcile before retrying",
        )
        return {
            "id": int(row["id"]),
            "body": text,
            "author": BOT,
            "edited": False,
            "created": int(datetime.fromisoformat(row["created_at"]).timestamp()),
        }
