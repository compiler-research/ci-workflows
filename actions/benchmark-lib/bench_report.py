"""benchmark-compare's report.json, version 1, and the Perf note of it.

benchmark-compare writes the report; ci-status's privileged job reads it
from the artifact of a pull request's run, checks it with check(), and
turns it into one line with note(). Nothing in the report is trusted: the
classes are taken as given (the note is advisory; the gate is the compare
job's own conclusion), but every field is checked and every name goes into
the comment as a code span. See docs/benchmarks.md.
"""

import math

from bench_record import ENV, METRICS, NAME, SHA, Invalid, finite, loads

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
ROW = {"name", "metric", "base", "head", "class"}
# Never red, never failing: shown as mean ± sd, ⚠ beyond their threshold
# (the report's "threshold", in %).
WATCH = ("real_time", "peak_rss")
# A row may also say that the CI users accepted it ("accepted": true,
# /ci perf accept), why it moved ("why": its change in instructions per
# call by origin, from benchmark-measure's kept callgrind dumps, with at
# most MAX_TOP functions that changed most);
# and a WATCH row its runs' spread ("spread": [[mean, sd] of the base, of
# the head]).
OPTIONAL = {"accepted", "why", "spread"}
ORIGINS = ("own", "clang/LLVM", "libstdc++", "libc", "other")
ORIGIN = {"own": "this patch's code"}
MAX_TOP, MAX_WHY = 2, 8
MAX_RED = 200       # status_comment.MAX_PERF_NAMES
MAX_PROCESSES = 3   # the processes whose RSS and time the note shows
DOCS = ("https://github.com/compiler-research/ci-workflows/blob/main/"
        "docs/benchmarks.md")
NOISE = f"[rebuild noise]({DOCS}#rebuild-noise)"
HELP = f"[?]({DOCS}#reading-the-perf-line)"


def signed(x) -> bool:
    try:
        return (isinstance(x, (int, float)) and not isinstance(x, bool)
                and math.isfinite(x))
    except OverflowError:   # an int beyond any float
        return False


def checked_why(w) -> bool:
    if not (isinstance(w, dict) and set(w) <= {"by", "top"}):
        return False
    by, top = w.get("by", {}), w.get("top", [])
    return (isinstance(by, dict) and set(by) <= set(ORIGINS)
            and all(map(signed, by.values()))
            and isinstance(top, list) and len(top) <= MAX_TOP
            and all(isinstance(t, list) and len(t) == 2
                    and isinstance(t[0], str) and NAME.fullmatch(t[0])
                    and signed(t[1]) for t in top))


def checked_spread(sp) -> bool:
    return (isinstance(sp, list) and len(sp) == 2
            and all(isinstance(x, list) and len(x) == 2
                    and all(map(finite, x)) for x in sp))


