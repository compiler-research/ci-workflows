#!/usr/bin/env python3
"""Posts the review review.py recorded, as one pull-request review.

Runs in a workflow_run job, whose token may write even when the run that
produced the artifact came from a fork and could change it at will. What is
enforced here:

- The review goes only to a pull request whose head repository, branch and
  commit are the triggering run's, and only if it was made at that commit.
- The fields used are validated: check names and levels against fixed
  patterns, line numbers as integers, the head as a full SHA, suggestions as
  whole lines free of code fences. A finding whose path, or a note's or
  fix's, is not a plain repository-relative one is left out and counted.
- Suggestions and fixes are shown only without control or format
  characters other than tab and newline; a fix is a diff block every line
  of which starts with @@, - or +, so none closes it.
- Inline comments go only on files the pull request changes.
- Messages and notes are shown as gh_rest.inert() writes them, so they
  cannot mention, link, reference, format or reorder; a source line is
  shown in a code block no backtick run in it can close, without hidden
  characters. A check's documentation link is built from its validated
  name alone, for the modules clang-tidy documents. Artifact text is
  printed under stop-commands. Every body is built to stay under GitHub's
  limit.
- Comments and reviews are deduplicated only against this token's bot's,
  and only the bot's comments are edited, or resolved once the review no
  longer reports them, and then only those no one has replied to.
  github-actions[bot] is every workflow's that posts with github.token,
  so a comment is taken for this action's only by a first line exactly as
  it writes one.

A fork can still put any finding it likes on its own pull request.

With --status, the result also goes into the status comment that
ci-status.yml keeps on the pull request (docs/ci-status.md), if there is
one, when it differs from the last one there.

Usage: post.py --review review.json [--max-comments N] [--status]
Reads GITHUB_TOKEN, GITHUB_REPOSITORY and GITHUB_SERVER_URL, and the
triggering run's RUN_EVENT, RUN_ID, HEAD_SHA, HEAD_REPO and HEAD_BRANCH;
writes the summary to GITHUB_STEP_SUMMARY.
"""

import argparse
import json
import os
import re
import secrets
import sys
import unicodedata
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "github-lib"))
from gh_rest import BOT, GitHub, escape, hidden, inert  # noqa: E402
import status_comment  # noqa: E402

MAX_REVIEW = 16 << 20
# GitHub takes 65536 characters in a body; sizes are counted in UTF-8 bytes,
# never fewer, with room left for a closing line.
MAX_BODY = 65000
RESERVE = 1000
MAX_NOTES = 10
MAX_FIXES = 5         # hunks of a fix shown as a diff
MAX_FIX_LINES = 40    # rows of them; review.py's MAX_ROWS
MAX_LISTED = 20       # summary items per list
MAX_SOURCE = 400      # characters of a source line, as review.py cuts it
MAX_REPEATS = 20      # repeats of a check in a file listed in its comment
MAX_SHORT = 120       # characters of a repeat's message
# What a message quotes: a name, a type, a header. Repeats that differ
# only there are the same finding.
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")

# clang-analyzer-core.NullDereference: analyzer checks have capitals.
CHECK = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.,_-]{0,127}")
LEVELS = {"warning", "error", "note", "remark"}
SHA = re.compile(r"[0-9a-f]{40}")
PATH = re.compile(r"[\w.+-]+(?:/[\w.+-]+)*", re.ASCII)
VERSION = re.compile(r"[\w.+~-]{1,64}", re.ASCII)
DOCS = "https://clang.llvm.org/extra/clang-tidy/checks"
# The modules clang-tidy's documentation has a directory for.
MODULES = {"abseil", "altera", "android", "boost", "bugprone", "cert",
           "concurrency", "cppcoreguidelines", "darwin", "fuchsia", "google",
           "hicpp", "linuxkernel", "llvm", "llvmlibc", "misc", "modernize",
           "mpi", "objc", "openmp", "performance", "portability",
           "readability", "zircon"}
