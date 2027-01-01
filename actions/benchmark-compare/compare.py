#!/usr/bin/env python3
"""Compares the run records of a pull request's base and head.

  compare.py --head H --base B [--dumps DIR] [--pull-request N]
             [--skipped WHY] [settings] [outputs]

  settings: --thresholds F (.github/benchmarks/thresholds.json)
            --renames F    (.github/benchmarks/renames.json)
            --watch F      bench-watch.json: the hot rows, the
                           functions to watch and the rows' categories
  layouts:  --layout-tests F  write the tests of the red instructions
                           rows, as the watch file's "tests" names them,
                           ':'-separated, for benchmark-measure --layouts,
                           and stop
            --layouts DIR  benchmark-measure --layouts' records
  outputs:  --report F     report.json v1, the benchmark-report artifact
            --summary F    the full table, Markdown (the step summary)
            --run-url U    the Perf note's link, for --note
            --note F       the Perf note's line, as ci-status renders it

Per name and metric (docs/benchmarks.md, RFC section 5.1):
  ir                red: median delta > T and the head's samples all above
                    the base's (with one sample a side: above); green:
                    < -T and all below; else neutral
  allocs            red: head - base > 0.5 per op, ranges disjoint;
                    green: base - head > 0.5, ranges disjoint
  text_size         red: grows by more than 4096 B; green: shrinks by more
  real_time,        never red or green, never fail the job: "look" (⚠) if
  peak_rss          the mean moved by more than T (10%, 2%) and the two
                    sides' runs do not overlap; otherwise "info"; base and
                    head are also given as mean and sd
  any other         "info" (retained_bytes, and the schema's metrics that
                    no action produces yet)
  n/c               missing on a side, or, for ir, a 0 sample; but a row of
                    a metric thresholds.json gates that the base has and
                    the head has not is red: a benchmark that stops
                    measuring a case must not pass the gate

A row of a category (bench-watch.json's "categories", e.g. an API
class) is judged by thresholds.json's "category" for it instead of the
defaults. A hot row, a case that --watch lists, is judged by
thresholds.json's "hot" (docs/benchmarks.md), and by the stricter of the
two where it has a category too: instructions beyond 1%, any further
allocation per call red, time beyond 5% look, retained bytes look at any
increase, the ranges apart. For each watched function and case, the kept
dumps (--dumps) give its own (self) and inclusive instructions per call,
red beyond the case's instructions threshold. --dumps holds
benchmark-measure's kept callgrind dumps (base/, head/): the red rows say
where their instructions moved.

With --layouts, a red instructions row measured on each of the other
layouts (base-<seed>.json and head-<seed>.json in DIR) is judged by
them instead: with d its change on each, m their median and s their
range, a row whose s is at most the larger of its threshold T and |m|/2
is red if m > T, green if m < -T, else neutral; any other is
layout-sensitive, neutral with "sensitive", as its change depends on
where the heap and the stack start, not on the code. A row is never
red for its first run alone once its layouts are measured; one that
misses a layout keeps its first verdict.

With --pull-request, the rows the CI users accepted with /ci perf accept
(docs/bot-commands.md) are read from the pull request's status comment,
through the API with GITHUB_TOKEN: only the bot's comment, whose hidden
block only the bot-commands job writes them to, each with how far it
rose when it was accepted (bench_report.amount()). A red row that rose no
more than that plus its threshold is counted apart and does not fail the
job; one that rose further is new again. The job fails (exit 1) only on a
new red row of a metric thresholds.json lists under "gate". The gate
stops an honest regression: the job runs the pull request's code, which
could change what this step reads, so it is not a security boundary
(docs/benchmarks.md). A record that does not load fails the job too: it
is no comparison.

Time and peak RSS rows are compared only when both records say their
machine was exclusive (bench_record.machine()); otherwise they are
dropped, and the report's "machine" says why.

With --skipped (bench_report.SKIPPED), the base was not measured, or
nothing was: the report has no rows and says why. A base record of no
results beside a head's is "base-failed": the base's benchmark broke,
which is not the pull request's doing. A metric the head recorded and
the base did not (one step crashed on the base only) has no rows either:
the report's "unmeasured" lists it, the note says it was not measured,
and a warning says so, and that its gate, if any, did not judge it.
"""

import argparse
import gzip
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmark-lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "github-lib"))
import bench_record  # noqa: E402
import bench_report  # noqa: E402
import status_comment  # noqa: E402
from bench_record import median  # noqa: E402
from gh_rest import GitHub, code  # noqa: E402

