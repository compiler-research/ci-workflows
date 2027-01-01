"""The one comment a pull request gets about how its CI ran.

Each push is a build. On top, the comment names the latest build, what it
changed and the latest note of each kind, in ORDER; a note from an older
build says since when. Below, in <details>, every build, newest first. A
note is recorded only when it differs from the last one of its kind. Under
the notes and outside the history, the lines about now, of NOW, which
their writers replace. See docs/ci-status.md.

Above the notes, the pull request's settings (from its labels); in each
build's history, what changed its CI after the push (bot commands, a
setting changed by hand), with times from the push's.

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
ORDER = ("Commands", "Coverage", "clang-tidy", "Built with", "macOS")
# Kinds whose notes the history leaves out: its events say it all.
LIVE = ("Commands",)
# What things looked like when last seen, not what a build brought: the
# block's optional "now", of kind to text, added within VERSION 1.
NOW = ("Waiting", "Infra")
HISTORY = ("details", "none")
# A code span of gh_rest.code() is at most about 1000 characters, 4000 once
# its angle brackets are escaped.
MAX_NOTE = 5000
TOO_LONG = "(note too long)"
# A note's optional "folds", added within VERSION 1: at most MAX_FOLDS
# [summary, lines] folded under it at the top, at most MAX_FOLD_LINES
# lines each (the Perf note's slower rows, and its classes, processes and
# watched functions). The latest note of a kind keeps them; the history
# shows none. Its "more" and "watched" of before become folds of their
# titles.
MAX_FOLDS = 3
MAX_FOLD_LINES = 50
LEGACY = (("more", "Where it moved"), ("watched", "Watched functions"))
MAX_BODY = 60000      # GitHub takes 65536 characters
SHA = re.compile(r"[0-9a-f]{40}")
WHEN = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ")
ATTEMPTS = 3
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
# Linked under the title when the repository takes bot commands: the
# block's optional "commands", added within VERSION 1.
COMMANDS_DOCS = ("https://github.com/compiler-research/ci-workflows/blob/"
                 "main/docs/bot-commands.md")
# The pull request's settings, from its labels: the block's optional
# "settings", of a name to a value, shown on top; none is the default. The
# labels are observes-change's full-label and skip-label; skip wins, as
# it turns the check off.
FULL, SKIP = "full-baseline", "no-baseline-check"
SETTING = re.compile(r"[a-z-]{1,20}")
# What changed a build's CI after its push, in order: a build's optional
# "events", each a time, a key and a text, added within VERSION 1. Writers
# from before keep them, as they write back the whole block.
MAX_EVENTS = 30
# The benchmarks' state: the block's optional "perf", added within
# VERSION 1. "sha" and "red": the red rows of the latest Perf note,
# ci-status's, and the rows unaccepted since, the bot's; "accepted": the
# rows the CI users accepted with /ci perf, the bot's, which
# benchmark-compare reads. A row is [name, metric, how far it rose]
# (bench_report.amount()), its name as the report has it
# (bench_record.NAME); the block is base64, never rendered. An accepted
# row leaves "red", so that a row is in one list only, unless it rose
# past its acceptance. The two lists take at most MAX_PERF_CHARS of JSON
# together, and a writer writes only rows that checked() takes: no report
# and no acceptance can lose the block.
PERF_KEYS = {"sha", "red", "accepted"}
MAX_PERF_NAMES = 200
MAX_PERF_CHARS = 16000
PERF_NAME = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,199}")
PERF_METRIC = re.compile(r"[a-z_]{1,20}")
# Who accepted a row, in which comment: the block's
# optional "accepted_by", the bot's, added within VERSION 1, each [name,
# metric, login, the comment's id]; ci-status says
# it in the Perf note, never a report. A key of its own, not more fields
# of "accepted", so that a writer from before keeps it and reads the
# rest as before; an accepted row without an entry, or an entry of a row
# not accepted, says nothing. At most MAX_PERF_NAMES entries in
# MAX_BY_CHARS of JSON, the newest kept.
MAX_BY_CHARS = 8000
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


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
                    and WHEN.fullmatch(n["at"])
                    and isinstance(n.get("folds", []), list)
                    and len(n.get("folds", [])) <= MAX_FOLDS
                    and all(isinstance(f, list) and len(f) == 2
                            and text(f[0]) and isinstance(f[1], list)
                            and len(f[1]) <= MAX_FOLD_LINES
                            and all(map(text, f[1]))
                            for f in n.get("folds", []))):
                return False
        events = b.get("events", [])
        if not (isinstance(events, list) and all(
                isinstance(e, dict) and text(e.get("at"))
                and WHEN.fullmatch(e["at"]) and text(e.get("key"))
                and text(e.get("text")) for e in events)):
            return False
    if not isinstance(data.get("commands", False), bool):
        return False
    settings = data.get("settings", {})
    if not (isinstance(settings, dict) and all(
            text(v) and SETTING.fullmatch(k) and SETTING.fullmatch(v)
            for k, v in settings.items())):
        return False
    perf = data.get("perf", {})
    if not (isinstance(perf, dict) and set(perf) <= PERF_KEYS
            and SHA.fullmatch(str(perf.get("sha", "0" * 40)))
            and all(isinstance(perf.get(k, []), list)
                    and len(perf.get(k, [])) <= MAX_PERF_NAMES
                    and all(perf_row(r) for r in perf.get(k, []))
                    for k in ("red", "accepted"))
            and perf_chars(perf.get("red", []))
            + perf_chars(perf.get("accepted", [])) <= MAX_PERF_CHARS):
        return False
    by = data.get("accepted_by", [])
    if not (isinstance(by, list) and len(by) <= MAX_PERF_NAMES
            and all(map(by_row, by)) and perf_chars(by) <= MAX_BY_CHARS):
        return False
    now = data.get("now", {})
    return isinstance(now, dict) and all(
        k in NOW and text(t) for k, t in now.items())


def perf_row(r) -> bool:
    """Whether \\p r is a row of the perf state: [name, metric, amount]."""
    return (isinstance(r, list) and len(r) == 3 and isinstance(r[0], str)
            and PERF_NAME.fullmatch(r[0]) and isinstance(r[1], str)
            and PERF_METRIC.fullmatch(r[1])
            and isinstance(r[2], (int, float)) and not isinstance(r[2], bool)
            and -1e12 < r[2] < 1e12)    # neither NaN nor an int too big


def by_row(r) -> bool:
    """Whether \\p r is an entry of "accepted_by": [name, metric, login,
    comment id]."""
    return (isinstance(r, list) and len(r) == 4
            and all(isinstance(x, str) for x in r[:3])
            and PERF_NAME.fullmatch(r[0]) and PERF_METRIC.fullmatch(r[1])
            and LOGIN.fullmatch(r[2])
            and type(r[3]) is int and 0 < r[3] < 2 ** 63)


def perf_chars(rows: list) -> int:
    return len(json.dumps(rows))


def perf_fit(rows: list, room: int) -> list:
    """The first of \\p rows that fit in \\p room characters of JSON, of
    those that checked() takes: a writer writes only what it reads."""
    out = []
    for r in [r for r in rows if perf_row(r)][:MAX_PERF_NAMES]:
        if perf_chars(out + [r]) > room:
            break
        out.append(r)
    return out


def accepted(data) -> list:
    """The rows the CI users accepted, [name, metric, amount] each, from a
    loaded block."""
    return [tuple(r) for r in (data or {}).get("perf", {}).get("accepted",
                                                              [])]


def accepted_by(data, repo: str, pr: int) -> dict:
    """(name, metric) -> (login, the comment's URL) of the
    accepted rows a loaded block of pull request \\p pr of \\p repo says
    who accepted."""
    taken = {tuple(r[:2]) for r in (data or {}).get("perf", {}).get(
        "accepted", [])}
    return {(n, m): (who, f"{SERVER}/{repo}/pull/{pr}#issuecomment-{c}")
            for n, m, who, c in (data or {}).get("accepted_by", [])
            if (n, m) in taken}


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
            old = [[t, n.pop(f)] for f, t in LEGACY if f in n]
            if old and "folds" not in n and all(
                    isinstance(ls, list) and len(ls) <= MAX_FOLD_LINES
                    and all(isinstance(x, str) for x in ls) for _, ls in old):
                n["folds"] = old
            if "folds" in n:
                n["folds"] = [[clean(f), [clean(t) for t in ls]]
                              for f, ls in n["folds"]]
        for e in b.get("events", []):
            e["text"] = clean(e["text"])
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

    \\p notes maps a kind to (key, text), or (key, text, [(summary, lines)]
    to fold under it). A note whose key is the last one of its kind is
    dropped, and so is one whose key is \\p default's for its kind when the
    kind has no note yet: the defaults are not news.
    With \\p push, the build is added even with nothing new: it is a push,
    and pushes are listed in the order they come.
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
    for kind, (key, text, *more) in notes.items():
        _, prev = last(data, kind)
        if (prev["key"] if prev else default.get(kind)) == key:
            continue
        for b in data["builds"]:
            b["notes"].get(kind, {}).pop("folds", None)
        build["notes"][kind] = {"key": key, "text": clean(text), "at": now()}
        folds = [[clean(f), [clean(t) for t in ls[:MAX_FOLD_LINES]]]
                 for f, ls in (more[0] if more else []) if ls][:MAX_FOLDS]
        if folds:
            build["notes"][kind]["folds"] = folds
        new = True
    if fresh and new:
        data["builds"].insert(0, build)
    return new


def settings_of(labels) -> dict:
    """The settings the pull request's \\p labels give."""
    if SKIP in labels:
        return {"baseline": "skip"}
    return {"baseline": "full"} if FULL in labels else {}


def described(settings: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(settings.items())) \
        or "baseline auto"


def event(data: dict, sha: str, key: str, text: str, at: str = "") -> bool:
    """Adds to build \\p sha's history what changed its CI, once per
    \\p key, at \\p at (of WHEN; default now); the build is made if the
    comment does not have it. Whether it is new."""
    build = next((b for b in data["builds"] if b["sha"] == sha), None)
    if build is None:
        build = {"sha": sha, "at": now(), "changes": "", "notes": {}}
        data["builds"].insert(0, build)
    events = build.setdefault("events", [])
    if any(e["key"] == key for e in events):
        return False
    events.append({"at": at if WHEN.fullmatch(at) else now(), "key": key,
                   "text": clean(text)})
    del events[:-MAX_EVENTS]
    return True


def settle(data: dict, sha: str, settings: dict, text, at: str = "") -> bool:
    """Sets the settings; when they change, adds to build \\p sha's history
    \\p text, or what \\p text() gives, at \\p at. Whether anything is
    new."""
    if settings == data.get("settings", {}):
        return False
    data.pop("settings", None)
    if settings:
        data["settings"] = dict(settings)
    if callable(text):
        text, at = text()
    return event(data, sha, f"settings {at or now()} {text}", text, at)


def span(m: int) -> str:
    """\\p m minutes, as 16m or 1h05m."""
    return f"{m // 60}h{m % 60:02}m" if m >= 60 else f"{m}m"


def rel(t0: str, at: str) -> str:
    """\\p at as an offset from \\p t0, both of WHEN: T+16m, T-1h05m."""
    def minute(w):
        return datetime.strptime(w, "%Y-%m-%dT%H:%MZ")
    m = int((minute(at) - minute(t0)).total_seconds()) // 60
    return f"T{'-+'[m >= 0]}{span(abs(m))}"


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
    if data.get("settings"):
        top.append("- **Settings:** " + ", ".join(
            f"{k}: {v}" for k, v in sorted(data["settings"].items())))
    b = next((b for b in builds if b["changes"]), None)
    if b:
        top.append(f"- **Changes:** {b['changes']}{since(b)}")
    kinds = sorted({k for b in builds for k in b["notes"]}, key=rank)
    for kind in kinds:
        b, n = last(data, kind)
        top.append(f"- **{kind}:** {n['text']}{since(b)}")
        for summary, lines in n.get("folds", []):
            top += [f"  <details><summary>{summary}</summary>", "",
                    *(f"  - {t}" for t in lines), "", "  </details>"]
    now_ = data.get("now", {})
    top += [f"- **{k}:** {now_[k]}" for k in NOW if k in now_]
    updated = max([b["at"] for b in builds]
                  + [n["at"] for b in builds for n in b["notes"].values()]
                  + [e["at"] for b in builds for e in b.get("events", [])],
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
    if data.get("commands"):
        links.append(f"[bot commands]({COMMANDS_DOCS})")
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
                                         key=lambda kn: rank(kn[0]))
                      if k not in LIVE]
            lines += [f"  - {rel(b['at'], e['at'])} · {e['text']}"
                      for e in b.get("events", [])]
        lines += ["", "</details>"]
    blob = base64.b64encode(json.dumps(data, separators=(",", ":"))
                            .encode()).decode()
    return "\n".join(lines) + f"\n<!-- ci-status-data:{blob} -->\n"