TIDY = re.compile(r"([a-z]+)-([a-z0-9]+(?:-[a-z0-9]+)*)")
# clang-analyzer-core.NullDereference is clang-analyzer/core.NullDereference;
# alpha checkers have no page.
ANALYZER = re.compile(r"clang-analyzer-((?!alpha\.)[a-z]+(?:\.[A-Za-z0-9]+)+)")
# A compiler warning's -W flag; clang-diagnostic-error has none.
WARNING = re.compile(r"clang-diagnostic-((?!error$)[a-z0-9]+(?:-[a-z0-9]+)*)")


def size(text: str) -> int:
    return len(text.encode())


def source(text: str) -> bool:
    """Source text to put in a code block: nothing hidden in it. A tab
    hides nothing."""
    return not any(hidden(ch) for ch in text.replace("\n", "")
                   .replace("\t", ""))


def diff(fixes: list[dict]) -> str:
    """The hunks of a fix no suggestion holds, as a diff to read.

    Every line starts with - or +, so none closes the block.
    """
    rows = []
    for h in fixes:
        rows.append(f"@@ {h['path']}:{h['line']} @@")
        rows += [f"-{r}" for r in h["old"].splitlines()]
        rows += [f"+{r}" for r in h["new"].splitlines()]
    if not rows or len(rows) > MAX_FIX_LINES or not source("\n".join(rows)):
        return ""
    return "\n\nThe fix, which no suggestion here can hold:\n```diff\n" + \
        "\n".join(rows) + "\n```"


def check(name: str) -> str:
    """A validated check name, linked to its documentation if it has any."""
    if m := ANALYZER.fullmatch(name):
        url = f"{DOCS}/clang-analyzer/{m[1]}.html"
    elif m := WARNING.fullmatch(name):
        url = ("https://clang.llvm.org/docs/DiagnosticsReference.html"
               f"#w{m[1]}")
    elif (m := TIDY.fullmatch(name)) and m[1] in MODULES:
        url = f"{DOCS}/{m[1]}/{m[2]}.html"
    else:
        return f"[{inert(name)}]"
    return f"[[{name}]({url})]"


def heading(f: dict) -> str:
    """A finding's first line, as ZedThree/clang-tidy-review wrote it."""
    return f"{f['level']}: {inert(f['message'])} {check(f['check'])}"


def pad(c: str) -> str:
    """What goes under c to keep a caret below it aligned."""
    if c == "\t":
        return c
    if hidden(c) or unicodedata.combining(c):
        return ""
    return "  " if unicodedata.east_asian_width(c) in "WF" else " "


def excerpt(line: str, column: int) -> str:
    """A source line as a block, with a caret under the byte column."""
    line = line[:MAX_SOURCE]
    before = line.encode()[:max(column - 1, 0)].decode(errors="ignore")
    keep = [c for c in line if not hidden(c) or c == "\t"]
    if not "".join(keep).strip():
        return ""
    caret = "".join(pad(c) for c in before) + "^"
    if column < 1 or len(line.encode()) < column - 1:
        caret = ""  # past the line, as review.py cut it
    fence = "`" * max([3, *(len(r) + 1 for r in re.findall("`+", line))])
    rows = [fence + "cpp", "".join(keep), *[caret] * bool(caret), fence]
    return "\n" + "\n".join(rows)


def notes(f: dict, room: int) -> str:
    """f's notes, folded, each as ZedThree/clang-tidy-review showed it, in
    at most room bytes."""
    if not f["notes"]:
        return ""
    n = len(f["notes"])
    text = f"\n\n<details>\n<summary>{n} note{'s' * (n != 1)}</summary>\n"
    end = "\n</details>"
    for i, note in enumerate(f["notes"]):
        where = (f"**{inert(note['path'])}:{note['line']}:** "
                 if note["path"] else "")
        item = f"\n{where}{inert(note['message'])}" + excerpt(
            note.get("source", ""), note.get("column", 0))
        if i == MAX_NOTES or size(text + item + end) > room - RESERVE:
            text += "\n… truncated"
            break
        text += item + "\n"
    return text + end


def at(lines: list[int]) -> str:
    """"lines 5, 9 and 12", the first MAX_REPEATS of them."""
    shown = [str(n) for n in lines[:MAX_REPEATS]]
    more = len(lines) - len(shown)
    last = f" and {more} more" if more else " and " + shown.pop() \
        if len(shown) > 1 else ""
    return f"line{'s' * (len(lines) > 1)} {', '.join(shown)}{last}"


