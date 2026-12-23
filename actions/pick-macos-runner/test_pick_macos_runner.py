"""Unit tests for pick_macos_runner."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import pick_macos_runner as pmr
from pick_macos_runner import HOSTED, SELF_HOSTED

NOW = datetime(2026, 12, 23, 8, 30, 0, tzinfo=timezone.utc)


def stamp(seconds_ago: float) -> str:
    when = NOW - timedelta(seconds=seconds_ago)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def job(labels, status="queued", waited=0):
    """A job as GET .../actions/runs/{id}/jobs gives it, trimmed."""
    return {"status": status, "conclusion": None, "created_at": stamp(waited),
            "completed_at": None, "labels": labels, "steps": []}


def not_acquired(waited, ago, labels=("macos-26",)):
    """A hosted job that GitHub cancelled \\p ago seconds ago, after it had
    waited \\p waited seconds, because no runner took it: the run's
    annotation says "The job was not acquired by Runner of type hosted even
    after multiple attempts". Shaped after job 51284296018 of CppInterOp."""
    return {"status": "completed", "conclusion": "cancelled",
            "created_at": stamp(ago + waited), "completed_at": stamp(ago),
            "labels": list(labels), "steps": []}


def finished(labels, ago=60):
    """A job that a runner ran: it has steps."""
    j = not_acquired(1800, ago, labels)
    j["steps"] = [{"name": "Set up job", "conclusion": "cancelled"}]
    return j


def alive():
    return True, "its last heartbeat was 5 min ago"


def pick(*jobs, mac_alive=alive):
    return pmr.decide(pmr.longest_waits(list(jobs), NOW), mac_alive)[0]


class DecideTests(unittest.TestCase):
    def test_hosted_serving(self):
        self.assertEqual(pick(job(["macos-26"], waited=100)), HOSTED)

    def test_hosted_queued(self):
        self.assertEqual(pick(job(["macos-26"], waited=200)), SELF_HOSTED)
        self.assertEqual(pick(job(["macos-latest"], waited=200)), SELF_HOSTED)

    def test_recently_not_acquired(self):
        # Nothing is queued now, but GitHub just gave up on a job.
        self.assertEqual(pick(not_acquired(waited=1860, ago=600)),
                         SELF_HOSTED)

    def test_not_acquired_long_ago(self):
        self.assertEqual(pick(not_acquired(waited=1860, ago=3600)), HOSTED)

    def test_cancelled_soon_after_queueing(self):
        # A run cancelled by a newer push: its job barely waited.
        self.assertEqual(pick(not_acquired(waited=20, ago=60)), HOSTED)

    def test_cancelled_after_starting(self):
        self.assertEqual(pick(finished(["macos-26"])), HOSTED)

    def test_mac_taken(self):
        self.assertEqual(pick(job(["macos-26"], waited=1860),
                              job(SELF_HOSTED, waited=45)), HOSTED)

    def test_mac_job_just_queued(self):
        self.assertEqual(pick(job(["macos-26"], waited=1860),
                              job(SELF_HOSTED, waited=10)), SELF_HOSTED)

    def test_mac_cancel_does_not_count(self):
        self.assertEqual(pick(job(["macos-26"], waited=1860),
                              not_acquired(600, 60, SELF_HOSTED)),
                         SELF_HOSTED)

    def test_heartbeat_read_only_when_needed(self):
        def never():
            raise AssertionError("heartbeat read")
        self.assertEqual(pick(job(["macos-26"], waited=10), mac_alive=never),
                         HOSTED)

    def test_only_waiting_jobs_count(self):
        # A job that started long ago still carries its old created_at.
        self.assertEqual(pick(job(["macos-26"], "in_progress", 1860)), HOSTED)

    def test_other_runners_do_not_count(self):
        for labels in (["ubuntu-24.04"], ["self-hosted", "spotter"], [],
                       ["macos-15-intel"], ["macos-26-xlarge"],
                       ["macos-latest-large"]):
            self.assertEqual(pick(job(labels, waited=1860)), HOSTED, labels)


def run(i, status="completed", updated=60, conclusion="failure"):
    return {"id": i, "status": status, "conclusion": conclusion,
            "updated_at": stamp(updated)}


def fake_api(runs, jobs_by_run, heartbeat_ago=300, fail=(), heartbeats=()):
    """\\p runs maps a repo to its runs; \\p jobs_by_run maps run ids to jobs;
    \\p heartbeats are the unfinished heartbeat runs. Paths containing an
    entry of \\p fail answer with an error."""
    calls = []

    def fetch(path):
        calls.append(path)
        if any(f in path for f in fail):
            raise subprocess.CalledProcessError(1, ["gh", "api", path])
        if "mac-heartbeat.yml" in path and "status=success" not in path:
            return {"workflow_runs": [r for r in heartbeats
                                      if path.endswith(r["status"])]}
        if "mac-heartbeat.yml" in path:
            listed = [] if heartbeat_ago is None else [
                run(9, updated=heartbeat_ago, conclusion="success")]
            return {"workflow_runs": listed}
        if "/jobs" in path:
            return {"jobs": jobs_by_run[int(path.split("/")[-2])]}
        repo = path.split("/actions/")[0][len("repos/"):]
        return {"workflow_runs": runs.get(repo, [])}
    return fetch, calls


CI = "compiler-research/CppInterOp"
JIT = "compiler-research/cppjit"
PUSH = {}


