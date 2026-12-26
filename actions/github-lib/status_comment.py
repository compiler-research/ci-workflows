"""The one comment a pull request gets about how its CI ran.

Each push is a build. On top, the comment names the latest build, what it
changed and the latest note of each kind, in ORDER; a note from an older
build says since when. Below, in <details>, every build, newest first. A
note is recorded only when it differs from the last one of its kind. Under
the notes and outside the history, the lines about now, of NOW, which
their writers replace. See docs/ci-status.md.

The comment carries its own history in a hidden block at its end. Only the
bot and the repository's maintainers can edit it, but what is read back is
checked, and no text in it keeps an angle bracket, so neither the block nor
HTML can be forged from it. A note is never cut: one too long is replaced,
so a code span in it always closes.
"""

import base64
import binascii
import json
import os
import re
import time
from datetime import datetime, timezone

from gh_rest import BOT

MARKER = "<!-- ci-status -->"
# At the end, whatever line endings or trailing space an edit left.
DATA = re.compile(r"\r?\n<!-- ci-status-data:([A-Za-z0-9+/=]*) -->\s*\Z")
VERSION = 1
# A note's kind is what the comment calls it. The known kinds come first,
# in this order; any other after them.
KIND = re.compile(r"[\w -]{1,30}", re.ASCII)
ORDER = ("Coverage", "clang-tidy", "Built with", "macOS")
# What things looked like when last seen, not what a build brought: the
# block's optional "now", of kind to text, added within VERSION 1.
NOW = ("Waiting", "Infra")
HISTORY = ("details", "none")
# A code span of gh_rest.code() is at most about 1000 characters, 4000 once
# its angle brackets are escaped.
MAX_NOTE = 5000
TOO_LONG = "(note too long)"
MAX_BODY = 60000      # GitHub takes 65536 characters
SHA = re.compile(r"[0-9a-f]{40}")
WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ")
ATTEMPTS = 3
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def empty() -> dict:
    return {"version": VERSION, "history": "details", "builds": []}


def clean(text: str) -> str:
    """One line with no angle brackets, whole or replaced: it cannot open a
    comment, close the hidden block, be HTML or leave a code span open."""
    text = " ".join(text.replace("<", "&lt;").replace(">", "&gt;").split())
    return text if len(text) <= MAX_NOTE else TOO_LONG


def checked(data) -> bool:
    def text(s):
        return isinstance(s, str)

    if not (isinstance(data, dict) and data.get("history") in HISTORY
            and isinstance(data.get("builds"), list)):
        return False
    for b in data["builds"]:
        if not (isinstance(b, dict) and text(b.get("sha"))
                and SHA.fullmatch(b["sha"]) and text(b.get("at"))
                and WHEN.fullmatch(b["at"]) and text(b.get("changes"))
                and isinstance(b.get("notes"), dict)):
            return False
        for k, n in b["notes"].items():
            if not (KIND.fullmatch(k) and isinstance(n, dict)
                    and text(n.get("key"))
                    and text(n.get("text")) and text(n.get("at"))
                    and WHEN.fullmatch(n["at"])):
                return False
    now = data.get("now", {})
    return isinstance(now, dict) and all(
        k in NOW and text(t) for k, t in now.items())


def load(body: str):
    """The history at the end of the status comment's body. None, with a
    warning, if the comment is to be left alone: its block is gone, or of a
    version this code does not know. Empty, with a warning, if the block
    does not check out."""
    m = DATA.search(body)
    if not m:
        print("::warning title=ci-status::the status comment has lost its "
              "history; leaving it alone")
        return None
    try:
        data = json.loads(base64.b64decode(m.group(1), validate=True))
    except (ValueError, binascii.Error):
        data = None
    version = data.get("version") if isinstance(data, dict) else None
    if type(version) is int and version != VERSION:
        print("::warning title=ci-status::the status comment's history is "
              f"of version {version}, which this code does not know; "
              "leaving it alone")
        return None
    if not (type(version) is int and checked(data)):
        print("::warning title=ci-status::the status comment's history does "
              "not check out; starting it again")
        return empty()
    for b in data["builds"]:
        b["changes"] = clean(b["changes"])
        for n in b["notes"].values():
            n["text"] = clean(n["text"])
    if "now" in data:
        data["now"] = {k: clean(t) for k, t in data["now"].items()}
    return data


def last(data: dict, kind: str):
    """The newest build with a note of \\p kind, and the note."""
    for b in data["builds"]:
        if kind in b["notes"]:
            return b, b["notes"][kind]
    return None, None


def record(data: dict, sha: str, changes: str = "", notes=None,
           default=None, push: bool = False) -> bool:
    """Adds to data what build \\p sha brings; whether anything is new.

    \\p notes maps a kind to (key, text). A note whose key is the last one of
    its kind is dropped, and so is one whose key is \\p default's for its
    kind when the kind has no note yet: the defaults are not news. With
    \\p push, the build is added even with nothing new: it is a push, and
    pushes are listed in the order they come.
    """
    notes, default = notes or {}, default or {}
    # A build that is new here goes on top: the push records each first,
    # and the other writers note only the pull request's head.
    build = next((b for b in data["builds"] if b["sha"] == sha), None)
    fresh = build is None
    if fresh:
        build = {"sha": sha, "at": now(), "changes": "", "notes": {}}
    new = fresh and push
    if changes and not build["changes"]:
        build["changes"], new = clean(changes), True
    for kind, (key, text) in notes.items():
        _, prev = last(data, kind)
        if (prev["key"] if prev else default.get(kind)) == key:
            continue
        build["notes"][kind] = {"key": key, "text": clean(text), "at": now()}
        new = True
    if fresh and new:
        data["builds"].insert(0, build)
    return new


