"""benchmark-compare's report.json, version 1, and the Perf note of it.

benchmark-compare writes the report; ci-status's privileged job reads it
from the artifact of a pull request's run, checks it with check(), and
turns it into one line, and the folds under it, with note(). Nothing in
the report is trusted: the classes are taken as given (the note is
advisory; the gate is the compare job's own conclusion), but every field
is checked and every name goes into the comment as a code span. See
docs/benchmarks.md.
"""

import math
import re
import urllib.parse

from bench_record import (ENV, LOADED, METRICS, NAME, SHA, Invalid, finite,
                          loads)

VERSION = 1
MODES = ("head-to-head",)
# red/green/neutral as classified; nc: not comparable; look (⚠): a time or
# peak RSS row whose mean moved beyond its threshold, the runs apart; info:
# shown, not classified.
CLASSES = ("red", "green", "neutral", "nc", "look", "info")
MAX_ROWS = 5000
# What the note calls a metric, in the order it names them: the record's
# ids stay as the schema has them, the reader sees plain names.
SHOWN = {"ir": "instructions per call", "allocs": "allocations per call",
         "text_size": ".text size"}
MARK = {"red": "🔴", "green": "🟢", "neutral": "⚪"}
MAX_WORST = 3
KEYS = {"version", "head_sha", "mode", "env", "base_sha", "threshold",
        "rows"}
# Why a report has no rows, added within VERSION 1: the report's
# "skipped", one of these, which the note says in their words.
SKIPPED = {"check-mode": "the check mode differs between base and head",
           "no-base": "the base has no benchmarks",
           "base-failed": "the base did not build, or recorded nothing"}
# Added within VERSION 1: the report's "machine", why it has no time or
# RSS rows though a side measured some: a side's machine was "shared", or
# its state was "not recorded" (bench_record.machine()).
MACHINE = {"shared": "the machine was shared",
           "not recorded": "the machine's state was not recorded"}
# Added within VERSION 1: the report's "unmeasured", the metrics the head
# recorded and the base did not (its step failed on the base only): no
# rows of them, and the note says that they were not measured.
NAMED = dict(SHOWN, alloc_bytes="allocated bytes", real_time="time",
             peak_rss="RSS", retained_bytes="retained bytes")
# Added within VERSION 1, with a watch list (bench-watch.json): the
# report's "watched", each watched function's inclusive and self
# instructions per call in a case, [inclusive, self] or null a side (its
# class "info": not in the head's dump; "nc": a side has no dump); the
# threshold's "hot", a hot row's for WATCH metrics; a row's "hot": true.
WATCHED = {"symbol", "case", "base", "head", "class"}
# With categories (bench-watch.json's, e.g. an API class): the report's
# "categories", their names in order, and a row's "category", one of them;
# the threshold's "category", a category's own for WATCH metrics. The note
# shows a category's name in a code span, as every name; it is letters,
# digits and " ._-" all the same.
CATEGORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
MAX_CATEGORIES = 8
MAX_WATCHED = 400
ROW = {"name", "metric", "base", "head", "class"}
# Never red, never failing: shown as mean ± sd, ⚠ beyond their threshold
# (the report's "threshold", in %).
WATCH = LOADED
# A row may also say that the CI users accepted it ("accepted": true,
# /ci perf accept), why it moved ("why": its change in instructions per
# call by origin, from benchmark-measure's kept callgrind dumps, with at
# most MAX_TOP functions that changed most and, added within VERSION 1,
# "calls": each of those functions' calls per call of the row, [base,
# head], or null for the project's own);
# and a WATCH row its runs' spread ("spread": [[mean, sd] of the base, of
# the head]).
OPTIONAL = {"accepted", "why", "spread", "hot", "category", "layouts",
            "sensitive"}