def repeated(f: dict, repeats: list[dict]) -> str:
    """Where else in its file f's check fires: the lines, or with what each
    says and whether it has a fix, when that differs from f."""
    if not repeats:
        return ""
    head = f"\n\n×{len(repeats) + 1} in this file"
    shape = QUOTED.sub("", f["message"])
    if all(QUOTED.sub("", r["message"]) == shape and not r["suggestion"]
           and not r.get("fixes") for r in repeats):
        return f"{head}, also at {at([r['line'] for r in repeats])}."
    items = []
    for r in repeats[:MAX_REPEATS]:
        item = f"- line {r['line']}"
        if QUOTED.sub("", r["message"]) != shape:
            cut = "…" * (len(r["message"]) > MAX_SHORT)
            item += f": {inert(r['message'][:MAX_SHORT])}{cut}"
        if r["suggestion"] or r.get("fixes"):
            item += ", with a fix"
        items.append(item)
    if len(repeats) > MAX_REPEATS:
        items.append(f"- … and {len(repeats) - MAX_REPEATS} more")
    return f"{head}:\n" + "\n".join(items)


def comment(f: dict, repeats=()) -> dict:
    """The inline comment for a finding: its line with a caret or the fix,
    then its notes, as they fit, and where else its check fires in its
    file."""
    body = heading(f)
    tail = repeated(f, list(repeats))
    s = f["suggestion"]
    fixes = "" if s else diff(f.get("fixes") or [])
    if not s and not fixes:
        body += excerpt(f.get("source", ""), f["column"])
    body += notes(f, MAX_BODY - size(body + tail))
    c = {"path": f["path"], "side": "RIGHT", "line": f["line"]}
    # text is whole lines, each ending in a newline; empty deletes them. One
    # that does not fit, or would hide characters, is left out.
    if s and source(s["text"]):
        item = f"\n\n```suggestion\n{s['text']}```"
        if size(body + item) <= MAX_BODY:
            body += item
            c["line"] = s["line"]
            if s["start_line"] != s["line"]:
                c["start_line"], c["start_side"] = s["start_line"], "RIGHT"
    elif fixes and size(body + fixes) <= MAX_BODY:
        body += fixes
    c["body"] = body + tail if size(body + tail) <= MAX_BODY else body
    return c


def first_line(c: dict) -> str:
    return (c.get("body") or "").split("\n", 1)[0]


def names(line: str, name: str) -> bool:
    """Whether a comment's first line is of check \\p name, in this form or
    the one post.py wrote before it ("**clang-tidy** warning `[check]`:
    ...", where only what follows the level is post.py's own)."""
    return bool(line.endswith(" " + check(name)) or re.match(
        r"\*\*clang-tidy\*\* [a-z]+ `\[" + re.escape(name) + r"\]`: ", line))


def placed(old: dict, c: dict, head: str) -> bool:
    """Whether the bot's comment old is c's, to edit: in this form, with
    c's first line, on c's lines, as a suggestion is placed by them."""
    return (first_line(old) == head and type(old.get("id")) is int
            and old.get("line") == c["line"]
            and old.get("start_line") == c.get("start_line"))


