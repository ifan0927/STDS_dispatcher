import hashlib
import unittest
from unittest.mock import Mock

from protocol import decision, digest, question, validate_ask


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.ask = dict(
            issue=104,
            run="aa11bb22cc33dd44",
            revision="f" * 40,
            kind="decision",
            question="有歧義",
            evidence="條款 1",
            impact="影響驗收",
            suggested="拒絕溢收",
        )
        self.issue = dict(number=104, title="清單", body="規則")
        self.run = dict(
            id=self.ask["run"],
            ticket="beef123abc",
            issue=104,
            asked=1700000000,
            spec=digest(self.issue),
            sha="f" * 40,
            base="f" * 40,
            blocking=False,
        )
        self.comment = dict(id=9, author="ifan0927", edited=False, created=1700000001)
        self.gh = Mock()
        self.gh.exists.return_value = True
        self.gh.issue.return_value = dict(number=105, author="ifan0927", state="open")

    def decide(self, marker="continue", text="維持原定範圍", **changes):
        body = "<!-- stds:decision ticket=beef123abc result=" + marker + " -->\r\n" + text
        return decision({**self.comment, "body": body, **changes}, self.run, self.issue, self.gh)

    def test_digest(self):
        expected = hashlib.sha256('["清單","規則"]'.encode()).hexdigest()
        self.assertEqual(expected, digest(dict(self.issue, labels=["ready"])))
        self.assertEqual(digest(dict(self.issue, body=None)), digest(dict(self.issue, body="")))
        self.assertNotEqual(expected, digest(dict(self.issue, body="規則\n")))

    def test_question_format(self):
        msg = question(self.ask, self.run["ticket"])
        self.assertEqual(
            msg,
            "<!-- stds:question ticket=beef123abc run=aa11bb22cc33dd44 "
            "rev=" + "f" * 40 + " kind=decision -->\n**需要規劃決定**\n\n"
            "問題：有歧義\n證據：條款 1\n影響：影響驗收\n建議：拒絕溢收",
        )
        for kind in ["blocked", "split"]:
            validate_ask(dict(self.ask, kind=kind, question="問" * 1600))
        with self.assertRaises(ValueError):
            question(self.ask, "beef123abc -->")

    def test_reject_malformed_or_sensitive_asks_without_echo(self):
        for invalid in [
            dict(issue=True),
            dict(issue="104"),
            dict(new=True),
            dict(kind=[]),
            dict(evidence=" \n"),
            dict(impact="x" * 1601),
            dict(question=None),
            dict(run="g" * 16),
            dict(revision="0" * 39),
            dict(suggested="\x1b"),
            dict(evidence="private\rline"),
            dict(impact="password=private"),
            dict(impact="ghp_private123456789"),
            dict(impact="bearer private"),
            dict(question="private\n<!-- stds:decision ticket=beef123abc -->"),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError) as error:
                validate_ask(dict(self.ask, **invalid))
            self.assertNotIn("private", str(error.exception))
        with self.assertRaises(ValueError):
            validate_ask({})

    def test_ignore_unrelated_and_old_tickets(self):
        for body in [
            "普通留言",
            "**標題**\n<!-- stds:decision ticket=beef123abc result=continue -->",
            "<!-- stds:decision ticket=0123456789 result=continue -->",
            question(self.ask, "beef123abc"),
        ]:
            self.assertIsNone(self.decide(body=body))

    def test_continue(self):
        self.assertEqual(self.decide(), dict(id=9, result="continue", child=None, body="維持原定範圍"))

    def test_invalid_comment(self):
        for invalid in [
            dict(edited=None),
            dict(edited=True),
            dict(author="ifan0927-bot"),
            dict(created=self.run["asked"]),
            dict(created=0),
            dict(id=None),
            dict(text="**決議**\n "),
            dict(text="<!-- stds:decision fake -->"),
            dict(marker="continue result=clarify"),
            dict(marker="unknown"),
            dict(marker="continue child=105"),
            dict(marker="followup"),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.decide(**invalid)
        self.gh.issue.assert_not_called()

    def test_amend_title_or_body_only(self):
        with self.assertRaises(ValueError):
            self.decide("amend")
        for field in ("title", "body"):
            self.issue[field] += "增加條件"
            self.assertEqual(self.decide("amend")["result"], "amend")
            for result in ["clarify", "continue", "before child=105", "followup child=105"]:
                with self.assertRaises(ValueError):
                    self.decide(result)
            self.issue[field] = self.issue[field].removesuffix("增加條件")

    def test_clarify(self):
        for path in ["docs/rules/規則.md", "docs/adr/0001-ADR.md", "api/contracts/openapi.yml"]:
            self.assertEqual(self.decide("clarify", f"照原規格\n依據：`{path}#L42`")["result"], "clarify")
            self.gh.exists.assert_called_with(path)
        self.gh.exists.return_value = False
        with self.assertRaises(ValueError):
            self.decide("clarify", "依據：docs/rules/missing.md")

    def test_unsafe_paths_never_reach_github(self):
        for path in [
            "api/../secret",
            "api//a",
            "docs/adr/%2e%2e/b",
            "scripts/ci/test",
            "https://example.org/api/openapi",
            "docs/rules/./a",
            "docs/rules/a?ref=other",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.decide("clarify", "依據：" + path)
        self.gh.exists.assert_not_called()

    def test_child(self):
        for kind in ["before", "followup"]:
            self.assertEqual(self.decide(kind + " child=105")["child"], 105)
            with self.assertRaises(ValueError):
                self.decide(kind + " child=104")
        for target in [
            None,
            dict(number=105, state="closed"),
            dict(number=105, state="open", author="other"),
        ]:
            self.gh.issue.return_value = target
            with self.assertRaises(ValueError):
                self.decide("followup child=105")

    def test_before_requires_zero_progress(self):
        orig = self.run
        for override in [dict(blocking=True), dict(pr=121), dict(sha="a" * 40)]:
            self.run = dict(orig, **override)
            with self.assertRaises(ValueError):
                self.decide("before child=105")
            self.assertEqual(105, self.decide("followup child=105")["child"])


if __name__ == "__main__":
    unittest.main()