def fit(data: dict, checks: str = "") -> str:
    """render(), dropping the oldest builds until it fits, a kind whose
    latest note was in one of them leaving the top too; then the lines
    folded under the notes, which a hostile report can fill: the last fold
    first."""
    dropped = False
    while True:
        body = render(data, checks, dropped)
        if len(body) <= MAX_BODY:
            return body
        notes = [n for b in data["builds"] for n in b["notes"].values()
                 if n.get("folds")]
        if len(data["builds"]) > 1:
            data["builds"].pop()
            dropped = True
        elif notes:
            for n in notes:
                n["folds"].pop()
        else:
            return body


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
           create: bool = False, commands=None) -> bool:
    """Applies change(data) -> bool to the comment; whether the comment
    holds it. Only with \\p create is the comment made, news or not: any
    other writer only adds to it.
    With \\p history, the comment's history is shown that way from now on;
    without, as it was. A bool \\p commands says from now on whether the
    repository takes bot commands, which links their documentation; None
    leaves it as it was.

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
            return False
        news = change(data)
        if history and data["history"] != history:
            data["history"], news = history, True
        if commands is not None and data.get("commands", False) != commands:
            data.pop("commands", None)
            if commands:
                data["commands"] = True
            news = True
        body = fit(data, f"{SERVER}/{gh.repo}/pull/{pr}/checks")
        if (not (c or create)) or (c and not news and c["body"] == body):
            return bool(c)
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
    return False
