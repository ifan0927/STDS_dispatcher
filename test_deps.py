"""Offline tests using public ifan0927/STDS issue excerpts from 2026-12-22."""

import json
import unittest
from pathlib import Path

from deps import cycles, parse


class DependencyTests(unittest.TestCase):
    def test_live_issue_excerpts(self):
        path = Path(__file__).with_name("fixtures") / "dependencies.json"
        cases = json.loads(path.read_text(encoding="utf-8"))
        expected = {
            # (must merge before starting, must pass walkthrough, resume after)
            96: ([94, 95, 102, 118], [], []),
            97: ([93], [], [99]),
            98: ([97], [], [100, 101]),
            99: ([93], [97], []),
            100: ([99], [98], []),
            101: ([100], [], []),
            102: ([], [], []),
            103: ([], [], []),
            # These walkthroughs have no backend issues yet.
            104: ([93], [], []),
            105: ([94, 96, 104], [], []),
            106: ([93], [], []),
            107: ([94, 96, 105, 106], [], []),
            108: ([103, 106], [], []),
            109: ([108], [], []),
            110: ([94, 96, 108], [], []),
            111: ([110], [], []),
        }
        self.assertEqual(set(map(int, cases)), set(expected))
        parsed = {}
        for n, (merged, prototype, resume) in expected.items():
            with self.subTest(issue=n):
                parsed[n] = parse(cases[str(n)])
                self.assertEqual(parsed[n], dict(merged=merged, prototype=prototype, resume=resume))
        self.assertEqual(cycles(parsed), set())
        # Requiring #97 to merge instead of pass walkthrough really deadlocks.
        parsed[99] = parse(cases["99"], native=[97])
        self.assertEqual(cycles(parsed), {97, 99})

    def test_union_including_native_and_dedup(self):
        text = "## 相依\r\nDepends-on:  #2 merged  \r\nDepends-on: #2 merged"
        self.assertEqual(parse(text, [3, 2, 1, 2]), dict(merged=[1, 2, 3], prototype=[], resume=[]))
        self.assertEqual(parse("", [3])["merged"], [3])
        for bad in (0, -1, True, "3"):
            with self.assertRaises(ValueError):
                parse(text, [bad])

    def test_markdown_scope(self):
        text = """## Example
Depends-on: #1 merged
## 相依
<!--
Depends-on: #2 merged
-->
> Depends-on: #3 merged
~~~ markdown
Depends-on: #4 merged
~~~
Depends-on: #5 merged
#6（文字說明）
Resume when the backend has merged.
Dependency notes for another team.
### Notes
Depends-on: #7 merged"""
        self.assertEqual(parse(text)["merged"], [5])
        self.assertEqual(parse(text.replace("~", chr(96)))["merged"], [5])

    def test_malformed_dependency(self):
        for line in (
            "Depends-on: #1 closed",
            "Resume-after: #2 prototype-ok",
            "Depends-on: org/repo#8 merged",
            "Depends-on: #0 merged",
            "Depends-on: #3",
            "Depends-on: #1 merged #2 merged",
            "Depends-on: #+2 merged",
            "Depends-on #3 merged",
            "Depend-on: #3 merged",
            "Resme-after: #3 merged",
            "depends-on: #3 merged",
            "Depends-on: #٣ merged",
            "- Depends-on: #3 merged",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse("## 相依\n" + line)

    def test_only_cycle_members(self):
        graph = {
            1: {"merged": [2]},
            2: {"merged": [1, 3]},
            3: {"merged": [2]},
            4: {"resume": [5]},
            5: {"resume": [4]},
            6: {"merged": [1]},
            7: {"prototype": [6]},
            8: {"merged": [99]},
            9: {"prototype": [9]},
            10: {"resume": [10]},
            11: {"merged": [11]},
        }
        self.assertEqual(cycles(graph), {1, 2, 3, 4, 5, 9, 10, 11})

    def test_long_valid_chain(self):
        self.assertEqual(cycles({n: {"merged": [n + 1]} for n in range(1, 1501)}), set())


if __name__ == "__main__":
    unittest.main()