# Added within VERSION 1: an instructions row that was red, measured again
# on other heap layouts (benchmark-measure --layouts), has "layouts", its
# [base, head] per call on each, and the class of compare.py's layout
# rule; "sensitive": true, a row whose change depends on the layout,
# which is neutral (⚪~) and shows its range.
MAX_LAYOUTS = 8
ORIGINS = ("own", "clang/LLVM", "libstdc++", "libc", "other")
ORIGIN = {"own": "the project's code"}
MAX_TOP, MAX_WHY = 2, 8
MAX_RED = 200       # status_comment.MAX_PERF_NAMES
MAX_PROCESSES = 3   # the processes whose RSS and time the note shows
MAX_SHOWN = 40      # watched functions that moved, in the note's fold
TEXT_STEP = 4096    # bytes: a .text size row's red and green rule
DOCS = ("https://github.com/compiler-research/ci-workflows/blob/main/"
        "docs/benchmarks.md")
NOISE = f"[rebuild noise]({DOCS}#rebuild-noise)"
HELP = f"[?]({DOCS}#reading-the-perf-line)"
# The dashboard, which reads the repositories of its app.js's REPO alone:
# the note links it, and its rows, for them.
DASHBOARD = "https://compiler-research.org/ci-workflows/benchmarks/"
BOARD = re.compile(r"compiler-research/[A-Za-z0-9][A-Za-z0-9_.-]*"
                   r"|vgvassilev/clad")


def signed(x) -> bool:
    try:
        return (isinstance(x, (int, float)) and not isinstance(x, bool)
                and math.isfinite(x))
    except OverflowError:   # an int beyond any float
        return False


def checked_why(w) -> bool:
    if not (isinstance(w, dict) and set(w) <= {"by", "top", "calls"}):
        return False
    by, top = w.get("by", {}), w.get("top", [])
    calls = w.get("calls", [None] * len(top))
    return (isinstance(by, dict) and set(by) <= set(ORIGINS)
            and isinstance(calls, list) and len(calls) == len(top)
            and all(c is None or isinstance(c, list) and len(c) == 2
                    and all(map(finite, c)) for c in calls)
            and all(map(signed, by.values()))
            and isinstance(top, list) and len(top) <= MAX_TOP
            and all(isinstance(t, list) and len(t) == 2
                    and isinstance(t[0], str) and NAME.fullmatch(t[0])
                    and signed(t[1]) for t in top))


def checked_spread(sp) -> bool:
    return (isinstance(sp, list) and len(sp) == 2
            and all(isinstance(x, list) and len(x) == 2
                    and all(map(finite, x)) for x in sp))


def checked_layouts(r) -> bool:
    ls = r.get("layouts")
    if ls is None:
        return "sensitive" not in r
    return (r["metric"] == "ir" and isinstance(ls, list)
            and 0 < len(ls) <= MAX_LAYOUTS
            and all(isinstance(x, list) and len(x) == 2
                    and all(finite(v) and v > 0 for v in x) for x in ls)
            and r.get("sensitive", True) is True
            and ("sensitive" not in r or r["class"] == "neutral"))