# Shown as mean ± sd and marked ⚠ beyond their threshold; never red.
WATCH = bench_report.WATCH
DEFAULT_T = {"ir": 2.0, "real_time": 10.0, "peak_rss": 2.0}
# A hot row's: percent for ir and time; per call for allocs and retained
# bytes, red (look) above it.
HOT_T = {"ir": 1.0, "allocs": 0.0, "retained_bytes": 0.0, "real_time": 5.0}
# A threshold's unit, as the Rules line says it.
UNIT = {"ir": "%", "allocs": " per call", "retained_bytes": " B per call",
        "real_time": "%"}
ALLOC_STEP = 0.5          # per op
TEXT_STEP = bench_report.TEXT_STEP
# The metrics compare can make red, of those the schema lets gate.
GATES = ("ir", "allocs", "text_size")
SETTINGS = {"threshold", "gate", "hot", "category"}
MAX_CATEGORIES = bench_report.MAX_CATEGORIES
# Entries of bench-watch.json, and names in each; at most
# bench_report.MAX_WATCHED functions x cases in all.
MAX_WATCH = 200
MARK = {"red": "🔴", "green": "🟢", "neutral": "⚪", "nc": "n/c",
        "look": "⚠", "info": ""}


def settings(path) -> dict:
    """thresholds.json; a mistake in it fails the job."""
    if not path or not Path(path).exists():
        return {"threshold": dict(DEFAULT_T), "gate": [],
                "hot": dict(HOT_T), "category": {}}
    got = bench_record.loads(Path(path).read_bytes())
    if not isinstance(got, dict) or set(got) - SETTINGS:
        raise SystemExit(f"error: {path}: keys are {sorted(SETTINGS)}")
    t = dict(DEFAULT_T, **got.get("threshold", {}))
    hot = got.get("hot", {})
    cats = got.get("category", {})
    gate = got.get("gate", [])
    if not all(m in DEFAULT_T and bench_record.finite(v)
               for m, v in t.items()):
        raise SystemExit(f"error: {path}: threshold is "
                         f"{sorted(DEFAULT_T)} -> percent")
    if not (isinstance(hot, dict) and set(hot) <= set(HOT_T)
            and all(map(bench_record.finite, hot.values()))):
        raise SystemExit(f"error: {path}: hot is {sorted(HOT_T)} -> a "
                         "number")
    if not (isinstance(cats, dict) and all(
            isinstance(k, str) and bench_report.CATEGORY.fullmatch(k)
            and isinstance(v, dict) and set(v) <= set(HOT_T)
            and all(map(bench_record.finite, v.values()))
            for k, v in cats.items())):
        raise SystemExit(f"error: {path}: category is a name (letters, "
                         "digits, ' ._-') -> "
                         f"{sorted(HOT_T)} -> a number")
    if not (isinstance(gate, list) and all(m in GATES for m in gate)):
        raise SystemExit(f"error: {path}: gate lists metrics that can gate"
                         f": {', '.join(GATES)}")
    return {"threshold": t, "gate": gate, "hot": dict(HOT_T, **hot),
            "category": cats}


def watch_file(path) -> tuple:
    """bench-watch.json's entries, {"id", "symbols", "cases"}, and its
    categories, name -> cases; none without \\p path. A mistake in it fails
    the job."""
    if not path:
        return [], {}
    got = load_watch(path)
    return got["watch"], got.get("categories", {})


def watch_tests(path) -> dict:
    """bench-watch.json's "tests", test -> its rows; none without it."""
    return load_watch(path).get("tests", {}) if path else {}