def plan(review: dict, files: set, existing: list[dict], max_comments: int):
    """The comments to post, the findings left for the summary, and counts.

    The findings of a check in a file are one comment, on the first, which
    says where the others are: a check that fires forty times in a file is
    one thing to fix. A finding the bot already commented on is not posted
    again: a re-run after a push that did not touch it would otherwise
    repeat it. A comment is known by its path and its check, as its first
    line names it, in this form or the one post.py wrote before it
    ("**clang-tidy** warning `[check]`: ...", where only what follows the
    level is post.py's own), while it is still on a line
    of the diff: findings of the check can come and go, the first among
    them too, without a new comment. One in this form on a line of its
    check's findings is edited in place when what it says changed, headed
    by the finding on that line; counts["edits"] lists (id, new body).
    """
    mine = [c for c in existing if c.get("line") is not None
            and (c.get("user") or {}).get("login") == BOT]
    outside, groups, new, edits, folded = [], {}, [], [], []
    for f in review["findings"]:
        if f["in_diff"] and f["path"] in files:
            groups.setdefault((f["path"], f["check"]), []).append(f)
        else:
            outside.append(f)
    for f, *repeats in groups.values():
        c = comment(f, repeats)
        posted = [m for m in mine if m.get("path") == c["path"]
                  and names(first_line(m), f["check"])]
        if not posted:
            new.append(c)
            continue
        # The comment stays on its line: the finding there heads it. Found
        # by line, the oldest comment first, and only it rendered: a group
        # can be thousands.
        members = [f, *repeats]
        at = {}
        for g in members:
            for n in {g["line"], (g["suggestion"] or {}).get("line")}:
                at.setdefault(n, []).append(g)
        found = None
        for m in sorted(posted, key=lambda m: m["id"]
                        if type(m.get("id")) is int else float("inf")):
            for g in at.get(m.get("line"), []):
                cg = comment(g, [r for r in members if r is not g])
                if placed(m, cg, heading(g)):
                    found = m, cg
                    break
            if found:
                break
        if found and found[0].get("body") != found[1]["body"]:
            edits.append((found[0]["id"], found[1]["body"]))
        if repeats and not found:
            folded.append((f["path"], f["check"],
                           [g["line"] for g in members]))
    return new[:max_comments], outside, {
        "total": sum(map(len, groups.values())), "comments": len(groups),
        "duplicate": len(groups) - len(new), "folded": folded, "edits": edits,
        "dropped": max(len(new) - max_comments, 0)}


# A first line as this action writes one, in either form.
OURS = re.compile(r"(?:warning|error|note|remark): .* \[.*\]"
                  r"|\*\*clang-tidy\*\* [a-z]+ `\[[^`]*\]`: .*")


def stale(review: dict, existing: list[dict]) -> list[dict]:
    """The bot's own comments that \\p review no longer reports: no
    finding on its path, in the diff or not, has its check. Only one in
    this action's form, and none anyone has replied to: a reply is a
    conversation for people to close. None on a file the review checked
    nothing in: its checks were turned off there, not its findings
    fixed."""
    checks = {}
    for f in review["findings"]:
        checks.setdefault(f["path"], set()).add(f["check"])
    replied = {c.get("in_reply_to_id") for c in existing}
    unchecked = set(review["unchecked"])
    return [c for c in existing
            if (c.get("user") or {}).get("login") == BOT
            and type(c.get("id")) is int and c["id"] not in replied
            and c.get("path") not in unchecked
            and OURS.fullmatch(first_line(c))
            and not any(names(first_line(c), n)
                        for n in checks.get(c.get("path"), ()))]


THREADS = """query($owner: String!, $name: String!, $pr: Int!,
                   $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $pr) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved comments(first: 1) { nodes { databaseId } } }
      }
    }
  }
}"""
RESOLVE = """mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id } }
}"""


def graphql(gh, query: str, **variables) -> dict:
    """GitHub's answer to \\p query, or ValueError with its errors."""
    got = gh.call("POST", "/graphql",
                  {"query": query, "variables": variables}, safe=True)
    if not isinstance(got, dict) or got.get("errors") or \
            not isinstance(got.get("data"), dict):
        raise ValueError(f"GraphQL answered {str(got)[:500]}")
    return got["data"]


def retire(gh, pr: int, gone: list[dict], sha: str, most: int) -> int:
    """Resolves the threads of at most \\p most of the bot's comments
    \\p gone not yet resolved, and strikes out each one's first line,
    saying since which commit: a finding that comes back then gets a
    comment of its own, as the first line no longer names its check. How
    many it resolved."""
    owner, name = gh.repo.split("/", 1)
    threads, after = {}, None
    while True:
        page = graphql(gh, THREADS, owner=owner, name=name, pr=pr,
                       after=after)["repository"]["pullRequest"][
                           "reviewThreads"]
        for t in page["nodes"]:
            for c in t["comments"]["nodes"][:1]:
                threads[c["databaseId"]] = t
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    done = 0
    for c in gone:
        t = threads.get(c["id"])
        if not t or t["isResolved"]:
            continue
        if done == most:
            break
        graphql(gh, RESOLVE, id=t["id"])
        done += 1
        head, nl, rest = c["body"].partition("\n")
        body = f"~~{head}~~ (not reported at `{sha[:7]}`){nl}{rest}"
        try:
            gh.call("PATCH", f"pulls/comments/{c['id']}", {"body": body})
        except OSError as e:  # resolved all the same
            why = getattr(e, "code", type(e).__name__)
            print("::warning title=clang-tidy-review::could not update "
                  f"comment {c['id']} ({why})")
    return done


