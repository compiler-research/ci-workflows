"""Fail unless the jobs of this workflow run passed. See action.yml."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys


def patterns(value: str) -> list[str]:
    """One entry per line or comma. Names can have spaces."""
    return [p.strip() for p in re.split(r"[\n,]", value) if p.strip()]


def matches(name: str, pattern: str) -> bool:
    """Whether the job is the one named, or one that the pattern matches."""
    return name == pattern or fnmatch.fnmatchcase(name, pattern)


def unstarted(job: dict) -> bool:
    """A job that no runner took: GitHub cancels it after a while."""
    return job.get("conclusion") == "cancelled" and not job.get("steps")


def report(
    jobs: list[dict],
    allowed_failures: list[str],
    allowed_unstarted: list[str],
    allowed_skips: list[str],
):
    """Returns the lines for the jobs that passed, and for those that did not.

    \\p jobs are the run's jobs from the REST API, with `name`, `conclusion`
    and `steps`, without the job that checks them.
    """
    if not jobs:
        return [], ["no jobs to check"]
    used = set()
    lines, problems = [], []
    for job in sorted(jobs, key=lambda j: j["name"]):
        name, result = job["name"], job.get("conclusion")
        if job.get("status", "completed") != "completed" or not result:
            # Only a job that this one needs is sure to have finished.
            problems.append(f"{name}: not finished, add it to `needs`")
            continue
        if result == "success":
            lines.append(f"{name}: passed")
            continue
        for kind, pats, allowed in (
            ("skipped", allowed_skips, result == "skipped"),
            ("no runner", allowed_unstarted, unstarted(job)),
            (result, allowed_failures, result in ("failure", "cancelled", "timed_out")),
        ):
            hits = [p for p in pats if matches(name, p)]
            if allowed and hits:
                used.update(hits)
                lines.append(f"{name}: {kind}, which is allowed")
                break
        else:
            problems.append(f"{name}: {'no runner' if unstarted(job) else result}")
    return lines, problems


def unused(jobs: list[dict], entries: list[str]) -> list[str]:
    """Entries that match no job: a typo, or a leg that was renamed."""
    return [e for e in entries if not any(matches(j["name"], e) for j in jobs)]


def running_here(job: dict, runner: str) -> bool:
    return job.get("status") != "completed" and job.get("runner_name") == runner


def others(jobs: list[dict], runner: str) -> tuple[list[dict], bool]:
    """The jobs but this one, which runs on \\p runner, and whether it was found.

    If it is not, all running jobs are left out: a check that always fails
    would be worse than one that misses a job left out of `needs`.
    """
    if any(running_here(j, runner) for j in jobs):
        return [j for j in jobs if not running_here(j, runner)], True
    return [j for j in jobs if j.get("status") != "in_progress"], False


def run_jobs() -> list[dict]:
    """The jobs of this attempt of the run, but this one."""
    repo = os.environ["GITHUB_REPOSITORY"]
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    out = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100",
            "--jq",
            ".jobs[]",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def main() -> int:
    try:
        jobs = run_jobs()
    except (subprocess.CalledProcessError, KeyError) as e:
        print(f"::error::cannot list the jobs of this run (needs `actions: read`): {e}")
        return 1
    jobs, found = others(jobs, os.environ.get("RUNNER_NAME", ""))
    ignored = patterns(os.environ.get("IGNORE", ""))
    jobs = [j for j in jobs if not any(matches(j["name"], e) for e in ignored)]
    if not found:
        print(
            "::warning::cannot tell this job from the others; running jobs "
            "are not checked"
        )
    failures = patterns(os.environ.get("ALLOWED_FAILURES", ""))
    unstarted_ = patterns(os.environ.get("ALLOWED_UNSTARTED", ""))
    lines, problems = report(
        jobs, failures, unstarted_, patterns(os.environ.get("ALLOWED_SKIPS", "*"))
    )
    # Not an error: an entry that allows nothing cannot let a failure through.
    for entry in unused(jobs, failures + unstarted_):
        print(f"::warning::no job matches {entry!r}")
    for line in lines:
        print(line)
    for line in problems:
        print(f"::error::{line}")
    # "Re-run failed jobs" would reuse the pick that sent it where no runner came.
    if any(unstarted(j) and "macos" in str(j.get("labels")).lower() for j in jobs):
        print('::notice::a macOS job got no runner: use "Re-run all jobs"')
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("".join(f"- {line}\n" for line in problems + lines))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