def load_watch(path) -> dict:
    try:
        got = bench_record.loads(Path(path).read_bytes())
    except ValueError as e:
        raise SystemExit(f"error: {path}: {e}")

    def names(xs):
        return (isinstance(xs, list) and len(xs) <= MAX_WATCH and all(
            isinstance(x, str) and bench_record.NAME.fullmatch(x)
            for x in xs))
    if not (isinstance(got, dict) and got.get("version") == 1
            and {"version", "watch"} <= set(got)
            <= {"version", "watch", "categories", "tests"}
            and isinstance(got["watch"], list)
            and len(got["watch"]) <= MAX_WATCH
            and all(isinstance(e, dict)
                    and set(e) == {"id", "symbols", "cases"}
                    and names([e["id"]]) and names(e["symbols"])
                    and names(e["cases"]) for e in got["watch"])
            and sum(len(e["symbols"]) * len(e["cases"]) for e in got["watch"])
            <= bench_report.MAX_WATCHED):
        raise SystemExit(f"error: {path}: not a bench-watch.json of "
                         "version 1 (docs/benchmarks.md)")
    cats = got.get("categories", {})
    if not (isinstance(cats, dict) and len(cats) <= MAX_CATEGORIES
            and all(isinstance(c, str) and bench_report.CATEGORY.fullmatch(c)
                    for c in cats) and all(
                isinstance(v, list) and len(v) <= bench_report.MAX_ROWS
                and all(isinstance(x, str)
                        and bench_record.NAME.fullmatch(x) for x in v)
                for v in cats.values())
            and sum(map(len, cats.values()))
            == len({x for v in cats.values() for x in v})):
        raise SystemExit(f"error: {path}: categories is a name (letters, "
                         "digits, ' ._-') -> its rows, each row in one")
    tests = got.get("tests", {})
    if not (isinstance(tests, dict) and len(tests) <= bench_report.MAX_ROWS
            and all(bench_record.NAME.fullmatch(t) and ":" not in t
                    and isinstance(v, list)
                    and len(v) <= bench_report.MAX_ROWS
                    and all(isinstance(x, str)
                            and bench_record.NAME.fullmatch(x) for x in v)
                    for t, v in tests.items())):
        raise SystemExit(f"error: {path}: tests is a test's name (no ':') "
                         "-> its rows")
    return got


def by_key(rec: dict, renames: dict) -> dict:
    return {(renames.get(r["name"], r["name"]), r["metric"]):
            bench_record.samples(r) for r in rec["results"]}


def pct(b: float, h: float) -> float:
    return 100.0 * (h - b) / b


def classify(metric: str, bs, hs, t: dict, hot=None) -> str:
    """One row's class; \\p hot, the row's own thresholds (its category's,
    a hot row's)."""
    t = dict(t, **hot) if hot else t
    if bs is None or hs is None:
        return "nc"
    up, down = min(hs) > max(bs), max(hs) < min(bs)
    b, h = median(bs), median(hs)
    if metric == "ir":
        if 0 in bs or 0 in hs:
            return "nc"
        d = pct(b, h)
        return ("red" if d > t[metric] and up else
                "green" if d < -t[metric] and down else "neutral")
    if metric == "allocs":
        # A count that moves by a step within one side (threads, caches)
        # is history only: its range rule would fire by chance.
        if max(bs) - min(bs) >= ALLOC_STEP or max(hs) - min(hs) >= ALLOC_STEP:
            return "neutral"
        # One rule for the default and a profile's: red above the step.
        step = (hot or {}).get("allocs", ALLOC_STEP)
        return ("red" if h - b > step and up else
                "green" if b - h > ALLOC_STEP and down else "neutral")
    if metric == "retained_bytes" and "retained_bytes" in (hot or {}):
        return "look" if h - b > hot["retained_bytes"] and up else "info"
    if metric == "text_size":
        return ("red" if h - b > TEXT_STEP else
                "green" if b - h > TEXT_STEP else "neutral")
    return "info"


def look(bs, hs, t: float) -> str:
    """A time or RSS row's class: look (⚠) if its mean moved by more than
    \\p t % and the two sides' runs do not overlap; never red."""
    if bs is None or hs is None or 0 in bs or 0 in hs:
        return "nc"
    d = pct(bench_report.mean(bs), bench_report.mean(hs))
    apart = min(hs) > max(bs) or max(hs) < min(bs)
    return "look" if abs(d) > t and apart else "info"


def slack(metric: str, profile: dict, cfg: dict) -> float:
    """How much further than its accepted amount a red row may rise and
    stay accepted: one threshold of its red rule, in that rule's unit."""
    if metric == "ir":
        return profile.get("ir", cfg["threshold"]["ir"])
    if metric == "allocs":
        return profile.get("allocs", ALLOC_STEP)
    return TEXT_STEP


