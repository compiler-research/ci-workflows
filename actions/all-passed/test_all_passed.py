"""Unit tests for all_passed."""

from __future__ import annotations

import json
import os
import subprocess
import types
import unittest
from unittest import mock

import all_passed
from all_passed import others, patterns, report, unused


def job(name, conclusion, started=True, status="completed", runner="r1"):
    return {
        "name": name,
        "conclusion": conclusion,
        "status": status,
        "runner_name": runner if started else None,
        "steps": [{"name": "Set up job"}] if started else [],
    }


def check(jobs, failures="", unstarted="", skips="*"):
    lines, problems = report(
        jobs, patterns(failures), patterns(unstarted), patterns(skips)
    )
    return lines + problems, not problems


class ReportTests(unittest.TestCase):
    def test_all_passed(self):
        lines, ok = check([job("linux", "success"), job("mac", "success")])
        self.assertTrue(ok)
        self.assertEqual(lines, ["linux: passed", "mac: passed"])

    def test_failure_cancelled_and_timeout_fail(self):
        for result in ("failure", "cancelled", "timed_out"):
            self.assertFalse(check([job("linux", result)])[1], result)

    def test_allowed_failures_by_pattern(self):
        jobs = [job("linux", "success"), job("osx26-arm-llvm23 / run", "failure")]
        lines, ok = check(jobs, failures="osx26-*")
        self.assertTrue(ok)
        self.assertIn("osx26-arm-llvm23 / run: failure, which is allowed", lines)

    def test_no_runner_is_not_a_failure(self):
        jobs = [job("osx26-arm", "cancelled", started=False)]
        self.assertTrue(check(jobs, unstarted="osx26-*")[1])
        # A test that failed on such a runner still counts.
        self.assertFalse(
            check([job("osx26-arm", "failure"), *jobs], unstarted="osx26-*")[1]
        )
        # Nor does it allow a run that started and was cancelled.
        self.assertFalse(check([job("osx26-arm", "cancelled")], unstarted="osx26-*")[1])
        lines, ok = check(jobs)
        self.assertFalse(ok)
        self.assertEqual(lines, ["osx26-arm: no runner"])

    def test_skips(self):
        self.assertTrue(check([job("cuda", "skipped")])[1])
        self.assertTrue(check([job("cuda", "skipped")], skips="cuda")[1])
        self.assertFalse(check([job("cuda", "skipped")], skips="")[1])

    def test_entry_that_matches_nothing_is_reported(self):
        jobs = [job("linux", "success"), job("osx26-arm", "success")]
        self.assertTrue(check(jobs, failures="osx-*")[1])
        self.assertEqual(unused(jobs, ["osx-*", "osx26-*", "linux"]), ["osx-*"])

    def test_a_job_that_is_not_needed_and_still_runs_fails(self):
        lines, ok = check([job("linux", None, status="in_progress")])
        self.assertFalse(ok)
        self.assertEqual(lines, ["linux: not finished, add it to `needs`"])

    def test_this_job_is_left_out(self):
        jobs = [
            job("linux", "success", runner="r1"),
            job("CI passed", None, status="in_progress", runner="r2"),
            job("queued", None, started=False, status="queued"),
        ]
        kept, found = others(jobs, "r2")
        self.assertTrue(found)
        self.assertEqual([j["name"] for j in kept], ["linux", "queued"])

    def test_if_this_job_is_not_found_running_jobs_are_left_out(self):
        jobs = [
            job("linux", "success"),
            job("CI passed", None, status="in_progress", runner="r2"),
        ]
        kept, found = others(jobs, "elsewhere")
        self.assertFalse(found)
        self.assertEqual([j["name"] for j in kept], ["linux"])

    def test_nothing_to_check_fails(self):
        self.assertFalse(check([])[1])

    def test_names(self):
        jobs = [
            job("osx26-arm-llvm23 / run", "failure"),
            job("bazel (best-effort) llvm22", "failure"),
            job("osx26-x86-clang-cling", "failure"),
        ]
        allowed = "osx26-arm-llvm23 / run\nbazel (best-effort) llvm22"
        lines, ok = check(jobs, failures=allowed)
        self.assertFalse(ok)
        self.assertEqual(lines[-1], "osx26-x86-clang-cling: failure")
        self.assertTrue(check(jobs, failures=allowed + ", osx26-x86-clang-cling")[1])

    def test_a_name_with_pattern_characters(self):
        # As a pattern, "llvm[22]" would only match "llvm2".
        self.assertTrue(check([job("llvm[22]", "failure")], failures="llvm[22]")[1])

    def test_patterns(self):
        self.assertEqual(patterns(" a b, c\n\n d "), ["a b", "c", "d"])
        self.assertEqual(patterns(""), [])