def pr_event(association):
    return {"pull_request": {"author_association": association,
                             "user": {"login": "someone"}}}


class MainTests(unittest.TestCase):
    def setUp(self):
        out = tempfile.NamedTemporaryFile("r", delete=False)
        out.close()
        self.addCleanup(os.unlink, out.name)
        self.output = out.name
        env = mock.patch.dict(os.environ, {
            "GITHUB_OUTPUT": out.name,
            "GITHUB_REPOSITORY_OWNER": "compiler-research"})
        env.start()
        self.addCleanup(env.stop)
        now = mock.patch.object(pmr, "datetime", wraps=datetime)
        now.start().now.return_value = NOW
        self.addCleanup(now.stop)

    def run_main(self, fetch, event=PUSH):
        """The runner output and the log."""
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            self.assertEqual(pmr.main(fetch, event), 0)
        with open(self.output) as f:
            lines = f.read().splitlines()
        open(self.output, "w").close()
        self.assertEqual(len(lines), 1)
        name, value = lines[0].split("=", 1)
        self.assertEqual(name, "runner")
        return json.loads(value), log.getvalue()

    def saturated(self, jobs=None, **kw):
        return fake_api({CI: [run(1, "in_progress", 0)]},
                        {1: [job(["macos-26"], waited=1860)], **(jobs or {})},
                        **kw)

    def test_reads_unfinished_and_recent_unsuccessful_runs(self):
        # A run that GitHub lists as in progress can hold the queued job; a
        # run that failed in the window can hold a job GitHub gave up on.
        fetch, calls = fake_api(
            {CI: [run(1, "in_progress"), run(3, updated=4 * 3600),
                  run(4, conclusion="success")],
             JIT: [run(2, updated=600, conclusion="cancelled")]},
            {1: [job(["ubuntu-24.04"])],
             2: [not_acquired(waited=1800, ago=600)]})
        runner, log = self.run_main(fetch)
        self.assertEqual(runner, SELF_HOSTED)
        self.assertIn("::notice::", log)
        self.assertIn("1800s", log)
        jobs = sorted(c.split("/")[-2] for c in calls if "/jobs" in c)
        self.assertEqual(jobs, ["1", "2"])

    def test_offline_mac_seen_beyond_the_latest_runs(self):
        # The heartbeat's queued run is not among the runs listed for
        # ci-workflows, but its job still makes the Mac count as taken.
        fetch, calls = self.saturated(heartbeats=[run(8, "queued")],
                                      jobs={8: [job(SELF_HOSTED, waited=600)]})
        runner, log = self.run_main(fetch)
        self.assertEqual(runner, HOSTED)
        self.assertIn("taken (a job waits 600s)", log)
        self.assertIn("repos/compiler-research/ci-workflows/actions/runs/8/"
                      "jobs?per_page=100", calls)

    def test_force(self):
        with mock.patch.dict(os.environ, {"FORCE": "true"}):
            fetch, calls = fake_api({}, {})
            runner, log = self.run_main(fetch, pr_event("MEMBER"))
            self.assertEqual(runner, SELF_HOSTED)
            self.assertEqual(calls, [])
            self.assertIn("author_association: MEMBER", log)
            # Still not for outsiders, nor outside the organization.
            self.assertEqual(self.run_main(fetch, pr_event("NONE"))[0], HOSTED)
            with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY_OWNER": "x"}):
                self.assertEqual(self.run_main(fetch)[0], HOSTED)

    def test_any_api_failure_falls_back_to_hosted(self):
        for fail in ("repos/", JIT, "/jobs", "mac-heartbeat"):
            fetch, _ = self.saturated(fail=[fail])
            runner, log = self.run_main(fetch)
            self.assertEqual(runner, HOSTED, fail)
            self.assertIn("::warning::no answer (CalledProcessError", log)

    def test_timeout_falls_back_to_hosted(self):
        with mock.patch.object(pmr, "TOTAL_TIMEOUT", 0):
            runner, log = self.run_main(None)
        self.assertEqual(runner, HOSTED)
        self.assertIn("::warning::no answer (TimeoutError", log)

    def test_stale_heartbeat(self):
        fetch, _ = self.saturated(heartbeat_ago=25 * 3600)
        runner, log = self.run_main(fetch)
        self.assertEqual(runner, HOSTED)
        self.assertIn("1500 min ago", log)

    def test_no_heartbeat(self):
        fetch, _ = self.saturated(heartbeat_ago=None)
        self.assertEqual(self.run_main(fetch)[0], HOSTED)

    def test_pull_request_from_member(self):
        for association in pmr.TRUSTED:
            fetch, _ = self.saturated()
            self.assertEqual(self.run_main(fetch, pr_event(association))[0],
                             SELF_HOSTED, association)

    def test_pull_request_from_outside_stays_hosted(self):
        for association in ("CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "NONE"):
            fetch, calls = self.saturated()
            runner, log = self.run_main(fetch, pr_event(association))
            self.assertEqual(runner, HOSTED, association)
            self.assertIn("someone", log)
            self.assertIn(f"author_association: {association}", log)
            self.assertEqual(calls, [])

    def test_fork_repository_stays_hosted(self):
        # In a contributor's fork the contributor is OWNER, and the fork
        # cannot use the organization's Mac.
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY_OWNER": "x"}):
            for event in (PUSH, pr_event("OWNER")):
                fetch, calls = self.saturated()
                self.assertEqual(self.run_main(fetch, event)[0], HOSTED)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