def head_to_head(head: dict, base: dict, cfg: dict, renames: dict,
                 dumps=None, accepted=None, watch=(),
                 categories=None, layouts=()) -> dict:
    """\\p dumps: the directory of the kept callgrind dumps; \\p accepted:
    (name, metric) -> the amount it was accepted at; \\p watch and
    \\p categories: bench-watch.json's; \\p layouts: [(head, base)] records
    of other layouts."""
    h, b = by_key(head, renames), by_key(base, renames)
    # Time and RSS move with the load: compared only when both sides had
    # the machine to themselves (docs/benchmarks.md, run records).
    machine = bench_record.machine(head, base)
    dropped = machine != "exclusive" and any(
        m in WATCH for _, m in h.keys() | b.keys())
    if dropped:
        h, b = ({k: v for k, v in x.items() if k[1] not in WATCH}
                for x in (h, b))
    accepted = accepted or {}
    hot = {renames.get(n, n) for e in watch for n in e["cases"]}
    categories = categories or {}
    category = {renames.get(n, n): c for c, ns in categories.items()
                for n in ns}
    # A metric the head has and the base recorded none of (its step
    # failed on the base only) is not measured, not n/c row by row. A
    # base of no results at all is the caller's "base-failed".
    lost = sorted({m for _, m in h} - {m for _, m in b}) if b else []
    rows, profiles, other = [], {}, {}
    for name, metric in sorted(h.keys() | b.keys()):
        if metric in lost:
            continue
        bs, hs = b.get((name, metric)), h.get((name, metric))
        profile = profiles[name] = strictest(
            cfg["category"].get(category.get(name), {}),
            cfg["hot"] if name in hot else {})
        if metric in WATCH:
            c = look(bs, hs, profile.get(metric, cfg["threshold"][metric]))
        elif bs and hs is None and metric in cfg["gate"]:
            c = "red"
        else:
            c = classify(metric, bs, hs, cfg["threshold"], profile)
        pairs = by_layout(name, layouts, renames) \
            if c == "red" and metric == "ir" and hs else []
        if pairs:
            c, sensitive = layout_rule(pairs, profile.get(
                "ir", cfg["threshold"]["ir"]))
            other[name] = {"layouts": [[round(x, 3) for x in p]
                                       for p in pairs]}
            if sensitive:
                other[name]["sensitive"] = True
        rows.append((name, metric, c))
    out = []
    own = [n for n, m in h if m == "text_size"]
    for name, metric, c in rows:
        bs, hs = b.get((name, metric)), h.get((name, metric))
        # Time and RSS by their means, as shown with their spread.
        mid = bench_report.mean if metric in WATCH else median
        row = {"name": name, "metric": metric,
               "base": mid(bs) if bs else None,
               "head": mid(hs) if hs else None, "class": c}
        was = accepted.get((name, metric))
        if c == "red" and was is not None and bench_report.amount(row) \
                <= was + slack(metric, profiles[name], cfg):
            row["accepted"] = True
        if name in hot:
            row["hot"] = True
        if name in category:
            row["category"] = category[name]
        if metric == "ir":
            row.update(other.get(name, {}))
        if metric in WATCH and c != "nc" and min(len(bs), len(hs)) > 1:
            row["spread"] = [bench_report.mean_sd(bs),
                             bench_report.mean_sd(hs)]
        # A layout-sensitive row's too: whether the project's code got
        # dearer is for the reader to see, as it is not red.
        if (c == "red" or "sensitive" in other.get(name, {})) \
                and metric == "ir" and dumps:
            w = attribution(dumps, name, own)
            if w:
                row["why"] = w
        out.append(row)
    report = {"version": bench_report.VERSION, "head_sha": head["commit"],
              "mode": "head-to-head", "env": head["env"],
              "base_sha": base["commit"],
              "threshold": {m: cfg["threshold"][m] for m in WATCH},
              "rows": out}
    if lost:
        report["unmeasured"] = lost
    if dropped:
        report["machine"] = machine
    if categories:
        report["categories"] = list(categories)
        # A category's own time threshold, which its rows' lines show.
        own = {c: {m: v for m, v in cfg["category"][c].items()
                   if m in WATCH}
               for c in categories if c in cfg["category"]}
        own = {c: p for c, p in own.items() if p}
        if own:
            report["threshold"]["category"] = own
    if watch:
        report["threshold"]["hot"] = {m: cfg["hot"][m] for m in WATCH
                                      if m in cfg["hot"]}
    # Without the dumps (a run that kept none), nothing to say of them.
    if watch and dumps:
        # A case's instructions threshold: its category's or the hot one,
        # the stricter, as its own row's.
        report["watched"] = watched(dumps, watch, renames, lambda case: (
            strictest(cfg["category"].get(category.get(case), {}),
                      cfg["hot"])["ir"]))
    return report


def by_layout(name: str, layouts: list, renames: dict) -> list:
    """[base, head] instructions per call of \\p name on each of
    \\p layouts, [(head, base)] records; [] if a layout lacks it."""
    out = []
    for head, base in layouts:
        sides = [by_key(rec, renames).get((name, "ir"))
                 for rec in (base, head)]
        if not all(sides) or 0 in sides[0] + sides[1]:
            return []
        out.append([median(x) for x in sides])
    return out


