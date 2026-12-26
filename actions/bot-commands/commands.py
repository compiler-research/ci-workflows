#!/usr/bin/env python3
"""Carries out the /ci commands of a pull-request comment.

Runs in the issue_comment job of .github/workflows/bot-commands.yml, whose
token can write: it reads the comment from the event and GitHub's answers
about the pull request, and never checks out or runs the pull request's
code. Who may do what comes from the caller's ci-users input, or else
the file ci-users-file (.github/ci-users) on the repository's default
branch, read through the API.

A comment mails everyone watching, so it posts one only for /ci help, and
for a listed user's /ci line whose verb or option it does not know,
saying what is valid, never what was typed. Otherwise it reacts to the
command's comment and, for a listed user, says what it did in the status
comment ci-status keeps (docs/ci-status.md), which is edited in place and
mails no one: a "Commands" note of the latest comments, the "Settings"
line the pull request's labels give, and in the push's history every
command and what it changed. A user who is not listed gets a confused
reaction and nothing else, unless the comment holds /ci help alone. Of
the comment, only the names of known verbs and options go into the
status comment or a reply. See docs/bot-commands.md.

Reads GITHUB_EVENT_PATH, GITHUB_REPOSITORY, GITHUB_SERVER_URL, CI_USERS,
CI_USERS_FILE, GITHUB_TOKEN
(reactions, replies, labels, re-runs) and STATUS_TOKEN (the status
comment, which is the job's own token's, as ci-status writes it).
"""

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "github-lib"))
import status_comment  # noqa: E402
from gh_rest import GitHub, code  # noqa: E402
from status_comment import FULL, SKIP  # noqa: E402

PREFIX = "/ci"
FENCE = re.compile(r"\s{0,3}(```|~~~)")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
USERS = ".github/ci-users"
# A repository-relative path, with no "." or ".." part.
FILE = re.compile(r"(?!\.\.?(/|$))[\w.-]+(/(?!\.\.?(/|$))[\w.-]+)*",
                  re.ASCII)
# A verb, its options, and what none means; None: one is needed. help
# takes a verb, or ignores what follows it.
VERBS = {
    "help": (None, ""),
    "rerun": ({"failed", "all"}, "failed"),
    "baseline": ({"full", "skip", "auto"}, None),
}
# What anyone may ask; the rest is for the CI users, and a
# comment with any of the rest is answered only for them.
ANYONE = {"help"}
# The label each baseline setting sets; auto sets neither.
MODE = {"full": FULL, "skip": SKIP, "auto": None}
DOCS = ("https://github.com/compiler-research/ci-workflows/blob/main/"
        "docs/bot-commands.md")
USAGE = {
    "help": "`/ci help [verb]`: this list, or one verb's; for anyone. "
            "`/ci` alone is `/ci help`.",
    "rerun": "`/ci rerun [failed|all]`: re-run the failed, cancelled and "
             "timed-out jobs (`failed`, the default), or every job (`all`), "
             "of the head commit's CI.",
    "baseline": "`/ci baseline full|skip|auto`: how observes-change measures "
                "the change from the next run on: every platform re-checks "
                f"the touched tests (`full`, the `{FULL}` label), there is no "
                f"baseline to measure against (`skip`, the `{SKIP}` label), "
                "or as usual (`auto`). A setting: it re-runs nothing, so "
                "follow it with `/ci rerun all`.",
}
FIRST = f"CI commands, one per line of a comment, each starting `{PREFIX} `:"
HELP = "\n".join(
    [FIRST, ""] + [f"- {USAGE[v]}" for v in ("rerun", "baseline", "help")]
    + ["", "All but `/ci help` are for the repository's CI users. "
       f"What was done goes into the CI status comment. "
       f"See [bot commands]({DOCS})."])
# What a run must have ended as to be re-run: never action_required, a
# fork's run that waits for a maintainer's approval.
FAILED = {"failure", "cancelled", "timed_out"}
ENDED = FAILED | {"success"}
KIND = "Commands"
# The note keeps the latest comments' entries, newest first.
MAX_ENTRIES = 3
SEP = " · "
HELP_AGAIN = timedelta(minutes=10)
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")