def listed(text: str, items: list[str]) -> str:
    """text with the items that fit appended as a list."""
    for n, item in enumerate(items):
        line = f"\n- {item}"
        if n == MAX_LISTED or size(text + line) > MAX_BODY - RESERVE:
            return text + f"\n- … truncated, {len(items) - n} more"
        text += line
    return text


RUN_ID = re.compile(r"[0-9]{1,20}")
REPO = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
SERVER = re.compile(r"https://[\w.-]+(?::[0-9]+)?", re.ASCII)
RUN = re.compile(r"\]\(https://[^)\s]*/actions/runs/[0-9]+\)")


def run_link(env) -> str:
    """The review run's page, whose summary lists every finding: built from
    what the runner says, the repository and the triggering run's id."""
    url = (env.get("GITHUB_SERVER_URL") or "https://github.com",
           env.get("GITHUB_REPOSITORY", ""), env.get("RUN_ID", ""))
    if not (SERVER.fullmatch(url[0]) and REPO.fullmatch(url[1])
            and RUN_ID.fullmatch(url[2])):
        return ""
    return f"{url[0]}/{url[1]}/actions/runs/{url[2]}"


def unlinked(text: str) -> str:
    """A summary without its run's link, which every run has its own of: a
    summary otherwise the same as the last says nothing new."""
    return RUN.sub("]()", text)


def summary(review: dict, outside: list, counts: dict, posted: int,
            skipped: int = 0, link: str = "") -> str:
    total = counts["total"]
    head = (f"clang-tidy {review['clang_tidy']} on {review['files']} "
            "changed files")
    if total == 0:
        text = f"{head}: no findings on the lines this pull request changes."
    else:
        shown = counts.get("comments", total)
        text = (f"{head}: {total} finding{'s' * (total != 1)} on the lines "
                "this pull request changes")
        if shown != total:
            text += (f", in {shown} comment{'s' * (shown != 1)}, one per "
                     "check and file")
        text += f"; {posted} posted here"
        if counts["duplicate"]:
            text += f", {counts['duplicate']} already posted"
        if counts["dropped"]:
            text += f", {counts['dropped']} more not posted (max-comments)"
        text += (f"; every finding is in [the review job's summary]({link})."
                 if link else
                 "; the review job's log has every one." if counts["dropped"]
                 else ".")
    if outside:
        text += (f"\n\n{len(outside)} more outside the changed lines, "
                 "reported by the files this change touches:\n")
        text = listed(text, [f"`{f['path']}:{f['line']}` {heading(f)}"
                             for f in outside])
    if counts.get("folded"):
        text += ("\n\nFolded into a comment posted before, which may not "
                 "name them:")
        text = listed(text, [f"`{path}` {check(name)} at {at(lines)}"
                             for path, name, lines in counts["folded"]])
    if review["unchecked"]:
        text += ("\n\nNot analysed, as the .clang-tidy that applies enables "
                 "no checks:\n")
        text = listed(text, [f"`{p}`" for p in review["unchecked"]])
    if skipped:
        text += (f"\n\n{skipped} more not shown: a path in each is not a "
                 "plain repository path; the post job's log names them.")
    return text


def status_text(changed: int, outside: int, unchecked: int) -> str:
    """The counts as the status comment shows them: zeros left out."""
    def n(k, what):
        return f"{k} {what}{'s' * (k != 1)}"
    text = (f"⚠️ {n(changed, 'finding')}" if changed
            else "✅ no findings") + \
        " on changed lines"
    more = [f"{outside} elsewhere"] * bool(outside) + \
        [f"{n(unchecked, 'file')} not analysed"] * bool(unchecked)
    return text + (f" ({', '.join(more)})" if more else "")