def check(data, head_sha: str) -> dict:
    """\\p data if it is a report of \\p head_sha, else raises Invalid."""
    if not (isinstance(data, dict) and KEYS <= set(data) <= KEYS
            | {"watched", "categories", "skipped", "unmeasured",
               "machine"}):
        raise Invalid("not a report")
    if type(data["version"]) is not int or data["version"] != VERSION:
        raise Invalid(f"version {data['version']!r}")
    if data["head_sha"] != head_sha:
        raise Invalid("a report of another commit")
    if data["mode"] not in MODES:
        raise Invalid(f"mode {data['mode']!r}")
    if not (isinstance(data["env"], str) and ENV.fullmatch(data["env"])):
        raise Invalid("env is malformed")
    if not (isinstance(data["base_sha"], str)
            and SHA.fullmatch(data["base_sha"])):
        raise Invalid("base_sha is not 40-hex")
    if "skipped" in data and not (isinstance(data["skipped"], str)
                                  and data["skipped"] in SKIPPED
                                  and data["rows"] == []
                                  and "watched" not in data
                                  and "machine" not in data):
        raise Invalid("skipped is unknown, or has rows")
    cats = data.get("categories", [])
    if not (isinstance(cats, list) and len(cats) <= MAX_CATEGORIES and all(
            isinstance(c, str) and CATEGORY.fullmatch(c) for c in cats)
            and len(set(cats)) == len(cats)):
        raise Invalid("categories is not a list of names")
    t = data["threshold"]

    def profile(p):
        return (isinstance(p, dict) and set(p) <= set(WATCH)
                and all(map(finite, p.values())))
    by = t.get("category", {}) if isinstance(t, dict) else None
    if not (isinstance(t, dict) and set(WATCH) <= set(t) <= set(WATCH)
            | {"hot", "category"} and all(finite(t[m]) for m in WATCH)
            and profile(t.get("hot", {})) and isinstance(by, dict)
            and all(c in cats and profile(p) for c, p in by.items())):
        raise Invalid("threshold is not metric -> percent")
    w = data.get("watched", [])
    if not (isinstance(w, list) and len(w) <= MAX_WATCHED and all(
            isinstance(x, dict) and set(x) == WATCHED
            and all(isinstance(x[k], str) and NAME.fullmatch(x[k])
                    for k in ("symbol", "case"))
            and x["class"] in CLASSES
            and all(x[k] is None or isinstance(x[k], list)
                    and len(x[k]) == 2 and all(map(finite, x[k]))
                    for k in ("base", "head")) for x in w)):
        raise Invalid("watched is malformed")
    rows = data["rows"]
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise Invalid("rows is not a list of at most 5000")
    for r in rows:
        if not (isinstance(r, dict) and ROW <= set(r) <= ROW | OPTIONAL
                and r.get("accepted", True) is True
                and r.get("hot", True) is True
                and ("category" not in r or r["category"] in cats)
                and checked_why(r.get("why", {}))
                and checked_layouts(r)
                and ("spread" not in r or r["metric"] in WATCH
                     and checked_spread(r["spread"]))):
            raise Invalid("a row is malformed")
        if not (isinstance(r["name"], str) and NAME.fullmatch(r["name"])):
            raise Invalid("a name is not printable ASCII, 1-200")
        if r["metric"] not in METRICS or r["class"] not in CLASSES:
            raise Invalid("a metric or class is unknown")
        if r["metric"] == "text_size" and r["class"] not in (*MARK, "nc"):
            raise Invalid("a .text size row's class is not red, green, "
                          "neutral or nc")
        for k in ("base", "head"):
            if r[k] is not None and not finite(r[k]):
                raise Invalid(f"{k} is not a finite number >= 0")
        # Only a gated row the head lost is judged with a side missing.
        if not ((r["base"] is not None or r["class"] == "nc")
                and (r["head"] is not None or r["class"] in ("red", "nc"))):
            raise Invalid("a row of one side is not n/c")
    lost = data.get("unmeasured", [])
    if not (isinstance(lost, list)
            and all(isinstance(m, str) and m in METRICS for m in lost)
            and len(set(lost)) == len(lost)
            and not any(r["metric"] in lost for r in rows)):
        raise Invalid("unmeasured is not a list of metrics without rows")
    if "machine" in data and not (isinstance(data["machine"], str)
                                  and data["machine"] in MACHINE
                                  and not any(r["metric"] in WATCH
                                              for r in rows)):
        raise Invalid("machine is unknown, or has time or RSS rows")
    return data


def parse(raw: bytes, head_sha: str) -> dict:
    return check(loads(raw), head_sha)


def delta(r: dict) -> str:
    """A row's change, short: a percent, per call, or in bytes."""
    if r["base"] is not None and r["head"] is None:
        return "not in the head"
    if r["base"] is None or r["head"] is None:
        return "n/c"
    if r["metric"] == "allocs":
        d = r["head"] - r["base"]
        # A hot row's: less than one allocation in ten calls is red too.
        return f"{d:+.2f} per call" if 0 < abs(d) < 0.1 else \
            f"{d:+.1f} per call"
    if r["metric"] == "text_size":
        return f"{r['head'] - r['base']:+.0f} B"
    if not r["base"]:
        return "n/c"
    return f"{100 * (r['head'] - r['base']) / r['base']:+.1f}%"


def per_call(r: dict) -> str:
    """A counted row's change in its own unit: "+124 instructions per
    call"; empty for any other."""
    if r["metric"] != "ir" or \
            r["base"] is None or r["head"] is None:
        return ""
    return f"{r['head'] - r['base']:+.0f} {SHOWN[r['metric']]}"


