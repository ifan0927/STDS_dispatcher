"""Offline request/response fixtures for the STDS issue transport."""

import unittest
from copy import deepcopy
from unittest.mock import Mock

from issues import BOT, OWNER, REPO, Issues


def row(n=97, count=0):
    return dict(
        number=n,
        title="STDS",
        body=None,
        user={"login": OWNER},
        state="open",
        labels=[{"name": "ready"}],
        issue_dependencies_summary={"blocked_by": 0, "total_blocked_by": count},
    )


def connection(*items, next_page=None):
    return dict(
        nodes=list(items),
        pageInfo={"hasNextPage": next_page is not None, "endCursor": next_page},
        totalCount=len(items),
    )


def graph(n=97, **fields):
    return {"repository": {"issue": {"number": n, **fields}}}


class IssueTests(unittest.TestCase):
    def setUp(self):
        self.api = Issues()
        for name in ("get", "pages", "post", "delete", "graph"):
            setattr(self.api, name, Mock())

    def test_identity_verifies_both_sides(self):
        values = {"/user": {"login": BOT}, "": {"full_name": REPO, "default_branch": "dev"}}
        self.api.get.side_effect = values.__getitem__
        self.api.identity()
        values[""]["default_branch"] = "main"
        with self.assertRaises(RuntimeError):
            self.api.identity()
        values[""]["default_branch"] = "dev"
        values["/user"]["login"] = OWNER
        with self.assertRaises(RuntimeError):
            self.api.identity()

    def test_board_uses_total_blockers_and_ignores_prs(self):
        self.api.pages.side_effect = [
            [row(), dict(row(121), pull_request={}), row(98, 1)],
            [dict(row(93), repository_url="https://api.github.com/repos/" + REPO, state="closed")],
        ]
        board = self.api.board()
        self.assertEqual(set(board), {97, 98})
        self.assertEqual(board[97]["body"], "")
        self.assertEqual(board[97]["labels"], ["ready"])
        self.assertEqual(self.api.native(97), [])
        self.api.pages.assert_called_once_with("issues?state=open")
        self.assertEqual(self.api.native(98), [93])
        self.api.pages.assert_called_with("issues/98/dependencies/blocked_by")

    def test_missing_issue_or_pr(self):
        self.api.get.side_effect = [FileNotFoundError(), dict(row(), pull_request={}), row(97)]
        self.assertIsNone(self.api.issue(97))
        self.assertIsNone(self.api.issue(97))
        self.assertEqual(self.api.issue(97)["author"], OWNER)

    def test_external_and_truncated_blockers_fail(self):
        self.api.pages.return_value = [dict(row(1), repository_url="https://api.github.com/repos/a/b")]
        with self.assertRaises(ValueError):
            self.api.native(97)
        self.api.get.return_value = row(97, 1)
        self.api.issue(97)
        self.api.pages.return_value = []
        with self.assertRaises(RuntimeError):
            self.api.native(97)

    def test_ticket_cannot_be_reused_after_bot_relabel_or_removal(self):
        base = dict(
            id=100,
            event="labeled",
            label={"name": "ready"},
            created_at="2026-12-22T00:00:00Z",
            actor={"login": OWNER},
        )
        self.api.pages.return_value = [dict(base, id=101, label={"name": "bug"}), base]
        self.assertEqual(self.api.ticket(97), 100)
        for newer in (
            dict(base, id=102, event="unlabeled"),
            dict(base, id=103, actor={"login": BOT}),
            dict(base, id=104, actor=None),
        ):
            self.api.pages.return_value = [newer, base]
            self.assertIsNone(self.api.ticket(97))

    def test_owner_who_edited_issue_and_linked_pages(self):
        def link(n):
            return dict(number=n, repository={"nameWithOwner": REPO})

        self.api.graph.side_effect = [
            graph(editor={"login": OWNER}),
            graph(closedByPullRequestsReferences=connection(link(122), next_page="abc")),
            graph(closedByPullRequestsReferences=connection(link(120))),
        ]
        self.assertEqual(self.api.editor(97), OWNER)
        self.assertEqual(self.api.linked(97), [120, 122])
        self.assertEqual(self.api.graph.call_args.kwargs["cursor"], "abc")

    def test_only_matching_latest_closure_counts(self):
        pr = {
            "__typename": "PullRequest",
            "merged": True,
            "mergedBy": {"login": OWNER},
            "baseRefName": "dev",
            "repository": {"nameWithOwner": REPO},
        }
        for state, closer, valid in (
            ("CLOSED", pr, True),
            ("OPEN", pr, False),
            ("CLOSED", None, False),
            ("CLOSED", dict(pr, merged=False), False),
            ("CLOSED", dict(pr, mergedBy={"login": BOT}), False),
            ("CLOSED", dict(pr, baseRefName="other"), False),
            ("CLOSED", dict(pr, repository={"nameWithOwner": "example/STDS"}), False),
        ):
            with self.subTest(closer=closer, state=state):
                self.api.graph.return_value = graph(
                    93, state=state, timelineItems=connection({"closer": closer})
                )
                self.assertIs(self.api.merged(93), valid)
        for oid, valid in (("a", True), ("b", False)):
            closer = {
                "__typename": "Commit",
                "oid": oid,
                "associatedPullRequests": connection(dict(pr, mergeCommit={"oid": "a"})),
            }
            self.api.graph.return_value = graph(
                93, state="CLOSED", timelineItems=connection({"closer": closer})
            )
            self.assertIs(self.api.merged(93), valid)

    def test_no_label_creation_or_replacement(self):
        self.api.pages.return_value = [{"name": "in-progress"}]
        self.api.labels(97, {"ready", "bug"}, {"in-progress"})
        self.api.delete.assert_called_once_with("issues/97/labels/ready")
        self.api.post.assert_called_once_with("issues/97/labels", {"labels": ["in-progress"]})
        with self.assertRaises(RuntimeError):
            self.api.labels(97, {"in-progress"}, {"failed"})
        self.assertEqual(self.api.delete.call_count, 1)
        self.assertEqual(self.api.post.call_count, 1)

    def test_assignment_checks_the_result(self):
        self.api.post.return_value = {"assignees": [{"login": OWNER}]}
        self.api.assign(97, True)
        self.api.post.assert_called_once_with("issues/97/assignees", {"assignees": [OWNER]})
        self.api.delete.return_value = {"assignees": []}
        self.api.assign(97, False)
        self.api.delete.assert_called_once_with("issues/97/assignees", {"assignees": [OWNER]})
        self.api.post.return_value = {"assignees": []}
        with self.assertRaises(RuntimeError):
            self.api.assign(97, True)

    def test_full_edit_history_and_big_ids(self):
        stamp = "2026-12-22T00:00:00Z"
        owner_edit = dict(editor={"login": OWNER}, deletedAt=None)
        histories = [
            connection(owner_edit),
            connection(owner_edit, dict(owner_edit, editor={"login": BOT})),
            connection(dict(owner_edit, editor=None)),
            connection(dict(owner_edit, deletedAt=stamp)),
            connection(owner_edit, next_page="more"),
            None,
            connection(),
            dict(connection(owner_edit), totalCount=2),
        ]
        items = [
            dict(
                fullDatabaseId=str(8000000000 + idx),
                author={"login": OWNER},
                body="text",
                createdAt=stamp,
                lastEditedAt=stamp,
                editor={"login": OWNER},
                userContentEdits=deepcopy(edits),
            )
            for idx, edits in enumerate(histories)
        ]
        items.append(dict(items[0], fullDatabaseId="9000000000", lastEditedAt=None, editor=None))
        self.api.graph.return_value = graph(comments=connection(*reversed(items)))
        results = self.api.comments(97)
        self.assertEqual([r["edited"] for r in results], [False] + [True] * 7 + [False])
        self.assertEqual(results[0]["id"], 8000000000)
        self.assertIsInstance(results[0]["created"], int)
        self.assertEqual(results[0]["author"], OWNER)

    def test_post_normalization(self):
        self.api.post.return_value = dict(
            id=7000000000, created_at="2026-12-22T00:00:00Z", body="message", user={"login": BOT}
        )
        result = self.api.comment(97, "message")
        self.api.post.assert_called_once_with("issues/97/comments", {"body": "message"})
        self.assertEqual(result["id"], 7000000000)
        self.assertEqual(result["author"], BOT)
        self.assertFalse(result["edited"])


if __name__ == "__main__":
    unittest.main()
