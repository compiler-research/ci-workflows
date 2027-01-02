#!/usr/bin/env python3
"""Records a pull request's build in its status comment.

Runs in a workflow_run or check_run job, whose token can write: it reads
only GitHub's answers about the pull request and never runs its code.
Branch names and anything else a pull request sets go into the comment in
code spans and into git as plain arguments.

  status.py push    what changed since the build before (with the rebase
                    left out), the linked branch, if any, and whether
                    ci-workflows was rebuilding its prebuilt caches
  status.py macos   where this build's macOS jobs ran, once its runs have
                    picked
  status.py waiting this build's jobs queued for a self-hosted runner, and
                    the other jobs queued with the same labels in
                    RUNNER_REPOS
  status.py codecov Codecov's patch and project results, and the patch
                    result of the benchmarks' uploads, on its check_run
  status.py completed
                    whether the tests observe the change, from the summary
                    record the finished run uploaded; its benchmarks' Perf
                    note, from its benchmark-report, or from that of a run
                    of PERF_WORKFLOW; whether it was cancelled, or which
                    jobs no runner took

A note that cannot be had is left out with a warning: the status comment
is never why a pull request's checks fail.

Reads GITHUB_EVENT_PATH, GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_SERVER_URL,
GITHUB_RUN_ID, and SHOW, LINKED_REPO, RUNNER_REPOS, HISTORY, BOT_COMMANDS,
RUN_WORKFLOW and PERF_WORKFLOW; writes the range-diff to
GITHUB_STEP_SUMMARY. See docs/ci-status.md.
"""

import functools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "github-lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmark-lib"))
import artifact  # noqa: E402
import bench_report  # noqa: E402
import status_comment  # noqa: E402
from gh_rest import GitHub, code, escape  # noqa: E402
from status_comment import short  # noqa: E402

SHOW = {"changes", "linked", "macos", "codecov", "infra", "waiting",
        "observes", "runs", "perf"}
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
MAX_DIFF = 900 << 10   # bytes; a step summary takes 1 MiB
GIT_TIMEOUT = 120
# The build's runs are created with this job; give them this long to show.
APPEAR = 90
# How long to wait for their picks, and how often to look: at most
# WAIT / POLL rounds of one call for the runs and one per unfinished run.
WAIT = 480
POLL = 40
# And past WAIT, for the last round's calls, before the step gives up.
GRACE = 60
# What each step may take, however slowly GitHub or git answer: within the
# job's timeout together, as a timed-out job fails a check.
BUDGET = {"push": 360, "macos": WAIT + GRACE, "waiting": 60, "codecov": 120,
          "completed": 60}
# Runs that wait for a maintainer's approval, or a deployment's, do nothing
# meanwhile: no pick to wait for.
STALLED = {"action_required", "waiting"}
# The end of the Waiting line while an outside contributor's runs wait for
# a maintainer's approval, as completed, so none of their jobs queue.
HELD = ("the push's runs waited for a maintainer's approval to start "
        "(an outside contributor's pull request).")
BASELINE_LABELS = (status_comment.FULL, status_comment.SKIP)
ACTOR = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
# What pick-macos-runner says when it sends the macOS jobs to the Mac; when
# it does not, they went to GitHub's runners.
MAC_NOTICE = "macOS jobs go to the self-hosted Mac: "
MAC_DOCS = ("https://github.com/compiler-research/ci-workflows/blob/main/"
            "docs/pick-macos-runner.md")
CODECOV = ("codecov/patch", "codecov/project")
# A patch status of the uploads of one flag alone, named after the flag
# ("benchmarks", with flags: [benchmarks] in .codecov.yml), and the query
# that filters Codecov's pull request and commit pages by that flag, as its
# flag selector writes it: flags[0]=<flag> (codecov/gazebo, useNavLinks).
FLAGGED = ("codecov/patch/benchmarks",)
FLAG_QUERY = "flags%5B0%5D="
# Codecov's report link, whole: a ")" or a space would end it early.
CODECOV_URL = re.compile(r"https://app\.codecov\.io/[\w./?=&%-]*", re.ASCII)
# What Codecov's titles look like, and what they say.
CODECOV_TITLE = re.compile(r"[\w%.(),:+ -]{0,200}", re.ASCII)
PATCH = re.compile(r"([\d.]+%) of diff hit \(target ([\d.]+%)\)")
PROJECT = re.compile(r"([\d.]+%) \(([+-][\d.]+%)\) compared to ([0-9a-f]+)")
GLYPH = {"success": " ✅", "failure": " ❌"}
# Other repositories' runs asked for in one call, one page; and one page
# of this build's runs, or of a run's jobs.
RUNS = 30
PAGE = 100
# The Waiting line lists at most this many runs' jobs, this build's runs
# first, then those of at most MAX_REPOS other repositories.
MAX_LISTINGS = 20
MAX_REPOS = 5
# ci-workflows' rebuilds of its prebuilt caches.
CI_WORKFLOWS = "compiler-research/ci-workflows"
# In progress only: it also runs on pull requests, whose runs would push
# an older rebuild off one page of all of them.
REBUILDS = (f"/repos/{CI_WORKFLOWS}/actions/workflows/publish-recipe.yml/"
            f"runs?status=in_progress&per_page={RUNS}")