def layout_rule(pairs: list, t: float) -> tuple:
    """(class, sensitive) of a row of [base, head] per layout
    (docs/benchmarks.md, layout-sensitive rows): by the median change
    when the changes agree within the larger of \\p t and half of it."""
    d = sorted(pct(b, h) for b, h in pairs)
    m = median(d)
    if d[-1] - d[0] > max(t, abs(m) / 2):
        return "neutral", True
    return ("red" if m > t else "green" if m < -t else "neutral"), False


def strictest(*profiles) -> dict:
    """Per metric, the lowest threshold of \\p profiles: the stricter."""
    out = {}
    for p in profiles:
        for m, v in p.items():
            out[m] = min(v, out.get(m, v))
    return out


def watched(dumps, watch, renames: dict, t) -> list:
    """Per watched function and case: inclusive and self instructions per
    call, base and head, from the kept dumps; red beyond \\p t(case) %. A
    name matches every overload; the inclusive cost is the largest of the
    functions it matches (the outermost, where overloads call each other),
    the self cost their sum. A side without the case's dump is not
    measured (nc); a head whose dump has no such function, "info"."""
    cache, out, seen = {}, [], set()

    def cost(side, case, symbol):
        """[inclusive, self]; [] if the dump has no such function, None
        without the dump."""
        if (side, case) not in cache:
            try:
                cache[side, case] = costs(Path(dumps, side,
                                               bench_record.dump_file(case)))
            except (OSError, ValueError, IndexError):
                cache[side, case] = None
        if not cache[side, case]:
            return None
        own, incl, ops = cache[side, case]
        keys = [k for k in incl if k[1] == symbol
                or (k[1] or "").startswith(symbol + "(")]
        if not keys:
            return []
        return [round(max(incl[k] for k in keys) / ops, 1),
                round(sum(own[k] for k in keys) / ops, 1)]
    for e in watch:
        for case in (renames.get(c, c) for c in e["cases"]):
            for symbol in e["symbols"]:
                if (symbol, case) in seen:
                    continue
                seen.add((symbol, case))
                b, h = (cost(s, case, symbol) for s in ("base", "head"))
                c = "nc"
                if b and h and b[0]:
                    d, most = pct(b[0], h[0]), t(case)
                    c = ("red" if d > most else
                         "green" if d < -most else "neutral")
                elif h == []:
                    c = "info"
                out.append({"symbol": symbol, "case": case,
                            "base": b or None, "head": h or None,
                            "class": c})
    # An error case may not call it; no case at all, it is inlined.
    for symbol in sorted({w["symbol"] for w in out}):
        ws = [w for w in out if w["symbol"] == symbol]
        if not any(w["head"] for w in ws) and \
                any(w["class"] == "info" for w in ws):
            print(f"::warning title=benchmark-compare::{symbol} is in no "
                  "case's dump: inlined, or misspelt? Watch its caller "
                  "(docs/benchmarks.md)")
    return out


def accepted_rows(repo: str, token: str, pr: int) -> dict:
    """(name, metric) -> the amount the CI users accepted it at on pull
    request \\p pr, from the hidden block of the bot's status comment;
    none, with a warning, if it cannot be read."""
    try:
        c = status_comment.find(GitHub(repo, token), pr)
        data = status_comment.load(c.get("body") or "") if c else None
    except (OSError, ValueError) as e:
        print("::warning title=benchmark-compare::accepted rows not read "
              f"({type(e).__name__})")
        return {}
    return {(n, m): a for n, m, a in status_comment.accepted(data)}


# ---- attribution -----------------------------------------------------------

CG_NAME = re.compile(r"^\((\d+)\)(?: (.*))?$")


def costs(path: Path, calls=None) -> tuple:
    """((object, function) -> self Ir, -> inclusive Ir, ops) of a kept
    dump. A cost line's first event is its function's own, or, after a
    calls= line, the call's, which only the inclusive cost adds (a call of
    the function itself excepted). Each dump in the file has its own name
    compression. A dict \\p calls gets function -> times called."""
    cost, incl, ops = defaultdict(int), defaultdict(int), 1
    names, ob, fn, npos = {"ob": {}, "fn": {}}, None, None, 1
    after_calls, callee = False, None
    with gzip.open(path, "rt", errors="replace") as fh:
        for line in fh:
            c = line[:1]
            if c.isdigit() or c in "+-*":
                parts = line.split()
                if len(parts) > npos:
                    if not after_calls:
                        cost[ob, fn] += int(parts[npos])
                    if not after_calls or callee != fn:
                        incl[ob, fn] += int(parts[npos])
                after_calls = False
            elif line.startswith("desc: Ops: "):
                ops = max(1, int(line.split()[2]))
            elif line.startswith("positions:"):
                npos = len(line.split()) - 1
            elif line.startswith("# callgrind format"):
                names, ob, fn = {"ob": {}, "fn": {}}, None, None
            elif "=" in line:
                k, v = line.rstrip("\n").split("=", 1)
                kind = {"ob": "ob", "cob": "ob", "fn": "fn",
                        "cfn": "fn"}.get(k)
                if kind:
                    m = CG_NAME.match(v)
                    if m and m.group(2) is not None:
                        names[kind][m.group(1)] = m.group(2)
                    v = names[kind].get(m.group(1), "?") if m else v
                if k == "ob":
                    ob = v
                elif k == "fn":
                    fn = v
                elif k == "cfn":
                    callee = v
                elif k == "calls":
                    after_calls = True
                    if calls is not None:
                        calls[callee] = calls.get(callee, 0) + int(
                            v.split()[0])
    return cost, incl, ops