def parse(body: str) -> list:
    """The commands of a comment, in order, each once, as (verb, option,
    valid): a line that is "/ci" or starts with "/ci ", from its first
    character, outside a code fence; "/ci" alone is help. Any other line
    is prose. An unknown verb or option is not kept."""
    out, fenced = [], False
    for line in body.splitlines():
        if FENCE.match(line):
            fenced = not fenced
            continue
        words = line.split()
        if fenced or not words or words[0] != PREFIX or \
                not line.startswith(PREFIX):
            continue
        verb, opts = (words[1], words[2:]) if len(words) > 1 else ("help", [])
        if verb not in VERBS:
            cmd = ("", "", False)
        elif VERBS[verb][0] is None:
            cmd = (verb, opts[0] if opts and opts[0] in VERBS else "", True)
        else:
            subs, default = VERBS[verb]
            opt = (opts or [default])[0] if len(opts) < 2 else None
            cmd = (verb, opt, True) if opt in subs else (verb, "", False)
        if cmd not in out:
            out.append(cmd)
    return out


def logins(text: str, where: str) -> set:
    """The logins in \\p text, lowercased: separated by spaces, commas or
    lines; "#" starts a comment. A word that is not a login is left out,
    with a warning naming \\p where."""
    out = set()
    for line in text.splitlines():
        for word in re.split(r"[\s,]+", line.split("#", 1)[0]):
            if LOGIN.fullmatch(word):
                out.add(word.lower())
            elif word:
                print(f"::warning title=bot-commands::{where}: not a login: "
                      f"{word[:40]!r}")
    return out


def users(gh, ref: str, path: str = USERS):
    """The logins of file \\p path on branch \\p ref; None if missing."""
    try:
        got = gh.call("GET", f"contents/{urllib.parse.quote(path)}?ref="
                      + urllib.parse.quote(ref, safe=""))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    text = base64.b64decode(got.get("content") or "").decode("utf-8", "replace")
    return logins(text, path)


def listed_users(gh, ref: str, inline: str = "", path: str = USERS):
    """The CI users: the inline list when it names anyone, else the file
    at \\p path on branch \\p ref. Both come from the default branch: an
    issue_comment run uses its caller workflow, which a pull request
    cannot change."""
    if "".join(line.split("#", 1)[0] for line in inline.splitlines()).strip():
        return logins(inline, "ci-users")
    return users(gh, ref, path)


def allowed(login: str, listed) -> bool:
    return listed is not None and login.lower() in listed


def head_runs(gh, sha: str) -> list:
    """The pull-request runs of commit \\p sha, one page."""
    return gh.call("GET", f"actions/runs?head_sha={sha}&event=pull_request"
                   "&per_page=100")["workflow_runs"]


def rerun(gh, sha: str, failed: bool, before: str) -> dict:
    """Re-runs the runs of \\p sha made before \\p before, the command's
    time, so a push after the command brings nothing its writer did not
    see: their failed and cancelled jobs, or with not \\p failed, all of
    them. Each run on its own: the runs re-run, with the attempt each
    starts, those still running, and those GitHub refused, with why."""
    got = {"done": [], "busy": [], "failed": []}
    for run in head_runs(gh, sha):
        if not str(run.get("created_at") or "~") < before:
            continue
        rid = int(run["id"])
        if run.get("status") != "completed":
            got["busy"].append(rid)
            continue
        if run.get("conclusion") not in (FAILED if failed else ENDED):
            continue
        try:
            gh.call("POST", f"actions/runs/{rid}/"
                    + ("rerun-failed-jobs" if failed else "rerun"), safe=True)
        except urllib.error.URLError as e:
            got["failed"].append((rid, why(e)))
            continue
        attempt = run.get("run_attempt")
        got["done"].append((rid, attempt + 1 if type(attempt) is int
                            else None))
    return got