def layout_range(r: dict) -> str:
    """A re-measured row's change on its layouts: "-44.5…+167.7% on 4
    layouts"."""
    d = sorted(100 * (h - b) / b for b, h in r["layouts"])
    return f"{d[0]:+.1f}…{d[-1]:+.1f}% on {plural(len(d), 'layout')}"


def mean(xs) -> float:
    return sum(xs) / len(xs)


def mean_sd(xs) -> list:
    """[mean, sample standard deviation] of two or more samples."""
    m = mean(xs)
    return [m, math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))]


def spread(r: dict, t: float) -> str:
    """A WATCH row's runs, base → head, and whether they moved: "182.1 ±
    0.3 → 190.0 ± 0.4 MiB ⚠ +4.3% (> 2%)", or "(+4.9%, ≤ 10%)"."""
    (bm, bs), (hm, hs) = r["spread"]
    if r["metric"] == "peak_rss":
        div, unit = 1 << 20, "MiB"
    else:
        div, unit = next((d, u) for d, u in ((1e9, "s"), (1e6, "ms"),
                                             (1e3, "µs"), (1, "ns"))
                         if bm >= d or d == 1)
    # Every number with the decimals the base's mean needs (0.41, 182.1),
    # or more, up to 3, for a spread that would show as 0.
    k = 2 if bm / div < 10 else 1
    sd = max(bs, hs) / div
    if 0 < sd < 10 ** -k:
        k = min(3, math.ceil(-math.log10(sd)))
    text = " → ".join(f"{m / div:.{k}f} ± {s / div:.{k}f}"
                      for m, s in ((bm, bs), (hm, hs))) + f" {unit}"
    d = 100 * (hm - bm) / bm if bm else 0.0
    if r["class"] == "look":
        return f"{text} ⚠ {d:+.1f}% (> {t:g}%)"
    if abs(d) > t:
        return f"{text} ({d:+.1f}%, runs overlap)"
    return f"{text} ({d:+.1f}%, ≤ {t:g}%)"


def limit(report: dict, r: dict) -> float:
    """The threshold of WATCH row \\p r: its category's or a hot row's,
    the stricter, if it has one, else the default."""
    t, m = report["threshold"], r["metric"]
    own = [p[m] for p in (t.get("category", {}).get(r.get("category"), {}),
                          t.get("hot", {}) if r.get("hot") else {})
           if m in p]
    return min(own) if own else t[m]


def watched_lines(report: dict, code, moved: bool = False) -> list:
    """The Watched functions block: one line per function and case, red
    first, then by how far the inclusive cost rose; with \\p moved, of
    the red and green ones only."""
    def up(x):
        b, h = x["base"], x["head"]
        return h[0] - b[0] if b and h else 0.0
    order = {"red": 0, "green": 1, "info": 3, "nc": 4}     # the rest: 2
    out = []
    for x in sorted((x for x in report.get("watched", []) if not moved
                     or x["class"] in ("red", "green")),
                    key=lambda x: (order.get(x["class"], 2), -up(x))):
        b, h = x["base"], x["head"]
        what = f"{code(x['symbol'])} in {code(x['case'])}"
        if not h:
            out.append(f"{what}: not in the head's dump (inlined, or not "
                       "called: watch its caller)" if x["class"] == "info"
                       else f"{what}: not measured (no dump of the case)")
            continue
        mark = {"red": "🔴 ", "green": "🟢 "}.get(x["class"], "")
        text = f"{h[0]:,.0f} inclusive, {h[1]:,.0f} self"
        if b:
            d = f" ({100 * (h[0] - b[0]) / b[0]:+.1f}%)" if b[0] else ""
            text = (f"{b[0]:,.0f} → {h[0]:,.0f} inclusive{d}, "
                    f"{b[1]:,.0f} → {h[1]:,.0f} self")
        out.append(f"{mark}{what}: {text} instructions per call")
    return out


def rise(r: dict) -> float:
    """How far a row moved up, for ordering the worst: the absolute
    change, which is what the path costs more (a % of a near-empty path
    would name the cheapest rows)."""
    if r["base"] is None or r["head"] is None:
        return 0.0
    return r["head"] - r["base"]


def new(r: dict) -> bool:
    return not r.get("accepted")