def origin(ob: str, fn: str, own: list) -> str:
    """Whose code \\p fn of object \\p ob is: in the project's own library,
    clang's and LLVM's by its namespace."""
    lib = os.path.basename(ob or "")
    if lib.startswith(("libc.so", "ld-linux")):
        return "libc"
    if lib.startswith("libstdc++"):
        return "libstdc++"
    if any(lib.startswith(o) for o in own):
        # clang and LLVM linked or instantiated into it.
        return ("clang/LLVM" if re.match(r"(clang|llvm)::", short(fn))
                else "own")
    return "other"


# An operator whose name has angle brackets, which are no template's, or
# parentheses, which are no parameters.
OPERATOR = re.compile(r"\boperator\s*(<=>|<<=?|>>=?|<=?|>=?|->\*?|\(\))")
KEEP = str.maketrans("<>()", "\x01\x02\x03\x04")


def short(fn: str) -> str:
    """A function's qualified name without its return type, parameters,
    template arguments (at any depth), ABI tags and clone suffixes: what a
    comment can show (no angle brackets or parentheses but an
    operator's). All instantiations of a template share it, and a lambda
    has its function's."""
    s = OPERATOR.sub(lambda m: "operator" + m[1].translate(KEEP), fn or "?")
    s = re.sub(r"\[(abi:\w+|clone [^]]*)\]|\(anonymous namespace\)::", "",
               s)
    while (t := re.sub(r"<[^<>]*>", "", s)) != s:
        s = t
    s = re.sub(r"\(.*$|[<>]", "", s).strip()
    s = re.search(r"\S*\boperator\s.*$|\S*$", s)[0]
    return s.translate({1: "<", 2: ">", 3: "(", 4: ")"})[:100]


def attribution(dumps: str, name: str, own: list) -> dict:
    """{"by": origin -> delta Ir/op, "top": [[function, delta]], "calls":
    [[base, head] calls per op of each, or None for the project's own]}
    of \\p name's kept dumps, or {} without them."""
    f = bench_record.dump_file(name)
    calls = ({}, {})
    try:
        (bc, _, bo), (hc, _, ho) = (costs(Path(dumps, s, f), n) for s, n
                                    in zip(("base", "head"), calls))
    except (OSError, ValueError, IndexError) as e:
        print(f"::warning title=benchmark-compare::{name}: no attribution:"
              f" {e}")
        return {}
    by, fns, mine = defaultdict(float), defaultdict(float), set()
    for cost, ops, sign in ((bc, bo, -1), (hc, ho, 1)):
        for (ob, fn), v in cost.items():
            o = origin(ob, fn, own)
            by[o] += sign * v / ops
            fns[short(fn)] += sign * v / ops
            if o == "own":
                mine.add(short(fn))
    per = (defaultdict(float), defaultdict(float))
    for p, c, ops in zip(per, calls, (bo, ho)):
        for fn, n in c.items():
            p[short(fn)] += n / ops
    # A function with no symbol is an address, which names nothing.
    top = sorted(((f, round(d)) for f, d in fns.items()
                  if round(d) and bench_record.NAME.fullmatch(f)
                  and not re.fullmatch(r"0x[0-9a-f]+", f)),
                 key=lambda t: -abs(t[1]))[:bench_report.MAX_TOP]
    return {"by": {k: round(v) for k, v in by.items()},
            "top": [list(t) for t in top],
            "calls": [None if f in mine else [round(p[f], 2) for p in per]
                      for f, _ in top]}


# ---- Markdown --------------------------------------------------------------

def cell_name(name: str) -> str:
    """A name in a table cell: GFM splits cells on | before code spans."""
    return code(name).replace("|", "\\|")


