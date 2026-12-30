"""Tests of the pull request file's checks (prfile.py), on one good file
and one hostile one."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prfile  # noqa: E402

SHA = "a" * 40
GOOD = {"version": 1, "pr": 1251, "title": "Return a Cpp::Result.",
        "sha": SHA, "merge_sha": "b" * 40, "base_sha": "c" * 40,
        "env_claimed": "dell-bench-u24.04-r1",
        "env_expected": "dell-bench-u24.04-r1", "date": "2026-12-29T10:00Z",
        "run": "https://github.com/o/r/actions/runs/52719813246",
        "text_size": [91486957, 91490000],
        "rows": {"GetNamed": {"ir": [1261.2, 1270.0], "allocs": [3, 4]}},
        "accepted": ["GetNamed"], "new_rows": ["NewRow"]}


class Check(unittest.TestCase):
    def test_a_good_file_is_kept_whole(self):
        self.assertEqual(prfile.check(GOOD, {"GetNamed"}), GOOD)

    def test_a_hostile_file_keeps_numbers_shas_and_names_only(self):
        got = prfile.check(dict(
            GOOD, title="<img onerror=x>\x07\ud800", merge_sha="javascript:x",
            run="javascript:alert(1)", text_size=["a", 2], date="<i>" * 9,
            rows={"<img src=x>": {"ir": [1, 2]}, "Neg": {"ir": [-1, 2]},
                  "NaN": {"ir": [1, float("nan")]}, "Bad": {"ir": [1, 2],
                                                            "allocs": [1]},
                  "Ok": {"ir": [1, 2], "why": "<script>"}},
            accepted=["<script>", "Ok"], new_rows=["<svg onload=x>"] + [
                f"R{k}" for k in range(60)]), known=None)
        self.assertEqual(got["title"], "<img onerror=x>")  # escaped on show
        self.assertNotIn("merge_sha", got)
        self.assertNotIn("run", got)
        self.assertNotIn("text_size", got)
        self.assertEqual(len(got["date"]), 17)
        self.assertEqual(got["rows"], {"<img src=x>": {"ir": [1, 2]},
                                       "Ok": {"ir": [1, 2]}})
        self.assertEqual(got["accepted"], ["Ok"])
        self.assertEqual(len(got["new_rows"]), 50)

    def test_rows_that_are_no_object_are_no_rows(self):
        for rows in ([["GetNamed", {"ir": [1, 2]}]], "GetNamed", 7):
            self.assertEqual(prfile.check(dict(GOOD, rows=rows))["rows"], {})

    def test_rows_are_main_rows_once_there_is_history(self):
        got = prfile.check(dict(GOOD, rows={"GetNamed": {"ir": [1, 2]},
                                            "New": {"ir": [1, 2]}}),
                           {"GetNamed"})
        self.assertEqual(list(got["rows"]), ["GetNamed"])

    def test_a_file_of_another_identity_is_refused(self):
        for bad in ({"version": 2}, {"pr": True}, {"pr": "1251"},
                    {"sha": "../../x"}):
            with self.assertRaises(prfile.Invalid):
                prfile.check(dict(GOOD, **bad))


if __name__ == "__main__":
    unittest.main()
