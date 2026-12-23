"""Offline GitHub fixtures for PR review and promotion policy."""

import copy
import unittest

from pulls import BOT, MARK_READY, PR_QUERY, REPO, REVIEW_QUERY, Pulls

SHA = "a" * 40
BRANCH = "issue/97-01234567"
WHEN = "2026-12-22T02:04:05Z"


def conn(nodes, next_cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": bool(next_cursor), "endCursor": next_cursor}}


def review(i, state="COMMENTED", **changes):
    row = dict(
        fullDatabaseId=str(i),
        state=state,
        author={"login": "ifan0927"},
        commit={"oid": SHA},
        submittedAt=WHEN,
        body="/prototype-ok",
        lastEditedAt=None,
    )
    return {**row, **changes}


def workflow(i, path):
    return dict(
        id=i,
        path=".github/workflows/" + path,
        run_number=1,
        run_attempt=1,
        head_sha=SHA,
        head_branch=BRANCH,
        head_repository={"full_name": REPO},
        created_at=WHEN,
        event="pull_request",
        status="completed",
        conclusion="success",
        pull_requests=[],
    )  # same-repo PRs can have empty association lists


def job(i, name, outcome="success", attempt=1):
    return dict(
        name=name,
        head_sha=SHA,
        run_attempt=attempt,
        run_id=i,
        id=i * 1000 + attempt * 10 + len(name),
        status="completed",
        conclusion=outcome,
    )


class Fake(Pulls):
    def __init__(self):
        self.p = dict(
            id="PR_1",
            number=121,
            state="OPEN",
            isDraft=True,
            mergeable="MERGEABLE",
            createdAt=WHEN,
            headRefName=BRANCH,
            headRefOid=SHA,
            headRepository={"nameWithOwner": REPO},
            repository={"nameWithOwner": REPO},
            baseRefName="dev",
            author={"login": BOT},
            mergedBy=None,
            body="Closes #97",
        )
        self.links = {None: conn([dict(number=97, repository={"nameWithOwner": REPO})])}
        self.review_pages = {None: conn([])}
        self.runs = [workflow(1, "ci.yml"), workflow(2, "pr-checks.yml")]
        self.jobs = {1: [job(1, "快段"), job(1, "慢段")], 2: [job(2, "PR 層級檢查")]}
        self.listed = []
        self.promoted = []
        self.mutation_sha = SHA
        self.after_fetch = None

    def graph(self, query, **v):
        if query == MARK_READY:
            self.promoted.append(v["pr"])
            self.p["isDraft"] = False
            return {
                "markPullRequestReadyForReview": {
                    "pullRequest": {
                        "id": self.p["id"],
                        "state": "OPEN",
                        "isDraft": False,
                        "headRefOid": self.mutation_sha,
                    }
                }
            }
        if v["number"] != 121:
            raise AssertionError("Expected PR #121")
        cursor = v.get("cursor")
        pr = copy.deepcopy(self.p)
        if query == PR_QUERY:
            pr["closingIssuesReferences"] = self.links[cursor]
        elif query == REVIEW_QUERY:
            pr["reviews"] = self.review_pages[cursor]
        else:
            raise AssertionError(query)
        return {"repository": {"pullRequest": pr}}

    def pages(self, path, key=None):
        if path.startswith("pulls?"):
            self.request = path
            return self.listed
        if path == f"actions/runs?head_sha={SHA}&event=pull_request" and key == "workflow_runs":
            return copy.deepcopy(self.runs)
        if path.endswith("/jobs?filter=all") and key == "jobs":
            if self.after_fetch:
                fn, self.after_fetch = self.after_fetch, None
                fn()
            return self.jobs[int(path.split("/")[2])]
        raise AssertionError((path, key))


class PullTests(unittest.TestCase):
    def setUp(self):
        self.gh = Fake()

    def checks(self):
        return self.gh.checks(121, SHA)

    def test_closed_merged_head_and_link_pagination(self):
        self.gh.p.update(state="MERGED", mergedBy={"login": "ifan0927"}, isDraft=False)
        self.gh.links["second"] = self.gh.links[None]
        self.gh.links[None] = conn(
            [dict(number=20, repository={"nameWithOwner": "other/repo"})], "second"
        )
        p = self.gh.pr(121)
        self.assertEqual((p["linked"], p["sha"], p["state"], p["by"]), ([97], SHA, "merged", "ifan0927"))

    def test_fork_and_wrong_base_rejected(self):
        for changes in (
            dict(headRepository={"nameWithOwner": "fork/STDS"}),
            dict(baseRefName="other"),
            dict(headRepository=None),
            dict(headRefOid="bad"),
            dict(number=122),
        ):
            gh = Fake()
            gh.p.update(changes)
            with self.assertRaises(RuntimeError):
                gh.pr(121)

    def test_by_branch_and_unknown_origin(self):
        pr = dict(
            number=121,
            state="open",
            head={"ref": BRANCH, "repo": {"full_name": REPO}},
            base={"ref": "dev"},
        )
        self.gh.listed = [
            pr,
            dict(pr, number=10, state="closed"),
            dict(pr, head={"repo": None, "ref": BRANCH}),
        ]
        self.assertEqual(self.gh.by_branch(BRANCH), [121])
        self.assertIn("head=ifan0927%3Aissue%2F97-01234567", self.gh.request)

    def test_reviews_are_raw_signals_with_full_ids_and_edit_provenance(self):
        self.gh.review_pages = {
            None: conn([review(6000000001, lastEditedAt=WHEN)], "second"),
            "second": conn(
                [review(4, "PENDING", commit=None, submittedAt=None), review(8, "DISMISSED"), review(7)]
            ),
        }
        rows = self.gh.reviews(121)
        self.assertEqual([r["id"] for r in rows], [4, 7, 8, 6000000001])
        self.assertEqual((rows[0]["submitted"], rows[0]["sha"]), (0, None))
        self.assertEqual(rows[1]["state"], "COMMENTED")
        self.assertEqual(rows[1]["sha"], SHA)
        self.assertEqual(rows[1]["author"], "ifan0927")
        self.assertTrue(rows[1]["submitted"] > 0)
        self.assertFalse(rows[1]["edited"])
        self.assertTrue(rows[-1]["edited"])
        self.assertEqual(rows[2]["state"], "DISMISSED")

    def test_ready_verifies_all_jobs_and_is_idempotent(self):
        self.assertEqual(self.checks()["status"], "green")
        self.gh.ready(121, SHA)
        self.gh.ready(121, SHA)
        self.assertEqual(self.gh.promoted, ["PR_1"])

    def test_slow_job_failure_counts_even_if_fast_passes(self):
        self.gh.runs[0]["conclusion"] = "failure"
        self.gh.jobs[1][1]["conclusion"] = "failure"
        status = self.checks()
        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["failed"], ["慢段"])
        self.assertEqual(status["key"], self.checks()["key"])
        with self.assertRaises(RuntimeError):
            self.gh.ready(121)
        self.assertFalse(self.gh.promoted)

    def test_partial_retry_and_duplicate_attempts(self):
        self.gh.runs[0]["run_attempt"] = 2
        self.gh.jobs[1][1]["conclusion"] = "failure"
        self.assertEqual(self.checks()["status"], "missing")
        self.gh.jobs[1].insert(0, job(1, "慢段", "success", attempt=2))
        self.assertEqual(self.checks()["status"], "green")
        self.gh.jobs[1].append(dict(self.gh.jobs[1][0], id=700))
        self.assertEqual(self.checks()["status"], "missing")

    def test_untrusted_suites_cannot_fill_missing_result(self):
        for data in [
            dict(path="different"),
            dict(head_sha="b" * 40),
            dict(head_branch="other"),
            dict(event="workflow_dispatch"),
            dict(head_repository=None),
            dict(created_at="2026-10-01T00:00:00Z"),
            dict(pull_requests=[{"number": 122}]),
            dict(pull_requests=[{"number": 121, "base": {"ref": "main"}}]),
        ]:
            with self.subTest(data=data):
                gh = Fake()
                gh.runs[0].update(data)
                self.assertEqual(gh.checks(121, SHA)["status"], "missing")

    def test_skipped_cancelled_and_absent_jobs_cannot_pass(self):
        self.gh.jobs[1].pop()
        self.assertEqual(self.checks()["status"], "missing")
        self.gh.jobs[1].append(job(1, "慢段", "skipped"))
        self.assertEqual(self.checks()["status"], "skipped")
        self.gh.runs[0]["conclusion"] = "cancelled"
        self.assertEqual(self.checks()["status"], "skipped")

    def test_edit_rechecks_only_latest_pr_workflow(self):
        self.gh.runs.append(dict(self.gh.runs[1], id=3, run_number=2, status="queued", conclusion=None))
        self.assertEqual(self.checks()["status"], "pending")
        self.gh.runs[2].update(status="completed", conclusion="failure")
        self.gh.jobs[3] = [job(3, "PR 層級檢查", "failure")]
        self.assertEqual(self.checks()["failed"], ["PR 層級檢查"])

    def test_workflow_restarted_during_read(self):
        self.gh.after_fetch = lambda: self.gh.runs[0].update(run_attempt=2, status="queued")
        self.assertEqual(self.checks()["status"], "pending")

    def test_ready_rejects_moved_head_and_wrong_author(self):
        for data in [dict(headRefOid="b" * 40), dict(author={"login": "ifan0927"})]:
            gh = Fake()
            gh.p.update(data)
            with self.assertRaises(RuntimeError):
                gh.ready(121, SHA)
            self.assertEqual(gh.promoted, [])
        self.gh.after_fetch = lambda: self.gh.p.update(headRefOid="c" * 40)
        with self.assertRaises(RuntimeError):
            self.gh.ready(121, SHA)
        self.assertEqual(self.gh.promoted, [])

    def test_mutation_response_checked_for_races(self):
        self.gh.mutation_sha = "d" * 40
        with self.assertRaises(RuntimeError):
            self.gh.ready(121, SHA)


if __name__ == "__main__":
    unittest.main()