def fmt(metric: str, v) -> str:
    if v is None:
        return "—"
    if metric in ("allocs",):
        return f"{v:.1f}"
    if metric in ("alloc_bytes", "retained_bytes"):
        return f"{v:,.0f} B"
    if metric == "real_time":
        return f"{v:,.0f} ns" if v >= 100 else f"{v:.1f} ns"
    if metric == "peak_rss":
        return f"{v / (1 << 20):,.1f} MiB"
    return f"{v:,.0f}"


def side_cell(metric: str, r: dict, side: int) -> str:
    """A row's base (0) or head (1): mean ± sd with its runs' spread."""
    if "spread" not in r:
        return fmt(metric, r[("base", "head")[side]])
    m, sd = r["spread"][side]
    return f"{fmt(metric, m)} ± {fmt(metric, sd)}"


def shown(metric: str) -> str:
    return bench_report.SHOWN.get(metric) or {
        "alloc_bytes": "allocated bytes per call", "real_time": "time",
        "retained_bytes": "retained bytes per call",
        "peak_rss": "peak RSS"}.get(metric, metric)


def summary_md(report: dict, cfg: dict, note: str) -> str:
    rows = report["rows"]
    names = sorted({r["name"] for r in rows})
    cell = {(r["name"], r["metric"]): r for r in rows}
    metrics = [m for m in ("ir", "allocs", "alloc_bytes", "retained_bytes",
                           "real_time", "peak_rss")
               if any(r["metric"] == m for r in rows)]
    out = [f"## Perf: `{report['head_sha'][:7]}` head-to-head vs "
           f"`{report['base_sha'][:7]}` on `{report['env']}`", "", note, ""]
    t = cfg["threshold"]
    out += [f"Rules: instructions 🔴/🟢 beyond ±{t['ir']:g}% with "
            "disjoint sample ranges; allocations beyond ±0.5 per call, "
            "disjoint; .text size beyond ±4096 B. Time and peak RSS "
            "are never 🔴/🟢 and never fail the check: ⚠ when the mean "
            f"moved by more than {t['real_time']:g}% (time) or "
            f"{t['peak_rss']:g}% (peak RSS) and the runs do not overlap; "
            "base and head are mean ± sd over the runs."
            + ("" if "watched" not in report else
               f" Hot rows (🔥): instructions beyond ±{cfg['hot']['ir']:g}%, "
               "any further allocation per call 🔴, time ⚠ beyond "
               f"{cfg['hot']['real_time']:g}%, retained bytes ⚠ when they "
               "grow.")
            + "".join(f" {code(c)} instead: " + ", ".join(
                f"{shown(m)} beyond {v:g}{UNIT[m]}" for m, v in p.items())
                + "." for c, p in cfg["category"].items()
                if c in report.get("categories", [])),
            "Gating metrics: "
            + (", ".join(shown(m) for m in cfg["gate"])
               + " (a row of one that the head lost is 🔴)" if cfg["gate"]
               else "none (report only: the check never fails)")
            + f". See [reading the Perf line]({bench_report.DOCS}"
            "#reading-the-perf-line).", ""]

    def worst(n):
        rs = [cell[n, m] for m in metrics if (n, m) in cell]
        order = {"red": 0, "look": 1, "green": 2, "nc": 3, "neutral": 4,
                 "info": 5}
        return (min(order[r["class"]] for r in rs),
                -max(bench_report.rise(r) for r in rs), n)
    names = sorted((n for n in names if any((n, m) in cell
                                            for m in metrics)), key=worst)
    hdr = ["", "name"]
    for m in metrics:
        hdr += [f"{shown(m)} base", "head", "Δ"]
    out += [f"<details><summary>Every row ({len(names)} names)</summary>",
            "", "| " + " | ".join(hdr) + " |",
            "|" + "---|" * len(hdr)]
    for n in names:
        rs = [cell.get((n, m)) for m in metrics]
        marks = "".join(sorted({MARK[r["class"]] for r in rs if r
                                and r["class"] in ("red", "green",
                                                   "look")}))
        line = [marks or ("n/c" if any(r and r["class"] == "nc"
                                       for r in rs) else "⚪"),
                cell_name(n) + (" 🔥" if any(r and r.get("hot")
                                             for r in rs) else "")]
        for m, r in zip(metrics, rs):
            if not r:
                line += ["—", "—", ""]
                continue
            d = (f"{r['head'] - r['base']:+,.0f} B"
                 if m in ("alloc_bytes", "retained_bytes")
                 and r["base"] is not None and r["head"] is not None
                 else bench_report.delta(r))
            line += [side_cell(m, r, 0), side_cell(m, r, 1),
                     (d + " " + MARK[r["class"]]).strip()]
        out.append("| " + " | ".join(line) + " |")
    out += ["", "</details>", ""]
    if "watched" in report:
        out += ["<details><summary>Watched functions "
                f"({len(report['watched'])})</summary>", "",
                *(f"- {w}" for w in bench_report.watched_lines(report, code)),
                "", "</details>", ""]
    return "\n".join(out)