def present(data: dict, sha: str, lines: dict) -> bool:
    """Sets the lines about now, of kind to text, if build \\p sha is the
    newest; a None text removes one. Whether any changed."""
    if not data["builds"] or data["builds"][0]["sha"] != sha:
        return False
    old = data.get("now", {})
    new = {k: clean(t) for k, t in {**old, **lines}.items() if t is not None}
    data.pop("now", None)
    if new:
        data["now"] = new
    return new != old


def short(sha: str) -> str:
    return sha[:7]


def stamp(at: str) -> str:
    """2026-12-23T08:15Z as 12-23 08:15."""
    return at[5:].replace("T", " ").rstrip("Z")


def rank(kind: str):
    return (ORDER.index(kind), "") if kind in ORDER else (len(ORDER), kind)


def render(data: dict, checks: str = "", dropped: bool = False) -> str:
    """The comment for data; \\p checks links the pull request's checks,
    and \\p dropped says older builds did not fit."""
    builds = data["builds"]
    head = builds[0]["sha"] if builds else ""

    def since(b):
        return "" if b["sha"] == head else f" · _since {short(b['sha'])}_"
    top = []
    b = next((b for b in builds if b["changes"]), None)
    if b:
        top.append(f"- **Changes:** {b['changes']}{since(b)}")
    kinds = sorted({k for b in builds for k in b["notes"]}, key=rank)
    for kind in kinds:
        b, n = last(data, kind)
        top.append(f"- **{kind}:** {n['text']}{since(b)}")
    now_ = data.get("now", {})
    top += [f"- **{k}:** {now_[k]}" for k in NOW if k in now_]
    updated = max([b["at"] for b in builds]
                  + [n["at"] for b in builds for n in b["notes"].values()],
                  default="")
    # The lines about now carry their time, from T; "Updated" is of the
    # builds and notes only. A block edited by hand can keep lines about
    # now with no build.
    links = [f"T = {stamp(builds[0]['at'])} UTC, when this push was "
             "noted"] if now_ and builds else []
    if updated:
        links.append(f"Updated {updated[:10]} {updated[11:16]} UTC")
    if checks:
        links.append(f"[all checks]({checks})")
    links.append("edited in place as results come in")
    lines = [MARKER,
             f"### CI for {short(head)}" if head else "### CI",
             f"<sub>{' · '.join(links)}</sub>", ""]
    lines += top or ["No notes yet."]
    if data["history"] == "details" and builds:
        n = len(builds)
        summary = f"History ({n} push{'es' * (n != 1)}" + (
            ", older ones dropped)" if dropped else ")")
        lines += ["", f"<details><summary>{summary}</summary>", ""]
        for b in builds:
            lines.append(f"- **{short(b['sha'])}** · {stamp(b['at'])}"
                         + (f" · {b['changes']}" if b["changes"] else ""))
            lines += [f"  - {k}: {n['text']}"
                      for k, n in sorted(b["notes"].items(),
                                         key=lambda kn: rank(kn[0]))]
        lines += ["", "</details>"]
    blob = base64.b64encode(json.dumps(data, separators=(",", ":"))
                            .encode()).decode()
    return "\n".join(lines) + f"\n<!-- ci-status-data:{blob} -->\n"


def fit(data: dict, checks: str = "") -> str:
    """render(), dropping the oldest builds until it fits; a kind whose
    latest note was in one of them leaves the top too."""
    dropped = False
    while True:
        body = render(data, checks, dropped)
        if len(body) <= MAX_BODY or len(data["builds"]) <= 1:
            return body
        data["builds"].pop()
        dropped = True


def find(gh, pr: int):
    """The bot's status comment, the oldest if two writers both made one."""
    for c in gh.all(f"issues/{pr}/comments"):
        if (c.get("user") or {}).get("login") == BOT and \
                (c.get("body") or "").startswith(MARKER):
            return c
    return None


def previous(gh, pr: int, sha: str):
    """The newest build the comment has before \\p sha, or None."""
    c = find(gh, pr)
    data = load(c["body"] or "") if c else None
    return next((b["sha"] for b in (data or {}).get("builds", [])
                 if b["sha"] != sha), None)


def update(gh, pr: int, change, history: str = "",
           create: bool = False) -> None:
    """Applies change(data) -> bool to the comment. Only with \\p create
    is the comment made, news or not: any other writer only adds to it.
    With \\p history, the comment's history is shown that way from now on;
    without, as it was.

    GitHub cannot edit a comment conditionally. As a best effort against a
    writer racing this one, the comment is read back, and change applied
    again, until it has nothing new to add; an edit that lands between the
    read and the write can still be lost. Once found or made, the comment
    is read by its id, as a list of comments can lag behind a write.

    A comment whose body differs from what its block renders is rewritten,
    news or not: a writer from before the lines about now dropped them.
    """
    cid = None
    for attempt in range(ATTEMPTS + 1):
        c = gh.call("GET", f"issues/comments/{cid}") if cid \
            else find(gh, pr)
        data = load(c["body"] or "") if c else empty()
        if data is None:
            return
        news = change(data)
        if history and data["history"] != history:
            data["history"], news = history, True
        body = fit(data, f"{SERVER}/{gh.repo}/pull/{pr}/checks")
        if (not (c or create)) or (c and not news and c["body"] == body):
            return
        if attempt == ATTEMPTS:
            break
        if c:
            cid = c["id"]
            gh.call("PATCH", f"issues/comments/{cid}", {"body": body})
        else:
            cid = gh.call("POST", f"issues/{pr}/comments",
                          {"body": body})["id"]
        time.sleep(2 * (attempt + 1))
    print("::warning title=ci-status::the status comment kept changing "
          "under this edit; it may be missing this build's note")