def by_whom(r: dict, who: dict) -> str:
    """Who accepted row \\p r, in a clause: " by `alice` ([comment](url))";
    none if \\p who, the bot's (name, metric) -> (login, URL), does not
    say. A name in a code span, never a mention: the status comment
    notifies no one."""
    b = None if new(r) else who.get((r["name"], r["metric"]))
    return f" by `{b[0]}` ([comment]({b[1]}))" if b else ""


def more_accepted(rows: list, who: dict) -> str:
    """The accepted rows of \\p rows, counted apart, by who accepted them
    where as \\p who says: " (5 more accepted: 3 by `alice`
    [comment](url), 2 not attributed)"."""
    n = {}
    for r in rows:
        if r["class"] == "red" and not new(r):
            b = who.get((r["name"], r["metric"]))
            k = tuple(b) if b else None
            n[k] = n.get(k, 0) + 1
    if not n:
        return ""
    said = sorted((k for k in n if k), key=lambda k: -n[k])
    parts = [f"{n[k]} by `{k[0]}` [comment]({k[1]})"
             for k in said[:MAX_WORST]]
    if len(said) > MAX_WORST:
        parts.append(f"{sum(n[k] for k in said[MAX_WORST:])} by others")
    if None in n and parts:
        parts.append(f"{n[None]} not attributed")
    return f" ({sum(n.values())} more accepted" + (
        ": " + ", ".join(parts)) * bool(parts) + ")"


def amount(r: dict) -> float:
    """How far a row rose, in the unit of its red rule: % for ir, per call
    for allocs, bytes for .text; 0 for a row not on both sides. What /ci
    perf accept keeps, and a later push's row is held to."""
    if r["base"] is None or r["head"] is None:
        return 0.0
    if r["metric"] == "ir":
        return round(pct_of(r), 2)
    return round(r["head"] - r["base"], 2)


def pct_of(r: dict) -> float:
    return 100 * (r["head"] - r["base"]) / r["base"] if r["base"] else 0.0


def red_rows(report: dict) -> list:
    """[name, metric, amount] of the new red rows, worst first: what /ci
    perf accept takes."""
    rows = sorted((r for r in report["rows"] if r["class"] == "red"
                   and new(r)), key=rise, reverse=True)
    return [[r["name"], r["metric"], amount(r)] for r in rows][:MAX_RED]


def tally(rows: list) -> dict:
    """\\p rows' counts per class, a red row's under red if new, else
    under accepted."""
    n = {c: sum(r["class"] == c for r in rows) for c in CLASSES}
    n["accepted"] = sum(r["class"] == "red" and not new(r) for r in rows)
    n["red"] -= n["accepted"]
    return n


def counts(rows: list) -> str:
    n = tally(rows)
    parts = [f"{MARK[c]} {n[c]}" for c in ("red", "green", "neutral")
             if n[c] or c != "green"]
    if n["accepted"]:
        parts[0] = f"🔴 {n['red']} new · {n['accepted']} accepted"
    if n["nc"]:
        parts.append(f"{n['nc']} n/c")
    return " · ".join(parts)


def by_category(report: dict, rows: list, code) -> str:
    """\\p rows' counts per category, in the report's order and as
    counts() gives the line's: "`reflection` ⚪ 219 · `AST mutation` 🔴 1
    new, 1 accepted ⚪ 50 n/c 2"."""
    out = []
    for c in report.get("categories", []):
        n = tally([r for r in rows if r.get("category") == c])
        marks = [f"{MARK[k]} {n[k]}" for k in MARK if n[k]]
        if n["accepted"]:
            red = f"🔴 {n['red']} new, {n['accepted']} accepted"
            marks = [red] + marks[1:] if n["red"] else [red] + marks
        if n["nc"]:
            marks.append(f"n/c {n['nc']}")
        if marks:
            out.append(f"{code(c)} {' '.join(marks)}")
    return " · ".join(out)


def plural(n: float, what: str) -> str:
    return f"{n:g} {what}{'s' * (n != 1)}"


def allocate(n: int) -> str:
    return plural(n, "row") + " allocate" + "s" * (n == 1) + " more"


