#!/usr/bin/env python3
"""Posts the review review.py recorded, as one pull-request review.

Runs in a workflow_run job, whose token may write even when the run that
produced the artifact came from a fork and could change it at will. What is
enforced here:

- The review goes only to a pull request whose head repository, branch and
  commit are the triggering run's, and only if it was made at that commit.
- The fields used are validated: check names and levels against fixed
  patterns, line numbers as integers, the head as a full SHA, suggestions as
  whole lines free of code fences. A finding whose path is not a plain
  repository-relative one is left out and counted.
- Inline comments go only on files the pull request changes.
- Messages and notes are shown in code spans, without control or format
  characters, so they cannot mention, link, reference, format or reorder;
  artifact text is printed under stop-commands. Every body is built to stay
  under GitHub's limit.
- Comments and reviews are deduplicated only against this token's bot's.

A fork can still put any finding it likes on its own pull request.

Usage: post.py --review review.json [--max-comments N]
Reads GITHUB_TOKEN and GITHUB_REPOSITORY, and the triggering run's
RUN_EVENT, HEAD_SHA, HEAD_REPO and HEAD_BRANCH; writes the summary to
GITHUB_STEP_SUMMARY.
"""

import argparse
import json
import os
import re
import secrets
import sys
import unicodedata
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
# Who github.token's comments are by.
BOT = "github-actions[bot]"
MAX_REVIEW = 16 << 20
# GitHub takes 65536 characters in a body; sizes are counted in UTF-8 bytes,
# never fewer, with room left for a closing line.
MAX_BODY = 65000
RESERVE = 1000
MAX_TEXT = 1000       # characters of one message or note
MAX_NOTES = 10
MAX_LISTED = 20       # summary items per list

# clang-analyzer-core.NullDereference: analyzer checks have capitals.
CHECK = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.,_-]{0,127}")
LEVELS = {"warning", "error", "note", "remark"}
SHA = re.compile(r"[0-9a-f]{40}")
PATH = re.compile(r"[\w.+-]+(?:/[\w.+-]+)*", re.ASCII)
VERSION = re.compile(r"[\w.+~-]{1,64}", re.ASCII)


def size(text: str) -> int:
    return len(text.encode())


def hidden(c: str) -> bool:
    """Control and format characters: bidi overrides, zero-width ones."""
    return unicodedata.category(c) in ("Cc", "Cf")


def code(text: str) -> str:
    """text as one inline code span: no mention, link or markup survives."""
    text = " ".join(text.split())  # a blank line would end the span
    text = "".join(c for c in text if not hidden(c))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "…"
    # Longer runs say nothing three backticks do not, and the fence is then
    # at most four.
    text = re.sub("`{4,}", "```", text)
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}"


def comment(f: dict) -> dict:
    """The inline comment for a finding, notes and suggestion as they fit."""
    body = (f"**clang-tidy** {f['level']} `[{f['check']}]`: "
            f"{code(f['message'])}")
    for i, note in enumerate(f["notes"]):
        where = f" (`{note['path']}:{note['line']}`)" if note["path"] else ""
        item = f"\n\nnote: {code(note['message'])}{where}"
        if i == MAX_NOTES or size(body + item) > MAX_BODY - RESERVE:
            body += "\n\n… truncated"
            break
        body += item
    c = {"path": f["path"], "side": "RIGHT", "line": f["line"]}
    s = f["suggestion"]
    # text is whole lines, each ending in a newline; empty deletes them. One
    # that does not fit, or would hide characters, is left out.
    if s and not any(hidden(ch) for ch in s["text"].replace("\n", "")):
        item = f"\n\n```suggestion\n{s['text']}```"
        if size(body + item) <= MAX_BODY:
            body += item
            c["line"] = s["line"]
            if s["start_line"] != s["line"]:
                c["start_line"], c["start_side"] = s["start_line"], "RIGHT"
    c["body"] = body
    return c


def plan(review: dict, files: set, existing: list[dict], max_comments: int):
    """The comments to post, the findings left for the summary, and counts.

    A comment the bot already left at the same line with the same text is
    not posted again: a re-run after a push that did not touch it would
    otherwise repeat it.
    """
    have = {(c.get("path"), c.get("line"), c.get("body")) for c in existing
            if (c.get("user") or {}).get("login") == BOT}
    outside, wanted = [], []
    for f in review["findings"]:
        if f["in_diff"] and f["path"] in files:
            wanted.append(comment(f))
        else:
            outside.append(f)
    new = [c for c in wanted if (c["path"], c["line"], c["body"]) not in have]
    return new[:max_comments], outside, {
        "total": len(wanted), "duplicate": len(wanted) - len(new),
        "dropped": max(len(new) - max_comments, 0)}