def baseline(gh, pr: int, mode: str) -> dict:
    """Sets the label of \\p mode, taking the other one away. A setting:
    it re-runs nothing."""
    want = MODE[mode]
    for lab in (FULL, SKIP):
        if lab == want:
            gh.call("POST", f"issues/{pr}/labels", {"labels": [lab]},
                    safe=True)
            continue
        try:
            gh.call("DELETE", f"issues/{pr}/labels/"
                    + urllib.parse.quote(lab, safe=""))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    return {}


def why(e: Exception) -> str:
    return (f"GitHub answered {e.code}" if isinstance(e, urllib.error.HTTPError)
            else "GitHub did not answer")


def execute(gh, pr: dict, cmd, before: str) -> tuple:
    """(ok, what was done) for one valid command of a listed user."""
    verb, opt, _ = cmd
    try:
        if verb == "rerun":
            got = rerun(gh, pr["head"]["sha"], opt == "failed", before)
            return not got["failed"], got
        return True, baseline(gh, pr["number"], opt)
    except urllib.error.URLError as e:
        return False, {"error": f"failed: {why(e)}"}


def who(login: str) -> str:
    """A login, in a code span; one GitHub gave matches LOGIN."""
    return f"`{login}`" if LOGIN.fullmatch(login) else code(login)


def told(gh, cmd, got: dict, was: dict) -> str:
    """What one command did; \\p was is the settings before."""
    verb, opt, _ = cmd
    say = f"`/ci {verb} {opt}`"
    if "error" in got:
        return f"{say} {got['error']}"
    if verb == "baseline":
        return f"{say} set (was {was.get('baseline', 'auto')})"

    def run(rid, attempt=None):
        return (f"[{rid}]({SERVER}/{gh.repo}/actions/runs/{rid})"
                + (f" → attempt {attempt}" if attempt else ""))
    parts = []
    if got["done"]:
        parts.append("re-ran " + ", ".join(run(*d) for d in got["done"]))
    parts += [f"not {run(rid)} ({reason})" for rid, reason in got["failed"]]
    if got["busy"]:
        parts.append("not " + ", ".join(map(run, got["busy"]))
                     + ", still running")
    return f"{say} " + (", ".join(parts) or "nothing to re-run")


def entry(gh, login: str, num: int, cid: int, cmds, results,
          was: dict) -> str:
    """One comment's record, for its push's history and the Commands note:
    "; " between commands, " · " between fields."""
    out = f"{who(login)}: " + "; ".join(
        told(gh, c, got, was) for c, (_, got) in zip(cmds, results))
    if any(v == "baseline" for v, _, _ in cmds) and \
            not any(v == "rerun" for v, _, _ in cmds):
        out += f"{SEP}applies from the next run: `/ci rerun all`"
    return out + f"{SEP}[comment]({SERVER}/{gh.repo}/pull/{num}" \
        f"#issuecomment-{cid})"


def change(data: dict, sha: str, cid: int, text: str, settings: dict) -> bool:
    """Puts a comment's record into the status comment's data: build
    \\p sha's history; the Commands note, the latest MAX_ENTRIES comments'
    records, newest first, each with its commit; and the settings the
    labels now give."""
    news = status_comment.event(data, sha, f"comment {cid}", text)
    latest = [(b["sha"], e["text"]) for b in data["builds"]
              for e in reversed(b.get("events", []))
              if e["key"].startswith("comment ")][:MAX_ENTRIES]
    note = SEP.join(t.replace(":", f" at {status_comment.short(s)}:", 1)
                    for s, t in latest)
    news = status_comment.record(data, sha, notes={KIND: (str(cid), note)}) \
        or news
    # Set with the commands, not by hand: no event of its own.
    was = data.pop("settings", {})
    if settings:
        data["settings"] = dict(settings)
    return news or settings != was


def reply(cmds) -> str:
    """The one reply a comment may get: the help, or what is valid where a
    verb or option was not; what was typed is not repeated."""
    helps = [o for v, o, _ in cmds if v == "help"]
    if helps:
        return (f"{USAGE[helps[0]]}\n\nSee [bot commands]({DOCS})."
                if helps[0] else HELP)
    bad = ["`/ci` takes a verb: " + ", ".join(f"`{v}`" for v in VERBS)
           ] if ("", "", False) in cmds else []
    bad += [USAGE[v] for v, _, ok in cmds if v and not ok]
    return "\n\n".join(bad + [f"See [bot commands]({DOCS})."]) if bad else ""