class RunJobsTests(unittest.TestCase):
    ENV = types.MappingProxyType(
        {
            "GITHUB_REPOSITORY": "org/repo",
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "2",
        }
    )

    def test_asks_for_the_jobs_of_this_attempt_on_all_pages(self):
        out = "\n".join(json.dumps(job(n, "success")) for n in ("a", "b")) + "\n"
        done = subprocess.CompletedProcess([], 0, stdout=out, stderr="")
        with (
            mock.patch.dict(os.environ, self.ENV),
            mock.patch.object(all_passed.subprocess, "run", return_value=done) as run,
        ):
            jobs = all_passed.run_jobs()
        self.assertEqual([j["name"] for j in jobs], ["a", "b"])
        args = run.call_args.args[0]
        self.assertIn("--paginate", args)
        self.assertIn(
            "repos/org/repo/actions/runs/42/attempts/2/jobs?per_page=100", args
        )

    def test_an_api_error_fails_the_check(self):
        error = subprocess.CalledProcessError(1, "gh", stderr="HTTP 403")
        with (
            mock.patch.dict(os.environ, self.ENV),
            mock.patch.object(all_passed.subprocess, "run", side_effect=error),
            mock.patch("builtins.print") as printed,
        ):
            self.assertEqual(all_passed.main(), 1)
        self.assertIn("actions: read", printed.call_args.args[0])

    def test_ignored_jobs_are_not_checked(self):
        jobs = [
            job("linux", "success"),
            job("Tests observe the change", None, status="in_progress"),
            job("ubu24-clang20-runtime22-vg", "failure"),
            job("Builds pass", None, status="in_progress", runner="me"),
        ]
        env = {**self.ENV, "RUNNER_NAME": "me", "GITHUB_STEP_SUMMARY": os.devnull}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(all_passed, "run_jobs", return_value=jobs),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(all_passed.main(), 1)
            os.environ["IGNORE"] = "Tests observe the change\nubu24-*-vg"
            self.assertEqual(all_passed.main(), 0)

    def test_main_checks_the_jobs_it_got(self):
        jobs = [
            job("linux", "success", runner="r1"),
            job("mac", "failure", runner="r1"),
            job("CI passed", None, status="in_progress", runner="me"),
        ]
        env = {
            **self.ENV,
            "RUNNER_NAME": "me",
            "ALLOWED_FAILURES": "mac",
            "GITHUB_STEP_SUMMARY": os.devnull,
        }
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(all_passed, "run_jobs", return_value=jobs),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(all_passed.main(), 0)
        with (
            mock.patch.dict(os.environ, {**env, "ALLOWED_FAILURES": ""}),
            mock.patch.object(all_passed, "run_jobs", return_value=jobs),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(all_passed.main(), 1)

    def test_a_macos_job_without_a_runner_hints_at_re_running_all(self):
        mac = {**job("mac", "cancelled", started=False), "labels": ["macos-26"]}
        for jobs, hint in (([mac], True), ([job("linux", "failure")], False)):
            with (
                mock.patch.dict(os.environ, self.ENV),
                mock.patch.object(all_passed, "run_jobs", return_value=jobs),
                mock.patch("builtins.print") as printed,
            ):
                self.assertEqual(all_passed.main(), 1)
            said = "Re-run all jobs" in str(printed.call_args_list)
            self.assertEqual(said, hint)


if __name__ == "__main__":
    unittest.main()
