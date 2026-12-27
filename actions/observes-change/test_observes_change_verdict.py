"""Unit tests for observes_change_verdict."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import observes_change_verdict as ocv


def row(platform, tests, applicable=True):
    return {"platform": platform, "base_sha": "abc", "tests": tests,
            "applicable": applicable}


PASS = {"ran": True, "passed": True, "kind": None}
FAIL = {"ran": True, "passed": False, "kind": "ASSERT"}
SKIP = {"ran": False, "passed": None, "kind": None}
UNBUILT = {"ran": False, "passed": None, "kind": "UNBUILT"}


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        env = {k: v for k, v in os.environ.items()
               if k != "GITHUB_STEP_SUMMARY"}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide(self, *rows, touched=None, jobs=None):
        vdir = self.dir / "verdicts"
        vdir.mkdir(exist_ok=True)
        for r in rows:
            # As download-artifact lays them out: a directory per artifact.
            d = vdir / f"observes-change-{r['platform']}"
            d.mkdir(exist_ok=True)
            (d / f"{r['platform']}.json").write_text(json.dumps(r))
        out = self.dir / "summary.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), \
                contextlib.redirect_stderr(io.StringIO()):
            rc = ocv.main(str(vdir), str(out), touched, jobs)
        record = json.loads(out.read_text()) if out.exists() else None
        return rc, buf.getvalue(), record

    def test_nothing_to_decide(self):
        # No verdict, one that cannot be read, one that measured nothing.
        (self.dir / "verdicts").mkdir()
        (self.dir / "verdicts" / "broken.json").write_text("{")
        rc, text, record = self.decide(row("a", {}, applicable=False))
        self.assertEqual((rc, record), (0, None))
        self.assertIn("nothing to decide", text)

    def test_no_verdict_when_tests_are_touched_fails(self):
        # Every row stopped before its baseline pass: not nothing to decide.
        jobs = [("ubu24", "failure", []), ("osx26", "cancelled", []),
                ("ubu24-vg", "success", []), ("observes", None, [])]
        rc, text, record = self.decide(touched=["test/A.C"], jobs=jobs)
        self.assertEqual((rc, record), (1, None))
        self.assertIn("::error::1 touched test(s), but no platform reported",
                      text)
        self.assertIn("no-baseline-check", text)
        self.assertIn("Jobs that did not succeed: osx26, ubu24", text)
        # Nothing touched, or no checkout to tell: as before.
        self.assertEqual(self.decide(touched=[])[0], 0)
        self.assertEqual(self.decide(jobs=jobs)[0], 0)

    def test_rows_that_did_not_report_are_named(self):
        steps = ["Set up job", "Build", "Revert", "Upload"]
        # a failed after it reported; d is not a row: it lacks the steps
        # the rows that reported have in common.
        jobs = [("a", "failure", steps), ("b", "failure", steps),
                ("c", "timed_out", steps + ["More"]),
                ("d", "failure", ["Set up job", "Wake"]),
                ("e", "success", steps), ("f", "skipped", steps)]
        rc, text, record = self.decide(row("a", {"t": FAIL}), jobs=jobs)
        self.assertEqual(rc, 0)
        self.assertIn("No verdict from 2 job(s) that did not succeed: b, c.",
                      text)
        self.assertEqual(record["unreported_jobs"], ["b", "c"])
        # Without the jobs, the count alone.
        _, text, _ = self.decide(row("a", {"t": FAIL}))
        self.assertNotIn("No verdict from", text)

    def test_checks_left_to_another_row(self):
        spared = {"ran": False, "passed": None, "kind": None,
                  "observed_elsewhere": "a"}
        rows = [row("a", {"t": FAIL})] + [row(p, {"t": spared})
                                          for p in "bcdefg"]
        summary = self.dir / "summary.md"
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary),
                                          "FULL_LABEL": "recheck-all"}):
            rc, text, record = self.decide(*rows)
        self.assertEqual(rc, 0)
        self.assertIn("observes the change on 1/1 (+6 not rechecked)", text)
        hint = ("6 check(s) skipped as already observed elsewhere; add the "
                "`recheck-all` label and re-run all jobs to re-check on "
                "every platform.")
        self.assertIn(hint, text)
        self.assertIn(hint, summary.read_text())
        self.assertEqual(record["tests"]["t"]["not_rechecked_on"],
                         list("bcdefg"))
        # A row that ran nothing is not counted as one that saw nothing.
        self.assertEqual(record["single_platform"], [])
        # Nothing spared, no hint.
        shutil.rmtree(self.dir / "verdicts")
        _, text, _ = self.decide(row("a", {"t": FAIL}), row("b", {"t": FAIL}))
        self.assertNotIn("not rechecked", text)

    def test_clad_like_lit_rows(self):
        spared = {"ran": False, "passed": None, "kind": None,
                  "observed_elsewhere": "ubu24-clang18"}
        check = {**FAIL, "kind": "CHECK"}
        rc, text, record = self.decide(
            row("ubu24-clang18", {"test/Gradient/Loops.C": check,
                                  "test/Jacobian/Ptr.C": PASS}),
            row("osx15-clang17", {"test/Gradient/Loops.C": spared,
                                  "test/Jacobian/Ptr.C": PASS}),
            touched=["test/Gradient/Loops.C", "test/Jacobian/Ptr.C"])
        self.assertEqual((rc, record["blind"]), (1, ["test/Jacobian/Ptr.C"]))
        self.assertIn("observes the change on 1/1 (+1 not rechecked)", text)

    def test_run_jobs(self):
        import observes_change as oc
        gh = {"GH_TOKEN": "x", "GITHUB_REPOSITORY": "o/r",
              "GITHUB_RUN_ID": "1"}
        self.assertIsNone(ocv.run_jobs())
        with mock.patch.dict(os.environ, gh), contextlib.redirect_stderr(
                io.StringIO()):
            with mock.patch.object(oc, "api_get", side_effect=OSError):
                self.assertIsNone(ocv.run_jobs())
            with mock.patch.object(oc, "api_get", return_value=json.dumps(
                    {"jobs": [{"name": "a", "conclusion": "failure",
                               "steps": [{"name": "Revert"}]}]})) as api:
                self.assertEqual(ocv.run_jobs(),
                                 [("a", "failure", ["Revert"])])
        self.assertEqual(api.call_args.args[0],
                         "repos/o/r/actions/runs/1/jobs?filter=latest"
                         "&per_page=100")

    def test_one_platform_is_enough(self):
        rc, text, record = self.decide(row("a", {"t": FAIL}),
                                       row("b", {"t": PASS}))
        self.assertEqual(rc, 0)
        self.assertEqual(record["verdict"], "observed")
        self.assertEqual(record["single_platform"], ["t"])
        self.assertEqual(record["tests"]["t"]["observed_on"], ["a"])
        self.assertIn("observes the change on 1/2", text)

    def test_blind_everywhere_fails(self):
        rc, text, record = self.decide(row("a", {"t": PASS, "u": FAIL}),
                                       row("b", {"t": PASS, "u": FAIL}))
        self.assertEqual(rc, 1)
        self.assertEqual(record["blind"], ["t"])
        self.assertEqual(record["verdict"], "blind")

    def test_a_comment_only_edit_is_a_hint_not_a_pass(self):
        hint = {"file": "t.cpp", "line": 3,
                "extra": {"edits": "comments", "edited_line": 5}}
        rc, text, record = self.decide(row("a", {
            "t.cpp::S.Reworded": dict(PASS, **hint),
            "t.cpp::S.Other": dict(FAIL, **hint),
        }))
        # The blind test still fails the check; the hint says why.
        self.assertEqual(rc, 1)
        self.assertEqual(record["comments_only"], ["t.cpp::S.Reworded"])
        self.assertIn("t.cpp::S.Reworded -- t.cpp:5", text)
        self.assertIn("::notice file=t.cpp,line=5::Only a comment", text)
        # A test that observes the change gets no hint.
        self.assertNotIn("S.Other -- t.cpp", text)
        self.assertEqual(text.count("::notice file=t.cpp"), 1)

    def test_skipped_rows_are_not_counted(self):
        rc, text, record = self.decide(row("a", {"t": SKIP}),
                                       row("b", {"t": FAIL}))
        self.assertEqual(rc, 0)
        self.assertEqual(record["tests"]["t"]["of"], 1)
        self.assertEqual(record["single_platform"], [])

    def test_unrun_everywhere_is_open(self):
        rc, _, record = self.decide(row("a", {"t": SKIP}))
        self.assertEqual((rc, record["unrun"]), (0, ["t"]))

    def test_adaptation(self):
        rc, _, record = self.decide(row("a", {"t": {**PASS, "adapts": True}}),
                                    row("b", {"t": PASS}))
        self.assertEqual((rc, record["forced"]), (0, ["t"]))

    def test_regated(self):
        rc, text, _ = self.decide(row("a", {"t": {**PASS, "regated": True}}))
        self.assertEqual(rc, 0)
        self.assertIn("gating edited", text)

    def test_unbuilt_is_a_category_of_its_own(self):
        rc, text, record = self.decide(row("a", {"t": UNBUILT}),
                                       row("b", {"t": SKIP}))
        self.assertEqual(rc, 0)
        self.assertEqual((record["unbuilt"], record["unrun"]), (["t"], []))
        self.assertIn("Do not build without the change:", text)

    def test_unbuilt_on_one_row_and_blind_on_another_is_blind(self):
        rc, _, record = self.decide(row("a", {"t": UNBUILT}),
                                    row("b", {"t": PASS}))
        self.assertEqual((rc, record["blind"]), (1, ["t"]))

    def test_failing_with_the_change_too_is_not_evidence(self):
        both = {**FAIL, "ran": False, "fails_with_change": True}
        rc, text, record = self.decide(row("a", {"t": both}))
        self.assertEqual((rc, record["fails_with_change"]), (0, ["t"]))
        self.assertEqual(record["tests"]["t"]["observed"], 0)

    def test_step_summary(self):
        summary = self.dir / "summary.md"
        with mock.patch.dict(os.environ,
                             {"GITHUB_STEP_SUMMARY": str(summary)}):
            self.decide(row("a", {"t": PASS, "u": UNBUILT}))
        self.assertEqual(summary.read_text().splitlines(), [
            "### Tests do not observe the change", "",
            "| test | baseline |", "| --- | --- |",
            "| `t` | passes at baseline on all 1 |",
            "| `u` | does not build at baseline on any of the 1 |", "",
            "**Do not build without the change**", "", "- `u`", "",
            "**No platform saw these fail with the change reverted**", "",
            "- `t`"])


if __name__ == "__main__":
    unittest.main()