def helped(gh, pr: int, first: str) -> bool:
    """Whether a bot posted a reply starting \\p first on \\p pr in the
    last HELP_AGAIN: a burst of /ci help gets it once."""
    since = (datetime.now(timezone.utc) - HELP_AGAIN).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    got = gh.call("GET", f"issues/{pr}/comments?since={since}&per_page=100")
    return any((c.get("user") or {}).get("type") == "Bot"
               and (c.get("body") or "").startswith(first) for c in got)


def react(gh, cid: int, content: str) -> None:
    try:
        gh.call("POST", f"issues/comments/{cid}/reactions",
                {"content": content}, safe=True)
    except urllib.error.URLError as e:
        print(f"::warning title=bot-commands::no reaction ({e})")


def handle(gh, status_gh, event: dict, inline: str = "",
           path: str = USERS) -> None:
    comment, issue = event["comment"], event["issue"]
    if event.get("action") != "created" or "pull_request" not in issue or \
            (comment.get("user") or {}).get("type") == "Bot":
        return
    cmds = parse(comment.get("body") or "")
    if not cmds:
        return
    cid, login = int(comment["id"]), comment["user"]["login"]
    num = int(issue["number"])
    if any(v not in ANYONE for v, _, _ in cmds):
        # The default branch's list: a pull request's base can be any
        # branch, one its author pushed included.
        try:
            listed = listed_users(gh, event["repository"]["default_branch"],
                                  inline, path)
        except urllib.error.URLError:
            react(gh, cid, "confused")
            raise
        if not allowed(login, listed):
            react(gh, cid, "confused")
            return
    react(gh, cid, "eyes")
    ok = False
    try:
        todo = [c for c in cmds if c[2] and c[0] != "help"]
        results, noted = [], True
        if todo:
            pr = gh.call("GET", f"pulls/{num}")
            results = [execute(gh, pr, c, comment["created_at"])
                       for c in todo]
            noted = record(gh, status_gh, pr, cid, login, todo, results)
        answer = reply(cmds)
        if answer and any(v == "help" for v, _, _ in cmds) and \
                helped(gh, num, answer.splitlines()[0]):
            answer = ""
        if answer:
            gh.call("POST", f"issues/{num}/comments", {"body": answer})
        ok = noted and all(c[2] for c in cmds) and \
            all(done for done, _ in results)
    finally:
        react(gh, cid, "+1" if ok else "confused")


def record(gh, status_gh, pr: dict, cid: int, login: str, cmds,
           results) -> bool:
    """Writes what the commands did to the status comment; whether it was
    written: a record lost is a failure, which the reaction shows."""
    num, sha = pr["number"], pr["head"]["sha"]
    try:
        # As the labels are now, however they were set.
        settings = status_comment.settings_of(
            [lab["name"] for lab in
             gh.call("GET", f"issues/{num}/labels?per_page=100")])
        status_comment.update(
            status_gh, num,
            lambda data: change(data, sha, cid, entry(
                gh, login, num, cid, cmds, results,
                data.get("settings", {})), settings),
            create=True, commands=True)
        return True
    except Exception as e:  # noqa: BLE001 -- the reaction says it.
        print("::warning title=bot-commands::no status note "
              f"({type(e).__name__})")
        return False


def main() -> int:
    env = os.environ
    # The repository's own settings: a mistake there fails loudly.
    path = env.get("CI_USERS_FILE") or USERS
    if not FILE.fullmatch(path):
        raise SystemExit(f"error: ci-users-file {path!r} is not a path "
                         "relative to the repository, without . or ..")
    with open(env["GITHUB_EVENT_PATH"]) as fh:
        event = json.load(fh)
    repo = env["GITHUB_REPOSITORY"]
    handle(GitHub(repo, env["GITHUB_TOKEN"]),
           GitHub(repo, env.get("STATUS_TOKEN") or env["GITHUB_TOKEN"]), event,
           env.get("CI_USERS", ""), path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