def check(data, head_sha: str) -> dict:
    """\\p data if it is a report of \\p head_sha, else raises Invalid."""
    if not (isinstance(data, dict) and set(data) == KEYS):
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
    t = data["threshold"]
    if not (isinstance(t, dict) and set(t) == set(WATCH)
            and all(map(finite, t.values()))):
        raise Invalid("threshold is not metric -> percent")
    rows = data["rows"]
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise Invalid("rows is not a list of at most 5000")
    for r in rows:
        if not (isinstance(r, dict) and ROW <= set(r) <= ROW | OPTIONAL
                and r.get("accepted", True) is True
                and checked_why(r.get("why", {}))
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
        return f"{r['head'] - r['base']:+.1f} per call"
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


def rise(r: dict) -> float:
    """How far a row moved up, for ordering the worst: the absolute
    change, which is what the path costs more (a % of a near-empty path
    would name the cheapest rows)."""
    if r["base"] is None or r["head"] is None:
        return 0.0
    return r["head"] - r["base"]


def new(r: dict) -> bool:
    return not r.get("accepted")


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


def why(report: dict, code) -> list:
    """One line per row with a why, worst first: what the comment folds
    under the Perf note; \\p code makes a code span."""
    times = {r["name"]: r for r in report["rows"]
             if r["metric"] == "real_time" and "spread" in r}
    rows = sorted((r for r in report["rows"] if "why" in r), key=rise,
                  reverse=True)[:MAX_WHY]
    out = []
    for r in rows:
        w = r["why"]
        mark = MARK.get(r["class"], "") + ("" if new(r) else " accepted")
        line = f"{mark} {code(r['name'])} {delta(r)}"
        if per_call(r):
            line += f" ({per_call(r)})"
        by = {k: v for k, v in w.get("by", {}).items() if abs(v) >= 1}
        if by:
            line += ": " + ", ".join(f"{ORIGIN.get(k, k)} {by[k]:+.0f}"
                                     for k in ORIGINS if k in by)
        if w.get("top"):
            line += "; " + ", ".join(f"{code(f)} {d:+.0f}"
                                     for f, d in w["top"])
        if "by" in w and w["by"].get("own", 0) <= 0 < rise(r):
            line += " — not this patch's code"
        if r["name"] in times:
            line += "; time " + spread(times[r["name"]],
                                       report["threshold"]["real_time"])
        out.append(line)
    return out


def note(report: dict, url: str, code, commands: bool = False) -> tuple:
    """(key, text) of the Perf note; \\p code makes a code span. With
    \\p commands, a new red row brings the /ci perf accept commands that
    would accept it, ready to copy."""
    rows = report["rows"]
    by = {m: [r for r in rows if r["metric"] == m] for m in SHOWN}
    parts, key = [], [report["mode"], report["base_sha"][:7]]
    where = f"head-to-head vs `{report['base_sha'][:7]}`"
    first = True
    for metric, shown in SHOWN.items():
        rs = by[metric]
        if not rs:
            continue
        reds = sorted((r for r in rs if r["class"] == "red" and new(r)),
                      key=rise, reverse=True)[:MAX_WORST]
        if metric == "text_size":
            text = " · ".join(f"{shown} n/c" if r["class"] == "nc" else
                              f"{shown} {MARK[r['class']]} {delta(r)}"
                              + ("" if new(r) else " (accepted)")
                              for r in rs)
            key.append(text)
            parts.append(text)
            continue
        text = counts(rs)
        key.append(f"{metric} {text} " + ",".join(r["name"] for r in reds))
        if first:
            text += f" — {shown}, {where} on `{report['env']}`"
            first = False
        else:
            text = f"{shown} {text}"
        if reds:
            text += "; worst " + ", ".join(
                f"{code(r['name'])} {delta(r)}" for r in reds)
        parts.append(text)
    t = report["threshold"]
    procs = [r for r in rows if r["metric"] == "peak_rss"
             and "spread" in r][:MAX_PROCESSES]
    named = {r["name"] for r in procs}
    looks = [r for r in rows if r["class"] == "look"
             and r["metric"] != "peak_rss" and r["name"] not in named]
    if looks:
        parts.append(f"time ⚠ {len(looks)} moved > {t['real_time']:g}%")
        key.append(f"look {len(looks)}")
    for p in procs:
        text = f"{code(p['name'])}: RSS {spread(p, t['peak_rss'])}"
        time = next((r for r in rows if r["name"] == p["name"]
                     and r["metric"] == "real_time" and "spread" in r), None)
        if time:
            text += f" · time {spread(time, t['real_time'])}"
        parts.append(text)
        key.append(f"{p['name']} {p['class']} {time and time['class']}")
    if not parts:
        parts.append("no comparable results")
    # Why: a row's rebuild noise needs the nightly's rebuild records.
    parts.append(f"{NOISE} not measured yet")
    # The worst new red row of the first metric that has one.
    worst = next((max(rs, key=rise) for rs in (
        [r for r in by[m] if r["class"] == "red" and new(r)] for m in SHOWN)
        if rs), None)
    if commands and worst:
        parts.append("accept: " + code(f"/ci perf accept {worst['name']}")
                     + " or `/ci perf accept all`")
    return (" / ".join(key),
            " · ".join(parts) + f" · [run]({url}) · {HELP}")