def plain(p: str) -> bool:
    """A repository-relative path that needs no quoting anywhere."""
    return bool(len(p) <= 1024 and PATH.fullmatch(p)
                and not {".", ".."} & set(p.split("/")))


def validate(review: dict) -> tuple[dict, list[str]]:
    """The fields post.py reads, as review.py writes them, or SystemExit.

    A finding or unchecked file with a path that is not plain() is dropped
    instead; the second value lists, per item dropped, the path to blame.
    """
    def text(s):
        return isinstance(s, str)

    def num(n):
        return type(n) is int and n >= 0

    try:
        checks = [
            review["version"] == 1, num(review["pr"]) and review["pr"] > 0,
            text(review["head_sha"]) and SHA.fullmatch(review["head_sha"]),
            text(review["clang_tidy"])
            and VERSION.fullmatch(review["clang_tidy"]),
            num(review["files"]),
            all(text(p) for p in review["unchecked"]),
        ]
        for f in review["findings"]:
            s = f["suggestion"]
            # Optional: a review.py from before it, at another pin, wrote
            # none.
            fixes = f.get("fixes", [])
            checks += [
                text(f["path"]), num(f["line"]), type(f["in_diff"]) is bool,
                not f["in_diff"] or f["line"] > 0,
                text(f["check"]) and CHECK.fullmatch(f["check"]),
                f["level"] in LEVELS, text(f["message"]),
                all(text(n["path"]) and num(n["line"]) and text(n["message"])
                    and text(n.get("source", "")) and num(n.get("column", 0))
                    for n in f["notes"]),
                # Optional: a review.py from before it wrote none.
                text(f.get("source", "")), num(f["column"]),
                # GitHub replaces the lines with what is between the fences,
                # so it is whole lines, or nothing to delete them.
                s is None or (text(s["text"]) and "```" not in s["text"]
                              and (s["text"] == ""
                                   or s["text"].endswith("\n"))
                              and num(s["start_line"]) and num(s["line"])
                              and 0 < s["start_line"] <= s["line"]),
                type(fixes) is list and len(fixes) <= MAX_FIXES,
                all(text(h["path"]) and num(h["line"]) and h["line"] > 0
                    and text(h["old"]) and text(h["new"]) for h in fixes),
            ]
    except (KeyError, TypeError) as e:
        raise SystemExit(f"error: review.json is malformed ({e!r})")
    if not all(checks):
        raise SystemExit("error: review.json is malformed or not review.py's")

    skipped = []

    def keep(paths) -> bool:
        bad = [p for p in paths if not plain(p)]
        skipped.extend(bad[:1])
        return not bad

    review["findings"] = [
        f for f in review["findings"]
        if keep([f["path"], *(n["path"] for n in f["notes"] if n["path"]),
                 *(h["path"] for h in f.get("fixes", []))])]
    review["unchecked"] = [p for p in review["unchecked"] if keep([p])]
    return review, skipped


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--review", required=True)
    ap.add_argument("--max-comments", type=int, default=25)
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    env = os.environ
    if env.get("RUN_EVENT") != "pull_request":
        print("::notice title=clang-tidy-review::not posting: the triggering "
              "run is not a pull request's")
        return 0
    run = (env["HEAD_REPO"], env["HEAD_BRANCH"], env["HEAD_SHA"])

    # Not through a link a fork's artifact could carry.
    try:
        # Windows has no O_NOFOLLOW; the action runs on Linux and macOS.
        fd = os.open(a.review, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        raise SystemExit(f"error: cannot open {a.review}: {e.strerror}")
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_REVIEW + 1)
    if len(data) > MAX_REVIEW:
        raise SystemExit(f"error: review.json is over {MAX_REVIEW} bytes")
    review, skipped = validate(json.loads(data))
    for p in skipped:
        print("::warning title=clang-tidy-review::not showing what the "
              f"review reports on {escape(ascii(p)[:200])}: not a plain "
              "repository path")
    gh = GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"])
    pr = review["pr"]
    head = gh.call("GET", f"pulls/{pr}")["head"]
    # The artifact names its pull request; a fork could name any. It has to
    # be the one the triggering run built, from the same repository and
    # branch, and the review has to be of the commit the run built.
    if ((head["repo"] or {}).get("full_name"), head["ref"]) != run[:2]:
        print(f"::error title=clang-tidy-review::not posting: pull request "
              f"#{pr} is not from the branch the triggering run built")
        return 1
    if head["sha"] != run[2] or review["head_sha"] != run[2]:
        # A push since the run: the run for the new head will post.
        print(f"::warning title=clang-tidy-review::not posting: pull request "
              f"#{pr} has moved on from the commit the run built")
        return 0

    files = {f["filename"] for f in gh.all(f"pulls/{pr}/files")}
    existing = gh.all(f"pulls/{pr}/comments")
    comments, outside, counts = plan(review, files, existing, a.max_comments)
    link = run_link(env)
    text = summary(review, outside, counts, len(comments), len(skipped),
                   link)
    # Without new comments the summary alone is worth a review when it
    # says something the bot's last one did not.
    post = bool(comments)
    if not comments and (outside or review["unchecked"] or skipped
                         or counts["folded"]):
        post = not any((r.get("user") or {}).get("login") == BOT
                       and unlinked(r.get("body") or "") == unlinked(text)
                       for r in gh.all(f"pulls/{pr}/reviews"))
    if post:
        body = {"commit_id": run[2], "event": "COMMENT", "body": text,
                "comments": comments}
        try:
            gh.call("POST", f"pulls/{pr}/reviews", body)
        except urllib.error.HTTPError as e:
            if e.code != 422:
                raise
            why = e.read().decode(errors="replace")[:2000]
            print("::warning title=clang-tidy-review::GitHub refused the "
                  f"review: {escape(why)}")
            if not comments:
                raise
            # One comment GitHub cannot place fails the whole review.
            text = summary(review, outside, counts, 0, len(skipped),
                           link) + (
                "\n\nGitHub refused the inline comments; the review job's "
                "log has every finding.")
            if not any((r.get("user") or {}).get("login") == BOT
                       and unlinked(r.get("body") or "") == unlinked(text)
                       for r in gh.all(f"pulls/{pr}/reviews")):
                try:
                    gh.call("POST", f"pulls/{pr}/reviews",
                            dict(body, body=text, comments=[]))
                except urllib.error.HTTPError as e2:
                    # Refused again: the commit left the pull request.
                    if e2.code != 422:
                        raise
                    print("::warning title=clang-tidy-review::not posting: "
                          "GitHub refused the summary too")
    # Edits are writes too, under the same secondary rate limit.
    for cid, new in counts["edits"][:a.max_comments]:
        try:
            gh.call("PATCH", f"pulls/comments/{cid}", {"body": new})
        except OSError as e:  # HTTPError, URLError, a timeout
            # Deleted or outdated since it was read: the next run posts;
            # the status note is still worth making.
            print("::warning title=clang-tidy-review::could not update "
                  f"comment {cid} ({getattr(e, 'code', type(e).__name__)})")
    # The bot's comments the review no longer reports would otherwise look
    # current, GitHub moving them onto lines that are still there. Not when
    # validate() dropped a finding: its comment would look no longer
    # reported.
    if skipped:
        print("::notice title=clang-tidy-review::not resolving the bot's "
              "comments: the review reports on paths not shown here")
    elif gone := stale(review, existing):
        try:
            # Writes, under the same secondary rate limit as the review's.
            n = retire(gh, pr, gone, run[2], a.max_comments)
            print(f"::notice title=clang-tidy-review::resolved {n} of the "
                  "bot's comments this review no longer reports")
        except (OSError, ValueError, KeyError, TypeError) as e:
            print("::warning title=clang-tidy-review::could not resolve the "
                  f"bot's comments this review no longer reports "
                  f"({escape(str(e))[:500]})")
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}\n{text}\n::{token}::")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text + "\n")
    if a.status:
        note = (counts["total"], len(outside), len(review["unchecked"]))
        try:
            status_comment.update(gh, pr, lambda data: status_comment.record(
                data, run[2], notes={"clang-tidy": ("%d/%d/%d" % note,
                                                    status_text(*note))}))
        except Exception as e:  # noqa: BLE001 -- the review is posted.
            print("::warning title=clang-tidy-review::no status note "
                  f"({type(e).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
