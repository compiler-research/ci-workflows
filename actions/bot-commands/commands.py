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
status comment or a reply, and of a listed user's /ci perf, the row it
names, in a code span. See docs/bot-commands.md.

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
from status_comment import FULL, LOGIN, SKIP  # noqa: E402

PREFIX = "/ci"
FENCE = re.compile(r"\s{0,3}(```|~~~)")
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
    # The rest of the line is a row's name, or all.
    "perf": ({"accept", "unaccept"}, None),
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
    "perf": "`/ci perf accept <row>|all`, `/ci perf unaccept <row>|all`: "
            "accept a red row of the Perf note, as the note names it "
            "(backticks optional), or every red row of the head's note, so "
            "that it no longer counts as new or fails the benchmarks while "
            "it rises no further than it had, plus its threshold; unaccept "
            "takes it back. A setting: it applies from the next benchmark "
            "run.",
}
FIRST = f"CI commands, one per line of a comment, each starting `{PREFIX} `:"
HELP = "\n".join(
    [FIRST, ""] + [f"- {USAGE[v]}"
                   for v in ("rerun", "baseline", "perf", "help")]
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
        elif verb == "perf":
            # The row's name keeps its inner spaces: the rest of the line.
            rest = line.split(None, 3)[3:]
            ok = bool(opts) and opts[0] in VERBS[verb][0] and bool(rest)
            cmd = (verb, f"{opts[0]} {rest[0].strip()}" if ok else "", ok)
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


def row_name(text: str) -> str:
    """A row's name as typed: a code span's content if it is one, and the
    note's escaped angle brackets as brackets, with spaces as code() makes
    them, so that what the note shows is what it matches."""
    m = re.fullmatch(r"(`+)(.+)\1", text)
    if m:
        text = m.group(2)
    return " ".join(text.replace("&lt;", "<").replace("&gt;", ">").split())


def perf(data: dict, sha: str, opt: str, by=()) -> dict:
    """Applies /ci perf \\p opt to the status comment's data: accepts the
    red rows of a name of build \\p sha's Perf note, or of all its names,
    each at how far it rose there, or takes acceptance back. What it did,
    or the error. An accepted row leaves the red ones, and an unaccepted
    one goes back to them, so that it can be accepted again at once. A
    name accepted already is counted apart and changes nothing, so that a
    retry of the edit does nothing more. \\p by, (login, comment id), is
    who accepted the rows, and where, kept apart in "accepted_by"."""
    action, row = opt.split(" ", 1)
    state = data.get("perf", {})
    ours = state.get("sha") == sha
    red = state.get("red", []) if ours else []
    taken = state.get("accepted", [])
    among = list(dict.fromkeys(r[0] for r in (
        red + taken if action == "accept" else taken)))
    if action == "accept" and not (ours and among):
        return {"error": "failed: no Perf note of "
                         f"{status_comment.short(sha)} with a red row"}
    if row == "all":
        names = among
    else:
        names = [n for n in among if row_name(n) == row_name(row)][:1]
        if not names:
            return {"error": "failed: " + (
                f"no red row of that name on {status_comment.short(sha)}"
                if action == "accept" else "not an accepted row")}
    rest = state.get("red", [])
    if action == "accept":
        # A red row accepted again is held to its rise in red: the note's,
        # or, unaccepted since, the one it was accepted at.
        picked = [r for r in red if r[0] in names]
        again = {(r[0], r[1]) for r in picked}
        got = [r for r in taken if (r[0], r[1]) not in again] + picked
        rest = [r for r in red if r[0] not in names]
        done = list(dict.fromkeys(r[0] for r in picked))
    else:
        got = [r for r in taken if r[0] not in names]
        there = {(r[0], r[1]) for r in rest}
        rest = rest + [r for r in taken if r[0] in names
                       and (r[0], r[1]) not in there]
        done = names
    # Beyond the bound, it fails: no row is dropped.
    if max(len(got), len(rest)) > status_comment.MAX_PERF_NAMES or \
            status_comment.perf_chars(got) + status_comment.perf_chars(
                rest) > status_comment.MAX_PERF_CHARS:
        return {"error": "failed: too many rows"}
    data["perf"] = dict(state, accepted=got, red=rest)
    if not got:
        del data["perf"]["accepted"]
    attribute(data, picked if action == "accept" else [], by)
    out = {"rows": len(done)}
    if len(names) > len(done):
        out["already"] = len(names) - len(done)
    return out


def attribute(data: dict, rows: list, by) -> None:
    """Keeps who accepted \\p rows, by = (login, comment id), in the
    status comment's "accepted_by": an entry per accepted row, a
    row accepted again taking its new one; the oldest go first if they do
    not fit. An acceptance is never refused for its attribution."""
    taken = {(r[0], r[1]) for r in data["perf"].get("accepted", [])}
    # A login that fails the rule cannot come from GitHub: none is kept.
    new = [[r[0], r[1], by[0], by[1]] for r in rows] \
        if by and LOGIN.fullmatch(by[0]) else []
    again = {(r[0], r[1]) for r in new}
    kept = [r for r in data.get("accepted_by", [])
            if (r[0], r[1]) in taken and (r[0], r[1]) not in again] + new
    while kept and (len(kept) > status_comment.MAX_PERF_NAMES or
                    status_comment.perf_chars(kept) >
                    status_comment.MAX_BY_CHARS):
        kept.pop(0)
    data.pop("accepted_by", None)
    if kept:
        data["accepted_by"] = kept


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
        if verb == "perf":
            # Done on the status comment's data, in record().
            return True, {}
        return True, baseline(gh, pr["number"], opt)
    except urllib.error.URLError as e:
        return False, {"error": f"failed: {why(e)}"}


def who(login: str) -> str:
    """A login, in a code span; one GitHub gave matches LOGIN."""
    return f"`{login}`" if LOGIN.fullmatch(login) else code(login)


def told(gh, cmd, got: dict, was: dict) -> str:
    """What one command did; \\p was is the settings before."""
    verb, opt, _ = cmd
    # A row's name is the user's text: in a code span of its own.
    say = code(f"/ci {verb} {opt}") if verb == "perf" else \
        f"`/ci {verb} {opt}`"
    if "error" in got:
        return f"{say} {got['error']}"
    if verb == "baseline":
        return f"{say} set (was {was.get('baseline', 'auto')})"
    if verb == "perf":
        n = got.get("rows")
        if n is None:   # Not applied: the status comment was not written.
            return f"{say} not recorded"
        old = got.get("already")
        return f"{say}: {n} row{'s' * (n != 1)}" + (
            f", {old} accepted already" if old else "")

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
    elif any(v == "perf" for v, _, _ in cmds):
        out += f"{SEP}applies from the next benchmark run"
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

        def apply(data):
            # Inside the edit, as it reads the Perf note it changes: again
            # on a retry, and on the read-back, which finds the rows done
            # ("0 rows"); the event keeps the first answer's text.
            for i, (c, _) in enumerate(zip(cmds, results)):
                if c[0] == "perf":
                    got = perf(data, sha, c[1], (login, cid))
                    results[i] = ("error" not in got, got)
            return change(data, sha, cid, entry(
                gh, login, num, cid, cmds, results,
                data.get("settings", {})), settings)
        # Not written (a block gone or of another version): nothing stored.
        return status_comment.update(status_gh, num, apply, create=True,
                                     commands=True)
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