# observes-change's summary record, which the action downloads from the
# run's artifact. The pull request's own run wrote it: only its test names
# reach the comment, in code spans, at most MAX_NAMES, cut to MAX_NAME.
OBSERVES, SUMMARY = "observes-summary", "observes-change-summary.json"
OBSERVES_KIND = "Tests observe the change"
MAX_NAMES, MAX_NAME = 5, 150
# benchmark-compare's report, which the run's compare job uploaded: its
# classes are taken as given (the note is advisory; the gate is the
# compare job's own check), every other field is checked (bench_report).
REPORT, REPORT_FILE, PERF_KIND = "benchmark-report", "report.json", "Perf"
MAX_JOBS = 3   # the jobs no runner took that the history names


def merge_base(gh, base: str, sha: str):
    """sha's merge base with branch base, or None if GitHub has no sha."""
    try:
        got = gh.call("GET", f"compare/{urllib.parse.quote(base)}...{sha}"
                             "?per_page=1")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return got["merge_base_commit"]["sha"]


def range_diff(url: str, old: str, old_base: str, new: str,
               new_base: str) -> str:
    """git range-diff of the two builds' commits, each on its own base."""
    with tempfile.TemporaryDirectory() as d:
        def git(*args):
            return subprocess.run(
                ["git", "-C", d, "-c", "core.hooksPath=/dev/null", *args],
                capture_output=True, text=True, check=True,
                timeout=GIT_TIMEOUT,
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0")).stdout
        git("init", "-q", "--bare")
        git("remote", "add", "origin", url)
        # Commits and trees only; range-diff fetches the blobs it reads.
        git("fetch", "-q", "--no-tags", "--filter=blob:none", "origin",
            old, new, old_base, new_base)
        return git("range-diff", "--no-color", f"{old_base}..{old}",
                   f"{new_base}..{new}")


def fenced(text: str) -> str:
    data = text.encode()
    if len(data) > MAX_DIFF:
        text = data[:MAX_DIFF].decode(errors="ignore") + "\n… cut\n"
    if not text.endswith("\n"):
        text += "\n"
    fence = "`" * max(3, max(map(len, re.findall("`+", text)),
                             default=0) + 1)
    return f"{fence}\n{text}{fence}\n"


def changes(gh, env, pr: dict, old: str) -> str:
    """The change line of build pr['head']['sha'] against build old."""
    new, base = pr["head"]["sha"], pr["base"]["ref"]
    web = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
    old_base, new_base = merge_base(gh, base, old), merge_base(gh, base, new)
    if old_base is None:
        return f"previous head {short(old)} is gone; no diff"
    compare = f"{web}/compare/{old}..{new}"
    if old_base == new_base:
        return f"[diff since {short(old)}]({compare})"
    try:
        diff = range_diff(f"{web}.git", old, old_base, new, new_base)
    except (subprocess.SubprocessError, OSError) as e:
        print(f"::warning title=ci-status::no range-diff ({type(e).__name__})"
              "; linking the full comparison")
        return (f"rebased since {short(old)}: [full diff, base changes "
                f"included]({compare})")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(f"## Changes in {short(new)} since {short(old)}, the "
                     f"rebase onto {short(new_base)} left out\n\n"
                     + fenced(diff or "(no change to the commits)\n"))
    run = f"{web}/actions/runs/{env['GITHUB_RUN_ID']}"
    return (f"rebased since {short(old)}: [range-diff]({run}) · [full diff, "
            f"base changes included]({compare})")


def linked(gh, linked_repo: str, pr: dict):
    """(key, text) of the branch of the same name in the author's fork of
    linked_repo, as cppjit.yml pairs them; ("none", ...) if there is none."""
    author, branch = pr["user"]["login"], pr["head"]["ref"]
    name = linked_repo.split("/")[1]
    none = ("none", f"{linked_repo}'s default branch: the author's fork has "
                    "no branch named like this one")
    if branch == "main" or not LOGIN.fullmatch(author):
        return none
    try:
        gh.call("GET", f"/repos/{author}/{name}/git/ref/heads/"
                       f"{urllib.parse.quote(branch, safe='/')}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return none
        raise
    pulls = gh.call("GET", f"/repos/{linked_repo}/pulls?state=open&head="
                           f"{author}:{urllib.parse.quote(branch)}")
    num = pulls[0]["number"] if pulls else None
    text = f"{linked_repo} branch {code(f'{author}:{branch}')}"
    text += (f" ({linked_repo}#{num})" if num
             else " (no open pull request from it yet)")
    return f"{author}/{name}:{branch}#{num}", text


class OutOfTime(Exception):
    """The step's time is up: not an OSError, so not asked again."""


def out_of_time(signum, frame):
    raise OutOfTime("the step's time is up")


def best_effort(what: str, fn, *args):
    """fn(*args), or None with a warning if GitHub or git failed it."""
    try:
        return fn(*args)
    except OutOfTime:
        raise
    except Exception as e:  # noqa: BLE001 -- any failure means no note.
        print(f"::warning title=ci-status::no {what} note "
              f"({type(e).__name__}: {escape(str(e))[:500]})")
        return None


def minute(at: str) -> datetime:
    """An ISO time in UTC, to the minute."""
    return datetime.strptime(at[:16], "%Y-%m-%dT%H:%M")


def since(items: list) -> datetime:
    """When the oldest of \\p items, runs or jobs, was created."""
    return minute(min(i["created_at"] for i in items))


span = status_comment.span


def rel(t0: str, at: datetime) -> str:
    """\\p at as an offset from \\p t0, the comment's T:
    T+16m, T-1h05m."""
    m = int((at - minute(t0)).total_seconds()) // 60
    return f"T{'-+'[m >= 0]}{span(abs(m))}"


def rebuilds(gh, env):
    """The Infra line if ci-workflows was rebuilding its prebuilt caches,
    else None; of T, as change() gives it."""
    runs = [r for r in gh.call("GET", REBUILDS)["workflow_runs"]
            if r.get("event") in ("push", "workflow_dispatch")]
    if not runs:
        return None
    web = env.get("GITHUB_SERVER_URL", "https://github.com")
    links = ", ".join(f"[run]({web}/{CI_WORKFLOWS}/actions/runs/"
                      f"{int(r['id'])})" for r in runs)
    start = since(runs)
    return lambda t0: (
        "ci-workflows was rebuilding prebuilt caches since "
        f"{rel(t0, start)} ({links}); a row that failed with 'no prebuilt "
        "for key' may pass when re-run after that.")


def push(gh, env, pr: dict, before, show: set) -> dict:
    """What build pr['head']['sha'] brings; \\p before is the build before
    it, as the status comment has it, or None."""
    notes, line = {}, ""
    if "changes" in show and before:
        line = best_effort("changes", changes, gh, env, pr, before) or ""
    repo = env.get("LINKED_REPO", "")
    if "linked" in show and repo:
        note = best_effort("linked", linked, gh, repo, pr)
        if note:
            notes["Built with"] = note
    return {"changes": line, "notes": notes,
            "default": {"Built with": "none"}}


def picked(job: dict) -> bool:
    """pick-macos.yml's job, as a caller's job names it."""
    return job["name"] == "pick" or job["name"].endswith(" / pick")


def runs_of(gh, sha: str) -> list:
    """Build sha's runs, one page."""
    return gh.call("GET", f"actions/runs?head_sha={sha}&event=pull_request"
                          f"&per_page={PAGE}")["workflow_runs"]


def macos(gh, sha: str, wait=WAIT, appear=APPEAR, poll=POLL,
          sleep=time.sleep) -> dict:
    """Where build sha's macOS jobs went, from its runs' picks: the Mac if a
    pick said so, else GitHub's runners. Waits for the runs to show and for
    their picks to finish. Until a pick has finished, the wait lasts at
    least \\p appear, as runs, and the jobs they call, show late when
    Actions is slow; after that, a run seen to have no pick is not asked
    again."""
    start = time.monotonic()
    done = {}   # run id -> its finished pick jobs, or [] for none
    while True:
        early = time.monotonic() - start < appear
        runs = runs_of(gh, sha)
        pending = False
        for run in runs:
            if run["id"] in done:
                continue
            js = gh.all(f"actions/runs/{run['id']}/jobs", "jobs")
            picks = [j for j in js if picked(j)]
            if picks and all(j["status"] == "completed" for j in picks):
                done[run["id"]] = picks
            elif run["status"] in STALLED | {"completed"}:
                done[run["id"]] = []
            elif picks or not js:
                pending = True
            elif not early:
                done[run["id"]] = []
            # Else it may list a pick yet: asked again, waited for not.
        waited = time.monotonic() - start
        picks = [j for ps in done.values() for j in ps]
        if waited >= wait or not pending and (picks or waited >= appear):
            break
        sleep(poll)
    # A pick that did not finish cleanly said nothing worth repeating.
    picks = [j for j in picks if j.get("conclusion") == "success"]
    if not picks:
        return {}
    for j in picks:
        for a in gh.all(f"check-runs/{j['id']}/annotations"):
            msg = a.get("message") or ""
            if msg.startswith(MAC_NOTICE):
                return {"notes": {"macOS": (
                    "mac", f"⚠️ ran on the [self-hosted Mac]({MAC_DOCS}), "
                    "as GitHub-hosted macOS was not placing jobs: "
                    f"{code(msg[len(MAC_NOTICE):])}")},
                    "default": {"macOS": "hosted"}}
    return {"notes": {"macOS": ("hosted", "back on GitHub-hosted runners")},
            "default": {"macOS": "hosted"}}


def labels(job: dict):
    """A job's labels as a runner matches them, if one is self-hosted."""
    got = frozenset(str(x).lower() for x in job.get("labels") or ())
    return got if "self-hosted" in got else None


def jobs(gh, run: str) -> list:
    """The latest jobs of the run at path \\p run, one page."""
    return gh.call("GET", f"{run}/jobs?filter=latest&per_page={PAGE}")["jobs"]


def attempt_jobs(gh, run: dict) -> list:
    """The jobs of finished run \\p run's attempt, one page: a re-run
    started since has jobs of its own, still running."""
    return gh.call("GET", f"actions/runs/{int(run['id'])}/attempts/"
                          f"{int(run.get('run_attempt') or 1)}/jobs"
                          f"?per_page={PAGE}")["jobs"]


def verdict_job(job: dict) -> bool:
    """Whether \\p job is observes-change's verdict job, as named in the
    workflow or in a reusable workflow it calls."""
    name = job.get("name") or ""
    return name == OBSERVES_KIND or name.endswith(" / " + OBSERVES_KIND)


def waiting(gh, env, sha: str, repos: list) -> dict:
    """The Waiting line of build sha: its jobs queued for a self-hosted
    runner, and the other jobs queued with the same labels in \\p repos,
    from at most MAX_LISTINGS lists of jobs, or that its runs wait for
    approval; of T, as change() gives it. None to remove it."""
    at = minute(status_comment.now())
    runs = runs_of(gh, sha)
    if any(r.get("conclusion") == "action_required" for r in runs):
        return {"now": {"Waiting": lambda t0: f"at {rel(t0, at)}, {HELD}"}}
    mine = [r for r in runs if r["status"] != "completed"]
    whole = len(runs) < PAGE and len(mine) <= MAX_LISTINGS
    queued = {}   # label set -> its jobs
    for run in mine[:MAX_LISTINGS]:
        js = jobs(gh, f"actions/runs/{int(run['id'])}")
        whole = whole and len(js) < PAGE
        for j in js:
            if j["status"] == "queued" and labels(j):
                queued.setdefault(labels(j), []).append(j)
    if not queued:
        return {"now": {"Waiting": None}}
    # The other runs, each once, the queued ones of every repository first;
    # none if this build's runs took every listing. This build's runs and
    # this job's own are left out.
    ours = {int(r["id"]) for r in runs} | {int(env.get("GITHUB_RUN_ID") or 0)}
    left = MAX_LISTINGS - len(mine)
    found, rest = {}, left > 0   # run id -> repo
    for state in ("queued", "in_progress") if rest else ():
        for repo in repos:
            got = best_effort(f"waiting ({repo})", gh.call, "GET",
                              f"/repos/{repo}/actions/runs?status={state}"
                              f"&per_page={RUNS}")
            rest = rest and got is not None and \
                len(got["workflow_runs"]) < RUNS
            for r in (got or {}).get("workflow_runs", ()):
                if int(r["id"]) not in ours:
                    found[int(r["id"])] = repo
    rest = rest and len(found) <= left
    counts = dict.fromkeys(queued, 0)
    for rid, repo in list(found.items())[:left]:
        js = best_effort(f"waiting ({repo})", jobs, gh,
                         f"/repos/{repo}/actions/runs/{rid}")
        rest = rest and js is not None and len(js) < PAGE
        for j in js or ():
            if j["status"] == "queued" and labels(j) in counts:
                counts[labels(j)] += 1
    named = ", ".join(r.split("/")[1] for r in repos)
    parts = []
    for k, js in sorted(queued.items(), key=lambda kj: min(
            j.get("created_at") or "" for j in kj[1])):
        # As this build's workflow wrote them: the pull request's text.
        shown = code("[" + ", ".join(map(str, js[0]["labels"])) + "]")
        n, m = len(js), counts[k]
        part = (f"{'' if whole else 'at least '}{n} job{'s' * (n != 1)} "
                f"for {shown} had waited "
                f"{span(max(0, int((at - since(js)).total_seconds()) // 60))}")
        if repos and m:
            part += (f"; {'' if rest else 'at least '}{m} other "
                     f"job{'s' * (m != 1)} {'was' if m == 1 else 'were'} "
                     f"queued with the same labels in {named}")
        parts.append(part)
    return {"now": {"Waiting": lambda t0: f"at {rel(t0, at)}, "
                    + " · ".join(parts) + "."}}


def codecov(gh, sha: str) -> dict:
    """Codecov's finished checks on sha, as one note."""
    found = {}
    for name in CODECOV + FLAGGED:
        for r in gh.call("GET", f"commits/{sha}/check-runs?check_name="
                                f"{name}")["check_runs"]:
            if (r.get("app") or {}).get("slug") == "codecov" and \
                    r["status"] == "completed":
                found.setdefault(name, r)
    if not found:
        return {}

    def title(r, glyph=GLYPH):
        t = (r.get("output") or {}).get("title") or ""
        if m := PATCH.fullmatch(t):
            t = f"{m[1]} (target {m[2]})"
        elif m := PROJECT.fullmatch(t):
            t = f"{m[1]} ({m[2]} vs {m[3]})"
        elif not CODECOV_TITLE.fullmatch(t):
            t = code(t)
        return t + glyph.get(r.get("conclusion"), "")
    parts = [f"{name.split('/')[1]} {title(r)}"
             for name, r in sorted(found.items()) if name in CODECOV]
    links = []
    url = next(iter(found.values())).get("details_url") or ""
    if CODECOV_URL.fullmatch(url):
        links.append(f"[Codecov report]({url})")
    for name in FLAGGED:
        if r := found.get(name):
            _, kind, flag = name.split("/")
            # Informational (docs/ci-status.md), so always a success: only
            # a failure is news.
            parts.append(f"{flag} {kind} "
                         f"{title(r, {'failure': GLYPH['failure']})}")
            url = r.get("details_url") or ""
            # Filtered to the flag when Codecov gives the diff a percentage.
            if PATCH.fullmatch((r.get("output") or {}).get("title") or "") \
                    and CODECOV_URL.fullmatch(url) and "?" not in url:
                links.append(f"[{flag}]({url}?{FLAG_QUERY}{flag})")
    key = " · ".join(parts)
    return {"notes": {"Coverage": (key, " · ".join([key] + links))}}


def names(got) -> list:
    if not (isinstance(got, list) and all(isinstance(n, str) for n in got)):
        raise ValueError("not a list of test names")
    return got


def observed(record, url: str) -> dict:
    """The note of an observes-change summary record; \\p url links its
    run."""
    verdict = record.get("verdict") if isinstance(record, dict) else None
    blind = names(record.get("blind", [])) if verdict else []
    if verdict == "observed" and not blind:
        return {"notes": {OBSERVES_KIND: ("observed", "✅")}}
    if verdict != "blind" or not blind:
        raise ValueError("not a summary record")
    comments = set(names(record.get("comments_only", [])))
    parts = [code(n if len(n) <= MAX_NAME else n[:MAX_NAME] + "…")
             + (" (only comments or layout changed)" if n in comments else "")
             for n in blind[:MAX_NAMES]]
    more = len(blind) - MAX_NAMES
    key = (f"❌ {len(blind)} blind: {', '.join(parts)}"
           + (f" and {more} more" if more > 0 else ""))
    if comments & set(blind):
        key += ("; move a comment-only edit out of the change, or label "
                f"`{status_comment.SKIP}`")
    return {"notes": {OBSERVES_KIND: (key, f"{key} · [run]({url})")}}


def run_url(env, run: dict) -> str:
    web = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
    return f"{web}/actions/runs/{int(run['id'])}"


def observes(gh, env, run: dict, listed=None) -> dict:
    """The note of the summary record run \\p run uploaded. Its verdict
    job, the one named OBSERVES_KIND, succeeds without one when it has
    nothing to decide (no touched tests, or the skip label): no note then,
    nor for a run without that job, or with it unfinished. listed() gives
    the run's jobs. A job that ended otherwise without a
    record, and a record that does not read, have a note that says so. A
    run that waited for a maintainer's approval has none yet: its real
    completion brings it."""
    if run.get("conclusion") in STALLED:
        return {}
    url = run_url(env, run)

    def none(what):
        text = f"{what} for `{run['head_sha'][:7]}` · [run]({url})"
        return {"notes": {OBSERVES_KIND: (what, text)}}
    try:
        raw = artifact.fetch(gh, run, OBSERVES, SUMMARY)
        if raw is not None:
            return observed(json.loads(raw), url)
    except ValueError as e:
        print(f"::warning title=ci-status::no valid observes summary "
              f"({type(e).__name__}: {escape(str(e))[:500]})")
        return none("no valid verdict")
    listed = listed or (lambda: attempt_jobs(gh, run))
    job = next(filter(verdict_job, listed()), None)
    if job is None or job.get("conclusion") in ("success", None):
        return {}
    return none("no verdict")


def perf(gh, env, run: dict, pr: dict, commands: bool = False) -> dict:
    """The Perf note of run \\p run's benchmark-report for \\p pr and, as
    "attributed", the note again, given the status comment's data, saying
    who accepted which row from the bot's state alone: the report comes
    from the pull request's run, which could forge it. Only for the pull
    request whose head is the run's: its repository, branch and commit
    (another fork's can share the commit). A run that uploaded no report,
    or one that does not read, is not of its head or whose base is not in
    the pull request's base branch, has a note that says so. A run that
    waited for a maintainer's approval has none yet: its real completion
    brings it."""
    repo = (run.get("head_repository") or {}).get("full_name")
    if not (pr["head"]["sha"] == run["head_sha"]
            and (pr["head"].get("repo") or {}).get("full_name") == repo
            and pr["head"]["ref"] == run.get("head_branch")) or \
            run.get("conclusion") in STALLED:
        return {}
    url = run_url(env, run)

    def none(what):
        text = f"{what} for `{run['head_sha'][:7]}` · [run]({url})"
        return {"notes": {PERF_KIND: (what, text, [])}, "red": []}
    try:
        raw = artifact.fetch(gh, run, REPORT, REPORT_FILE)
        if raw is None:
            return none("no report")
        report = bench_report.parse(raw, run["head_sha"])
        got = gh.call("GET", f"compare/{report['base_sha']}..."
                             f"{urllib.parse.quote(pr['base']['ref'])}"
                             "?per_page=1")
        if got.get("status") not in ("ahead", "identical"):
            raise ValueError(f"base {short(report['base_sha'])} is not in "
                             f"{pr['base']['ref']}")
    except ValueError as e:
        print(f"::warning title=ci-status::no valid Perf report "
              f"({type(e).__name__}: {escape(str(e))[:500]})")
        return none("no valid report")
    repo = env["GITHUB_REPOSITORY"]

    def attributed(data):
        return bench_report.note(
            report, url, code, commands, repo,
            status_comment.accepted_by(data, repo, int(pr["number"])))
    return {"notes": {PERF_KIND: bench_report.note(
                report, url, code, commands, repo)},
            "red": bench_report.red_rows(report), "attributed": attributed}


def unstarted(job: dict) -> bool:
    """A job that no runner took, as actions/all-passed tells it."""
    return job.get("conclusion") == "cancelled" and not job.get("steps")


def ended(gh, run: dict, pr: dict, listed=None) -> list:
    """How finished run \\p run ended, as (key, text) events of its build,
    once per attempt: cancelled, maybe after a newer push to \\p pr; else
    the jobs no runner took, which a cancelled run's would not tell;
    listed() gives the run's jobs."""
    key = f"run {int(run['id'])}/{int(run.get('run_attempt') or 1)}"
    if run.get("conclusion") == "cancelled":
        text = "CI cancelled"
        if pr["head"]["sha"] != run["head_sha"]:
            text += f"; {short(pr['head']['sha'])} was pushed since"
        return [(f"{key} cancelled", text)]
    listed = listed or (lambda: attempt_jobs(gh, run))
    names = sorted(j["name"] for j in listed() if unstarted(j))
    more = len(names) - MAX_JOBS
    return [(f"{key} no runner", f"{len(names)} job{'s' * (len(names) != 1)}"
             f" ended with no runner: "
             + ", ".join(code(n) for n in names[:MAX_JOBS])
             + (f" and {more} more" if more > 0 else ""))] if names else []


def pulls_of(gh, sha: str, run=None) -> list:
    """The open pull requests whose head is sha: a check run on a fork's
    commit does not name them, and another fork's can share the commit.
    With none, those from \\p run's branch, if given, whatever their head
    now."""
    pulls = gh.all("pulls")
    got = [p for p in pulls if p["head"]["sha"] == sha]
    repo = (run or {}).get("head_repository") or {}
    if got or not repo.get("full_name"):
        return got
    return [p for p in pulls
            if (p["head"].get("repo") or {}).get("full_name")
            == repo["full_name"] and p["head"]["ref"] == run["head_branch"]]


def main(argv=None) -> int:
    step = (argv or sys.argv[1:] or [""])[0]
    if step not in BUDGET:
        raise SystemExit("usage: status.py push|macos|waiting|codecov|"
                         "completed")
    env = os.environ
    with open(env["GITHUB_EVENT_PATH"]) as fh:
        event = json.load(fh)
    # The repository's own settings: a mistake there fails loudly.
    show = {s.strip() for s in env.get("SHOW", "").split(",") if s.strip()}
    if show - SHOW:
        raise SystemExit(f"error: show {', '.join(sorted(show - SHOW))}: "
                         f"not one of {', '.join(sorted(SHOW))}")
    history = env.get("HISTORY") or "details"
    if history not in status_comment.HISTORY:
        raise SystemExit(f"error: history {history!r} is not one of "
                         f"{', '.join(status_comment.HISTORY)}")
    repo = env.get("LINKED_REPO", "")
    if repo and not REPO.fullmatch(repo):
        raise SystemExit(f"error: linked-repo {repo!r} is not owner/name")
    bot = env.get("BOT_COMMANDS") or "false"
    if bot not in ("true", "false"):
        raise SystemExit(f"error: bot-commands {bot!r} is not true or false")
    repos = [r.strip() for r in env.get("RUNNER_REPOS", "").split(",")
             if r.strip()]
    # Named by the part after the slash, so each once.
    if len(repos) > MAX_REPOS or not all(map(REPO.fullmatch, repos)) or \
            len({r.split("/")[-1] for r in repos}) < len(repos):
        raise SystemExit(f"error: runner-repos {', '.join(repos)}: not at "
                         f"most {MAX_REPOS} owner/name of different names")
    # Why: a benchmarks workflow of its own finishes long before the CI
    # run, whose slowest job it would otherwise wait for: its runs bring
    # the Perf note alone, and the followed workflow's runs none.
    bench = env.get("PERF_WORKFLOW", "")
    if bench and bench != env.get("RUN_WORKFLOW"):
        if (event.get("workflow_run") or {}).get("path") == bench:
            show &= {"perf"}
        else:
            show.discard("perf")
    if step != "push" and step not in show and not (
            step == "completed" and show & {"observes", "runs", "perf"}):
        return 0
    # The job runs on Linux; Windows, where the tests also run, has no
    # SIGALRM, and no bound then.
    bounded = hasattr(signal, "SIGALRM")
    if bounded:
        signal.signal(signal.SIGALRM, out_of_time)
        signal.alarm(BUDGET[step])
    try:
        record(GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"]), env,
               event, step, show, history, repos, bot == "true")
    except OutOfTime as e:
        print(f"::warning title=ci-status::no {step} note ({e})")
    finally:
        if bounded:
            signal.alarm(0)
    return 0


def change(data: dict, sha: str, got: dict, settings=None,
           by=None) -> bool:
    """Applies a step's answer \\p got to the comment's data: the notes of
    build sha and, under "now", its lines about now: a text, or a function
    to one of T, when the comment noted the build, which it shows. Settings
    that differ from the comment's were changed by hand: they go into
    build sha's history, as by(settings) tells, only then asked."""
    got = dict(got)
    now = got.pop("now", {})
    recheck = got.pop("recheck", None)
    attributed = got.pop("attributed", None)
    if attributed and PERF_KIND in got.get("notes", {}):
        got["notes"] = {**got["notes"], PERF_KIND: attributed(data)}
    # A push between the check and the write: a Perf note only for a build
    # the comment has, or the pull request's head as of now.
    if recheck and not any(b["sha"] == sha for b in data["builds"]) and \
            best_effort("perf", recheck) != sha:
        got["notes"] = {k: v for k, v in got.get("notes", {}).items()
                        if k != PERF_KIND}
    # The red rows of the head's Perf note: what /ci perf accept takes, as
    # many as fit beside the accepted ones.
    red = got.pop("red", None)
    perf = data.get("perf", {})
    if red is not None:
        red = status_comment.perf_fit(red, status_comment.MAX_PERF_CHARS - (
            status_comment.perf_chars(perf.get("accepted", []))))
    if red is not None and PERF_KIND in got.get("notes", {}) and \
            (perf.get("sha"), perf.get("red")) != (sha, red):
        data["perf"] = dict(perf, sha=sha, red=red)
        news = True
    else:
        news = False
    events, old = got.pop("events", []), got.pop("old", False)
    news = status_comment.record(data, sha, **got) or news
    # event() makes the build, on top: not for one a newer push followed.
    if not old or any(b["sha"] == sha for b in data["builds"]):
        for key, text in events:
            news = status_comment.event(data, sha, key, text) or news
    if settings is not None:
        news = status_comment.settle(
            data, sha, settings,
            lambda: (by or seen)(settings)) or news
    t0 = next((b["at"] for b in data["builds"] if b["sha"] == sha), None)
    if t0 is None:   # Not in the comment: no lines about now of it.
        return news
    now = {k: t(t0) if callable(t) else t for k, t in now.items()}
    # No event tells of the approval; Codecov's results, from the build's
    # runs, mean they started.
    if "Coverage" in got.get("notes", {}) and \
            data.get("now", {}).get("Waiting", "").endswith(HELD):
        now["Waiting"] = None
    return status_comment.present(data, sha, now) or news


def seen(settings: dict) -> tuple:
    how = "set" if settings else "removed"
    return (f"{status_comment.described(settings)} (label {how} by hand, "
            "seen then)", "")


def labelled(gh, num: int, settings: dict) -> tuple:
    """Who changed a baseline label last, and when, from the pull
    request's events, for its history: (text, time). As seen() when they
    cannot be read, or the latest is not on their first page."""
    try:
        events = gh.call("GET", f"issues/{num}/events?per_page={PAGE}")
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return seen(settings)
    hits = [e for e in events if e.get("event") in ("labeled", "unlabeled")
            and (e.get("label") or {}).get("name") in BASELINE_LABELS]
    if not hits or len(events) >= PAGE:
        return seen(settings)
    e = hits[-1]
    actor = (e.get("actor") or {}).get("login") or ""
    actor = f"`{actor}`" if ACTOR.fullmatch(actor) else code(actor)
    how = "set" if e["event"] == "labeled" else "removed"
    return (f"{status_comment.described(settings)} (label {how} by {actor})",
            (e.get("created_at") or "")[:16] + "Z")


def record(gh, env, event: dict, step: str, show: set, history: str,
           repos, bot: bool = False):
    if step == "codecov":
        sha = event["check_run"]["head_sha"]
    else:
        run = event.get("workflow_run") or {}
        if run.get("event") != "pull_request":
            print("::notice title=ci-status::not a pull request's run")
            return
        sha = run["head_sha"]
    # By the commit: a run on a fork's commit names no pull request, and
    # another fork's can share the commit.
    prs = best_effort("pull request", pulls_of, gh, sha, run
                      if step == "completed" and "runs" in show
                      and run.get("conclusion") == "cancelled" else None) or []
    if not prs:
        print("::notice title=ci-status::no pull request to note this on")
        return
    if step == "macos":
        got = best_effort("macOS", macos, gh, sha)
    elif step == "waiting":
        got = best_effort("waiting", waiting, gh, env, sha, repos)
    elif step == "codecov":
        got = best_effort("Codecov", codecov, gh, sha)
    elif step == "completed":
        # Why: workflow_run matches its workflows by name, which a fork's
        # workflow can take: artifacts only of the expected file's runs.
        bench = env.get("PERF_WORKFLOW", "")
        expected = bool(show & {"observes", "perf"}) and best_effort(
            "artifacts", artifact.check_run, run, env["GITHUB_REPOSITORY"],
            bench if bench and run.get("path") == bench
            else env.get("RUN_WORKFLOW", ""))
        # Each once, and only for the pull request whose head the run is.
        listed = functools.cache(lambda: attempt_jobs(gh, run))
        note = functools.cache(
            lambda: best_effort("observes", observes, gh, env, run, listed)
            if expected and "observes" in show else {})
    infra = None
    if step == "push" and "infra" in show:
        infra = best_effort("infra", rebuilds, gh, env)
    for pr in prs:
        if step == "push":
            before = best_effort("changes", status_comment.previous, gh,
                                 pr["number"], sha)
            got = dict(push(gh, env, pr, before, show), push=True,
                       now={"Infra": infra, "Waiting": None})
        old = pr["head"]["sha"] != sha
        if step == "completed":
            # A newer push followed: only the build's history takes how
            # its run ended.
            got = dict({} if old else note() or {}, old=old)
            if "perf" in show and expected and not old:
                more = best_effort("perf", perf, gh, env, run, pr,
                                   bot) or {}
                if more:
                    got["notes"] = {**got.get("notes", {}),
                                    **more["notes"]}
                    got["red"] = more["red"]
                    if "attributed" in more:
                        got["attributed"] = more["attributed"]
                    got["recheck"] = lambda: gh.call(
                        "GET", f"pulls/{int(pr['number'])}")["head"]["sha"]
            if "runs" in show:
                got["events"] = best_effort("runs", ended, gh, run, pr,
                                            listed) or []
            if not got.get("notes") and not got.get("events"):
                continue
        if not got:
            continue
        # With bot commands, the settings the labels give, so that one set
        # by hand shows too; in the head's history only.
        settings = status_comment.settings_of(
            [lab.get("name") for lab in pr.get("labels") or []]) \
            if bot and not old else None
        num = pr["number"]
        best_effort("status comment", status_comment.update, gh, num,
                    lambda data: change(data, sha, got, settings,
                                        lambda s: labelled(gh, num, s)),
                    history,
                    # Made on the first push, before most other comments.
                    step == "push",
                    # Only a repository that says so links the commands: a
                    # ci-status without the input leaves a bot's link be.
                    bot or None)


if __name__ == "__main__":
    sys.exit(main())
