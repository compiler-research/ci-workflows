#!/usr/bin/env python3
"""Records a pull request's build in its status comment.

Runs in a pull_request_target job, whose token can write: it
reads only GitHub's answers about the pull request and never runs its code.
Branch names and anything else a pull request sets go into the comment in
code spans and into git as plain arguments.

  status.py push    what changed since the build before (with the rebase
                    left out) and the linked branch, if any

A note that cannot be had is left out with a warning: the status comment
is never why a pull request's checks fail.

Reads GITHUB_EVENT_PATH, GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_SERVER_URL,
GITHUB_RUN_ID, and SHOW, LINKED_REPO and HISTORY; writes the range-diff to
GITHUB_STEP_SUMMARY. See docs/ci-status.md.
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "github-lib"))
import status_comment  # noqa: E402
from gh_rest import GitHub, code, escape  # noqa: E402
from status_comment import SHA, short  # noqa: E402

SHOW = {"changes", "linked"}
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
MAX_DIFF = 900 << 10   # bytes; a step summary takes 1 MiB
GIT_TIMEOUT = 120
# What each step may take, however slowly GitHub or git answer: within the
# job's timeout, as a timed-out job fails a check.
BUDGET = {"push": 360}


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


def push(gh, env, event: dict, show: set) -> dict:
    pr = event["pull_request"]
    notes, line = {}, ""
    before = event.get("before") if event.get("action") == "synchronize" \
        else None
    if "changes" in show and before and SHA.fullmatch(before) and \
            before != pr["head"]["sha"]:
        line = best_effort("changes", changes, gh, env, pr, before) or ""
    repo = env.get("LINKED_REPO", "")
    if "linked" in show and repo:
        note = best_effort("linked", linked, gh, repo, pr)
        if note:
            notes["Built with"] = note
    return {"changes": line, "notes": notes,
            "default": {"Built with": "none"}}


def main(argv=None) -> int:
    step = (argv or sys.argv[1:] or [""])[0]
    if step != "push":
        raise SystemExit("usage: status.py push")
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
    # The job runs on Linux; Windows, where the tests also run, has no
    # SIGALRM, and no bound then.
    bounded = hasattr(signal, "SIGALRM")
    if bounded:
        signal.signal(signal.SIGALRM, out_of_time)
        signal.alarm(BUDGET[step])
    try:
        record(GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"]), env,
               event, show, history)
    except OutOfTime as e:
        print(f"::warning title=ci-status::no {step} note ({e})")
    finally:
        if bounded:
            signal.alarm(0)
    return 0


def record(gh, env, event: dict, show: set, history: str):
    pr = event.get("pull_request")
    if not pr:
        print("::notice title=ci-status::not a pull request's event")
        return
    sha = pr["head"]["sha"]
    got = dict(push(gh, env, event, show), push=True)
    best_effort("status comment", status_comment.update, gh, pr["number"],
                lambda data: status_comment.record(data, sha, **got), history,
                # Made on the first push, before most other comments.
                True)


if __name__ == "__main__":
    sys.exit(main())