def why(report: dict, r: dict, code, link, allocs: dict,
        who=None) -> str:
    """Red row \\p r's line, folded under the Perf note: its change by
    origin, the functions that changed most with their calls, its time,
    and its allocations if they rose too; \\p link shows a row's name."""
    mark = "⚪~" if r.get("sensitive") else \
        MARK.get(r["class"], "") + ("" if new(r) else " accepted")
    line = f"{mark} {link(r['name'])}{by_whom(r, who or {})} {delta(r)}"
    if per_call(r):
        line += f" ({per_call(r)})"
    if "layouts" in r:
        line += f", {layout_range(r)}"
    w = r.get("why", {})
    by = {k: v for k, v in w.get("by", {}).items() if abs(v) >= 1}
    if by:
        line += ": " + ", ".join(f"{ORIGIN.get(k, k)} {by[k]:+.0f}"
                                 for k in ORIGINS if k in by)
    if w.get("top"):
        fns = []
        for (f, d), c in zip(w["top"], w.get("calls", [None] * MAX_TOP)):
            fns.append(f"{code(f)} {d:+.0f}")
            if c and c[0] == c[1] > 0:
                fns[-1] += f" ({plural(c[1], 'call')}, as before)"
            elif c and c[0] != c[1]:
                fns[-1] += f" ({c[0]:g} → {plural(c[1], 'call')})"
        line += "; " + ", ".join(fns)
    x = next((x for x in report["rows"] if x["name"] == r["name"]
              and x["metric"] == "real_time" and "spread" in x), None)
    if x:
        line += "; time " + spread(x, limit(report, x))
    a = allocs.get(r["name"])
    if a and a["class"] == "red":
        line += "; allocations " + (
            delta(a) if a["head"] is None
            else f"{a['base']:g} → {a['head']:g} per call")
    return line


def dashboard(repo: str) -> str:
    """The dashboard's page of \\p repo (owner/name) if it reads it."""
    return f"{DASHBOARD}?repo={repo}" if BOARD.fullmatch(repo) \
        and ".." not in repo else ""


def kib(d: float, sign: str = "+") -> str:
    return f"{d:{sign}.0f} B" if abs(d) < 1024 else \
        f"{d / 1024:{sign}.0f} KiB"


def text_size(r: dict, code) -> str:
    """A .text size row, in a clause: "🔴 `libX.so` +77 KiB (+0.1%, > 4
    KiB)"."""
    if r["class"] == "nc" or r["base"] is None:
        return f"{code(r['name'])} .text n/c"
    if r["head"] is None:
        return f"🔴 {code(r['name'])} .text {delta(r)}"
    rule = ("≤ " if r["class"] == "neutral" else "> ") + kib(TEXT_STEP, "")
    return (f"{MARK[r['class']]} {code(r['name'])} "
            f"{kib(r['head'] - r['base'])} ({pct_of(r):+.1f}%, {rule}"
            + ("" if new(r) else ", accepted") + ")")


def counted(rows: list, text: str) -> str:
    """\\p text, a count of \\p rows, with the accepted ones apart: "3
    slower rows (2 new, 1 accepted)"."""
    n = sum(map(new, rows))
    return text + (f" ({n} new, {len(rows) - n} accepted)"
                   if n < len(rows) else "")


def memory(report: dict, procs: list, code) -> tuple:
    """The processes' peak RSS, in a clause: "peak memory +0.5% `hot
    cases`, +0.8% `start-up` (≤ 2%)", ⚠ when one moved beyond its
    threshold; and what it says of each."""
    lims = [limit(report, p) for p in procs]
    out, said = [], []
    for p, t in zip(procs, lims):
        (bm, _), (hm, _) = p["spread"]
        d = 100 * (hm - bm) / bm if bm else 0.0
        out.append(f"{d:+.1f}% {code(p['name'])}")
        why = (f"> {t:g}%" if p["class"] == "look" else "runs overlap"
               if abs(d) > t else f"≤ {t:g}%" if len(set(lims)) > 1 else "")
        if why:
            out[-1] += f" ({why})"
        said.append(why)
    text = ("⚠ " if any(p["class"] == "look" for p in procs) else "") \
        + "peak memory " + ", ".join(out)
    return text if any(said) else text + f" (≤ {lims[0]:g}%)", said


