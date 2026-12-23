"""Pick GitHub-hosted macOS or the self-hosted Mac for a run.

See docs/pick-macos-runner.md.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HOSTED = "macos-26"
SELF_HOSTED = ["self-hosted", "macOS", "ARM64"]

# The repositories whose macOS jobs share the organization's hosted macOS
# runners and its one self-hosted Mac.
REPOS = ("compiler-research/CppInterOp", "compiler-research/cppjit",
         "compiler-research/xeus-cpp", "compiler-research/ci-workflows")
# A hosted macOS job that waited longer than this for a runner means GitHub
# is out of them.
HOSTED_WAIT = 150
# The Mac has one runner: a job queued for it longer than this means it is
# taken.
MAC_WAIT = 30
# GitHub cancels a hosted macOS job it cannot place after 15 to 42 minutes;
# a cancel that recent is still evidence that hosted macOS is saturated.
WINDOW = timedelta(minutes=45)
# ci-workflows' mac-heartbeat.yml runs on the Mac every hour. While the Mac
# is off, its queued run makes the Mac count as taken (MAC_WAIT); this only
# keeps a Mac gone for long from being picked. Scheduled runs here start
# hours late, so the window is wide.
HEARTBEAT = ("compiler-research/ci-workflows/actions/workflows/"
             "mac-heartbeat.yml")
HEARTBEAT_AGE = timedelta(hours=24)
# Only this organization's repositories can use its self-hosted Mac; CI in
# a contributor's fork would wait for it forever.
ORG = "compiler-research"
# Organization members and repository collaborators. Neither implies write
# access: a MEMBER may have none, a COLLABORATOR may have read or triage.
# Other pull requests run fork code, which stays off the Mac, whose state
# persists between jobs.
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")

# Each call is bounded, and so are all of them together: the jobs this one
# holds back wait for it, and a guess made late is worth less than the
# hosted default made now.
CALL_TIMEOUT = 15
TOTAL_TIMEOUT = 60

# GitHub's hosted arm64 images: macos-26, macos-latest, not the -intel or
# the paid -large and -xlarge ones, which have runners of their own.
HOSTED_LABEL = re.compile(r"macos-(\d+|latest)")


def kind(labels: list[str]) -> str | None:
    """'hosted' or 'self' for a job that asks for a macOS runner, else None."""
    lower = [label.lower() for label in labels]
    if "self-hosted" in lower:
        return "self" if "macos" in lower else None
    return "hosted" if any(HOSTED_LABEL.fullmatch(l) for l in lower) else None


def parse_time(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)


def unstarted(job: dict) -> bool:
    """A job that no runner took, as actions/all-passed tells it."""
    return job.get("conclusion") == "cancelled" and not job.get("steps")


def longest_waits(jobs: list[dict], now: datetime) -> dict[str, float]:
    """Seconds the longest-waiting job of each kind waited for a runner.

    That is a queued job, whose wait runs from created_at, when it became
    ready to run, or a hosted job cancelled before any runner took it in
    the last WINDOW, which waited until completed_at. GitHub cancels the
    hosted jobs it cannot place ("not acquired by Runner of type hosted").
    """
    waits: dict[str, float] = {}
    for job in jobs:
        k = kind(job.get("labels") or [])
        if not k:
            continue
        if job.get("status") == "queued":
            end = now
        elif k == "hosted" and unstarted(job) and job.get("completed_at") \
                and now - parse_time(job["completed_at"]) <= WINDOW:
            end = parse_time(job["completed_at"])
        else:
            continue
        wait = (end - parse_time(job["created_at"])).total_seconds()
        waits[k] = max(waits.get(k, 0.0), wait)
    return waits


def untrusted(event: dict) -> str | None:
    """Who opened the pull request in \\p event, if not TRUSTED."""
    pr = event.get("pull_request")
    if pr and pr.get("author_association") not in TRUSTED:
        return pr.get("user", {}).get("login", "?")
    return None


def decide(waits: dict[str, float], mac_alive):
    """Returns the runner as a JSON value for `runs-on`, and why.

    \\p mac_alive is called only when the Mac would be picked.
    """
    hosted = waits.get("hosted", 0.0)
    mac = waits.get("self", 0.0)
    if hosted <= HOSTED_WAIT:
        return HOSTED, f"hosted macOS is serving (longest wait {hosted:.0f}s)"
    if mac > MAC_WAIT:
        return HOSTED, (f"hosted macOS waited {hosted:.0f}s, but the "
                        f"self-hosted Mac is taken (a job waits {mac:.0f}s)")
    alive, why = mac_alive()
    if not alive:
        return HOSTED, f"hosted macOS waited {hosted:.0f}s, but {why}"
    return SELF_HOSTED, (f"hosted macOS waited {hosted:.0f}s; the self-hosted "
                         f"Mac is free and {why}")


def gh_api(path: str, deadline: float) -> dict:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("out of time")
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True,
                         check=True, timeout=min(CALL_TIMEOUT, left))
    return json.loads(out.stdout)


def waiting(run: dict, now: datetime) -> bool:
    """Whether \\p run can hold a job that waits, or one that GitHub cancelled
    unplaced in the last WINDOW, which leaves the run failed or cancelled.

    A run that GitHub calls in progress can hold queued jobs, and one it
    calls queued can have jobs running, so any unfinished run counts.
    """
    if run.get("status") != "completed":
        return True
    return run.get("conclusion") != "success" and \
        now - parse_time(run["updated_at"]) <= WINDOW


def recent_jobs(fetch, now: datetime) -> list[dict]:
    """The jobs of the \\c waiting runs among the latest 100 of each
    repository, and of the unfinished heartbeat runs, which show an offline
    Mac however many runs came after them. Any failed call raises: a partial
    view is no answer."""
    runs = {}
    for repo in REPOS:
        for run in fetch(f"repos/{repo}/actions/runs?per_page=100")[
                "workflow_runs"]:
            if waiting(run, now):
                runs[run["id"]] = repo
    for status in ("queued", "in_progress"):
        for run in fetch(f"repos/{HEARTBEAT}/runs?status={status}")[
                "workflow_runs"]:
            runs[run["id"]] = HEARTBEAT.split("/actions/")[0]
    return [job for i, repo in runs.items() for job in fetch(
        f"repos/{repo}/actions/runs/{i}/jobs?per_page=100")["jobs"]]


def heartbeat(fetch, now: datetime):
    """Whether the Mac ran mac-heartbeat.yml within HEARTBEAT_AGE, and why."""
    runs = fetch(f"repos/{HEARTBEAT}/runs?status=success&per_page=1")[
        "workflow_runs"]
    if not runs:
        return False, "it never ran its heartbeat"
    age = now - parse_time(runs[0]["updated_at"])
    return (age <= HEARTBEAT_AGE,
            f"its last heartbeat was {age // timedelta(minutes=1)} min ago")


def write_outputs(runner) -> None:
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"runner={json.dumps(runner)}\n")


def read_event() -> dict:
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path:
        return {}
    with open(path) as f:
        return json.load(f)


def pick(fetch, event: dict, now: datetime):
    if "pull_request" in event:
        print("author_association: "
              f"{event['pull_request'].get('author_association')}")
    # Before the author check: in a fork its owner is OWNER.
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    if owner != ORG:
        return HOSTED, f"{owner or 'this owner'} cannot use {ORG}'s Mac"
    who = untrusted(event)
    if who:
        return HOSTED, f"pull request by {who}, not a member or collaborator"
    if os.environ.get("FORCE") == "true":
        return SELF_HOSTED, "forced"
    return decide(longest_waits(recent_jobs(fetch, now), now),
                  lambda: heartbeat(fetch, now))


def main(fetch=None, event=None) -> int:
    deadline = time.monotonic() + TOTAL_TIMEOUT
    fetch = fetch or (lambda path: gh_api(path, deadline))
    # The pick must never be why a run fails: without an answer, the runner
    # is the one the jobs used before there was a choice.
    try:
        runner, reason = pick(fetch, read_event() if event is None else event,
                              datetime.now(timezone.utc))
    except Exception as e:  # noqa: BLE001 -- any failure means no answer.
        runner = HOSTED
        print(f"::warning::no answer ({type(e).__name__}: {e}); "
              f"using {HOSTED}")
    else:
        if runner == SELF_HOSTED:
            print(f"::notice::macOS jobs go to the self-hosted Mac: {reason}")
        else:
            print(f"{HOSTED}: {reason}")
    write_outputs(runner)
    return 0


if __name__ == "__main__":
    sys.exit(main())