def listed(text: str, items: list[str]) -> str:
    """text with the items that fit appended as a list."""
    for n, item in enumerate(items):
        line = f"\n- {item}"
        if n == MAX_LISTED or size(text + line) > MAX_BODY - RESERVE:
            return text + f"\n- … truncated, {len(items) - n} more"
        text += line
    return text


def summary(review: dict, outside: list, counts: dict, posted: int,
            skipped: int = 0) -> str:
    total = counts["total"]
    head = (f"clang-tidy {review['clang_tidy']} on {review['files']} "
            "changed files")
    if total == 0:
        text = f"{head}: no findings on the lines this pull request changes."
    else:
        text = (f"{head}: {total} finding{'s' * (total != 1)} on the lines "
                f"this pull request changes; {posted} posted here")
        if counts["duplicate"]:
            text += f", {counts['duplicate']} already posted"
        if counts["dropped"]:
            text += (f", {counts['dropped']} more not posted (max-comments); "
                     "the review job's log has every one")
        text += "."
    if outside:
        text += (f"\n\n{len(outside)} more outside the changed lines, "
                 "reported by the files this change touches:\n")
        text = listed(text, [f"`{f['path']}:{f['line']}` {f['level']} "
                             f"`[{f['check']}]`: {code(f['message'])}"
                             for f in outside])
    if review["unchecked"]:
        text += ("\n\nNot analysed, as the .clang-tidy that applies enables "
                 "no checks:\n")
        text = listed(text, [f"`{p}`" for p in review["unchecked"]])
    if skipped:
        text += (f"\n\n{skipped} more not shown: a path in each is not a "
                 "plain repository path; the post job's log names them.")
    return text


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
            checks += [
                text(f["path"]), num(f["line"]), type(f["in_diff"]) is bool,
                not f["in_diff"] or f["line"] > 0,
                text(f["check"]) and CHECK.fullmatch(f["check"]),
                f["level"] in LEVELS, text(f["message"]),
                all(text(n["path"]) and num(n["line"]) and text(n["message"])
                    for n in f["notes"]),
                # GitHub replaces the lines with what is between the fences,
                # so it is whole lines, or nothing to delete them.
                s is None or (text(s["text"]) and "```" not in s["text"]
                              and (s["text"] == ""
                                   or s["text"].endswith("\n"))
                              and num(s["start_line"]) and num(s["line"])
                              and 0 < s["start_line"] <= s["line"]),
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
        if keep([f["path"], *(n["path"] for n in f["notes"] if n["path"])])]
    review["unchecked"] = [p for p in review["unchecked"] if keep([p])]
    return review, skipped


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo, self.token = repo, token

    def call(self, method: str, path: str, body=None):
        req = urllib.request.Request(
            f"{API}/repos/{self.repo}/{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"null")

    def all(self, path: str) -> list:
        out, page = [], 1
        while True:
            got = self.call("GET", f"{path}?per_page=100&page={page}")
            out += got
            if len(got) < 100:
                return out
            page += 1


def escape(text: str) -> str:
    """text as a workflow command's message."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--review", required=True)
    ap.add_argument("--max-comments", type=int, default=25)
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
    comments, outside, counts = plan(review, files,
                                     gh.all(f"pulls/{pr}/comments"),
                                     a.max_comments)
    text = summary(review, outside, counts, len(comments), len(skipped))
    # Without new comments the summary alone is worth a review when it
    # says something the bot's last one did not.
    post = bool(comments)
    if not comments and (outside or review["unchecked"] or skipped):
        post = not any((r.get("user") or {}).get("login") == BOT
                       and r.get("body") == text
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
            text = summary(review, outside, counts, 0, len(skipped)) + (
                "\n\nGitHub refused the inline comments; the review job's "
                "log has every finding.")
            if not any((r.get("user") or {}).get("login") == BOT
                       and r.get("body") == text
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
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}\n{text}\n::{token}::")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