def note(report: dict, url: str, code, commands: bool = False,
         repo: str = "", who=None) -> tuple:
    """(key, text, folds) of the Perf note: its line, and the [summary,
    lines] to fold under it; \\p code makes a code span. With \\p
    commands, a new red row brings the /ci perf accept commands that would
    accept it, ready to copy. \\p repo, the repository's owner/name, links
    the dashboard when the dashboard reads it. \\p who, (name, metric) ->
    (login, comment URL), says who accepted a row: from the
    bot's state (status_comment.accepted_by()), never from the report."""
    who = who or {}
    rows = report["rows"]
    by = {m: [r for r in rows if r["metric"] == m] for m in SHOWN}
    allocs = {r["name"]: r for r in by["allocs"]}
    board = dashboard(repo)

    def link(name):
        return (f"[{code(name)}]({board}#row-"
                f"{urllib.parse.quote(name, safe='')})" if board
                else code(name))
    parts, key = [], [report["mode"], report["base_sha"][:7]]
    if "skipped" in report:
        parts.append(f"not measured: {SKIPPED[report['skipped']]}")
        key.append(report["skipped"])
    if report.get("unmeasured"):
        parts.append(", ".join(NAMED.get(m, m) for m in report["unmeasured"])
                     + " not measured (the base recorded none)")
        key.append("unmeasured " + ",".join(report["unmeasured"]))
    slow = sorted((r for r in by["ir"] if r["class"] == "red"), key=rise,
                  reverse=True)
    more = sorted((r for r in by["allocs"] if r["class"] == "red"),
                  key=rise, reverse=True)
    # The allocation rises of rows the fold does not list above.
    only = [r for r in more
            if r["name"] not in {x["name"] for x in slow[:MAX_WHY]}]
    if by["ir"]:
        n = tally(by["ir"])
        text = f"{SHOWN['ir']}: {n['red']} of " \
            f"{plural(len(by['ir']), 'row')} slower" + more_accepted(
                by["ir"], who)
        moved = [r for r in by["ir"] if r.get("sensitive")]
        n["neutral"] -= len(moved)
        n["sensitive"] = len(moved)
        text += "".join(f", {n[c]} {w}" for c, w in (
            ("green", "faster"), ("neutral", "unchanged"),
            ("sensitive", "layout-sensitive"),
            ("nc", "not comparable")) if n[c])
        parts.append(text)
        key.append(f"ir {counts(by['ir'])}")
        if moved:
            key.append("sensitive " + ",".join(r["name"] for r in moved))
    n = tally(by["allocs"])
    if n["red"] or n["accepted"]:
        parts.append(allocate(n["red"]) + more_accepted(by["allocs"], who))
        key.append(f"allocs {counts(by['allocs'])}")
    # Who accepted rows where, which the note says and its counts do not.
    said = sorted({int(who[k][1].rsplit("-", 1)[1]) for k in {
        (r["name"], r["metric"]) for r in rows if not new(r)} if k in who})
    if said:
        key.append("by " + ",".join(map(str, said[-20:])))
    # The rows the first fold names, as it shows them.
    key.append(",".join(f"{r['name']}{'' if new(r) else '+'}"
                        for r in slow[:MAX_WHY] + only[:MAX_WORST]))
    for r in by["text_size"][:MAX_WORST]:
        parts.append(text_size(r, code))
        key.append(f"{parts[-1]} {r['class']}")
    if len(by["text_size"]) > MAX_WORST:
        parts.append(plural(len(by["text_size"]) - MAX_WORST,
                            "more .text size"))
    t = report["threshold"]
    procs = [r for r in rows if r["metric"] == "peak_rss"
             and "spread" in r][:MAX_PROCESSES]
    if procs:
        text, said = memory(report, procs, code)
        parts.append(text)
        key.append("rss " + ",".join(said))
    if "machine" in report:
        parts.append("time and RSS not compared: "
                     + MACHINE[report["machine"]])
        key.append("machine " + report["machine"])
    named = {p["name"] for p in procs}
    looks = [r for r in rows if r["class"] == "look"
             and r["metric"] == "real_time" and r["name"] not in named]
    if looks:
        key.append(f"look {len(looks)}")
    kept = [r for r in rows if r["class"] == "look"
            and r["metric"] == "retained_bytes"]
    if kept:
        worst = sorted(kept, key=rise, reverse=True)[:MAX_WORST]
        parts.append(f"retained bytes ⚠ {len(kept)} grew; worst " + ", ".join(
            f"{code(r['name'])} {r['head'] - r['base']:+,.0f} B"
            for r in worst))
        key.append(f"kept {','.join(r['name'] for r in kept)}")
    if not parts:
        parts.append("no comparable results")
    folds = []
    if slow or more:
        lines = [why(report, r, code, link, allocs, who)
                 for r in slow[:MAX_WHY]]
        if len(slow) > MAX_WHY:
            lines.append("…and " + plural(len(slow) - MAX_WHY,
                                          "more slower row"))
        if only:
            lines.append("allocations of the rows not listed above: "
                         + ", ".join(
                f"{link(r['name'])} {delta(r)}"
                + ("" if new(r) else " (accepted)")
                for r in only[:MAX_WORST]) + (
                    f", …and {len(only) - MAX_WORST} more"
                    if len(only) > MAX_WORST else ""))
        folds.append((", ".join(
            [counted(slow, plural(len(slow), "slower row"))] * bool(slow)
            + [counted(more, allocate(len(more)))] * bool(more)), lines))
    moved = sorted((r for r in by["ir"] if r.get("sensitive")), key=rise,
                   reverse=True)
    if moved:
        folds.append((plural(len(moved), "layout-sensitive row"), [
            "not 🔴: a change smaller than about twice a row's range "
            "across layouts is not shown 🔴"] + [
            why(report, r, code, link, allocs) for r in moved[:MAX_WHY]] + ([
                "…and " + plural(len(moved) - MAX_WHY, "more")]
                if len(moved) > MAX_WHY else [])))
    rest = []
    per = by_category(report, by["ir"], code)
    if per:
        rest.append(f"{SHOWN['ir']} by class: {per}")
        key.append(per)
    for p in procs:
        text = f"{code(p['name'])}: RSS {spread(p, limit(report, p))}"
        time = next((r for r in rows if r["name"] == p["name"]
                     and r["metric"] == "real_time" and "spread" in r), None)
        if time:
            text += f" · time {spread(time, limit(report, time))}"
        rest.append(text)
        key.append(f"{p['name']} {p['class']} {time and time['class']}")
    if looks:
        hot = t.get("hot", {}).get("real_time")
        own = [f"🔥 > {hot:g}%"] if hot is not None else []
        own += [f"{code(c)} > {p['real_time']:g}%"
                for c, p in t.get("category", {}).items()
                if "real_time" in p and any(r.get("category") == c
                                            for r in looks)]
        rest.append(f"time ⚠ {len(looks)} moved > {t['real_time']:g}%"
                    + (f" ({', '.join(own)})" if own else ""))
    watch = report.get("watched", [])
    if watch:
        lines = watched_lines(report, code, moved=True)
        rest.append(f"watched functions: {len(lines)} of {len(watch)} moved")
        rest += lines[:MAX_SHOWN]
        key.append("watched " + ",".join([
            f"{x['symbol']} {x['case']} {x['class']}" for x in watch
            if x["class"] in ("red", "green")][:MAX_SHOWN]))
    # Why: a row's rebuild noise needs the nightly's rebuild records.
    rest.append(f"{NOISE} not measured yet")
    # The worst new red row of the first metric that has one.
    worst = next((max(rs, key=rise) for rs in (
        [r for r in by[m] if r["class"] == "red" and new(r)] for m in SHOWN)
        if rs), None)
    accept = (" · accept: " + code(f"/ci perf accept {worst['name']}")
              + " or `/ci perf accept all`") if commands and worst else ""
    if rows:
        folds.append(("Classes, processes, watched functions", rest))
    return (" / ".join(key),
            " · ".join(parts)
            + f" — vs `{report['base_sha'][:7]}` on `{report['env']}`"
            + (f" · [history]({board})" if board else "")
            + f"{accept} · [run]({url}) · {HELP}", folds)