def layout_records(path) -> list:
    """[(head, base)] of benchmark-measure --layouts' directory, by
    seed; a seed without both sides is left out."""
    if not path:
        return []
    out = []
    for h in sorted(Path(path).glob("head-*.json")):
        b = h.with_name("base-" + h.name[len("head-"):])
        if b.exists():
            out.append((bench_record.load(h), bench_record.load(b)))
    return out


def layout_tests(report: dict, tests: dict, renames: dict) -> str:
    """The tests of \\p report's red instructions rows, ':'-separated;
    \\p tests names the base's rows."""
    red = {r["name"] for r in report["rows"]
           if r["metric"] == "ir" and r["class"] == "red"
           and r["head"] is not None}
    return ":".join(t for t, rs in sorted(tests.items())
                    if red & {renames.get(x, x) for x in rs})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--head", required=True)
    ap.add_argument("--base", required=True)
    ap.add_argument("--thresholds", default="")
    ap.add_argument("--renames", default="")
    ap.add_argument("--report", default="report.json")
    ap.add_argument("--summary", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--dumps", default="")
    ap.add_argument("--watch", default="")
    ap.add_argument("--pull-request", type=int, default=0)
    ap.add_argument("--layout-tests", default="")
    ap.add_argument("--layouts", default="")
    ap.add_argument("--skipped", default="",
                    choices=["", *bench_report.SKIPPED])
    a = ap.parse_args(argv)
    cfg = settings(a.thresholds)
    renames = bench_record.renames(a.renames)
    watch, categories = watch_file(a.watch)
    try:
        head = bench_record.load(a.head)
        accepted = accepted_rows(
            os.environ["GITHUB_REPOSITORY"], os.environ.get(
                "GITHUB_TOKEN", ""), a.pull_request) \
            if a.pull_request else {}
        base = bench_record.load(a.base)
        report = head_to_head(head, base, cfg, renames, a.dumps, accepted,
                              watch, categories, layout_records(a.layouts))
    except (OSError, ValueError) as e:
        print(f"::error title=benchmark-compare::no comparison: {e}")
        return 1
    if a.layout_tests:
        Path(a.layout_tests).write_text(
            layout_tests(report, watch_tests(a.watch), renames))
        return 0
    skipped = a.skipped or ("base-failed" if head["results"]
                            and not base["results"] else "")
    if skipped:
        report.update(skipped=skipped, rows=[])
        report.pop("watched", None)
        report.pop("machine", None)
    for m in report.get("unmeasured", []):
        print(f"::warning title=benchmark-compare::the base recorded no "
              f"{m}: not measured" + (", and not gated" if m in cfg["gate"]
                                      else ""), flush=True)
    bench_report.check(report, report["head_sha"])
    Path(a.report).write_text(json.dumps(report, indent=1) + "\n")
    _, text, folds = bench_report.note(
        report, a.run_url or "…", code,
        repo=os.environ.get("GITHUB_REPOSITORY", ""))
    line = f"- **Perf:** {text}"
    if a.note:
        Path(a.note).write_text(line + "\n")
    md = summary_md(report, cfg, "\n".join([line] + [
        f"  <details><summary>{s}</summary>\n\n"
        + "".join(f"  - {t}\n" for t in ls) + "\n  </details>"
        for s, ls in folds]))
    for path in filter(None, (a.summary,
                              os.environ.get("GITHUB_STEP_SUMMARY"))):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(md)
    reds = [r for r in report["rows"]
            if r["class"] == "red" and bench_report.new(r)]
    gated = [r for r in reds if r["metric"] in cfg["gate"]]
    gho = os.environ.get("GITHUB_OUTPUT")
    if gho:
        with open(gho, "a") as fh:
            fh.write(f"regressions={len(reds)}\n")
    print(line)
    if gated:
        print(f"::error title=benchmark-compare::{len(gated)} new red rows "
              "of a gating metric, e.g. " + ", ".join(
                  f"{r['name']} {r['metric']} {bench_report.delta(r)}"
                  for r in gated[:3]), flush=True)
    return 1 if gated else 0


if __name__ == "__main__":
    sys.exit(main())
