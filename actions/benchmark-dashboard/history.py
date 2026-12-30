"""The nightly history of one environment label, and what RFC-schema-v1
section 5.2 reads from it (docs/benchmarks.md, "History dashboard").

nights_of() turns the run records on the results branch into nights; it
is the one place that knows the records' layout. analyse() applies the
rules; the page (site/app.js) and the README charts (svg.py) only draw
what it computed. Stdlib only.

Per metric and row, as section 5.2 has it: the baseline is the median of
the last N nights of the segment, the band max(T, 5 sigma) plus the
largest rebuild noise of those nights; a row outside its band two nights
running, slower, is red from the first of them, and stays red while it
stays outside. The reference build's row (the median of its cases'
deltas) is classified the same way; on a night it is red, a row's red
in the same direction is "machine moved" instead. Drift is the current
window's median against the reference window (the N nights ending 50
ago in the segment, or its first N), beyond T_drift; it never gates.
Time is history only (section 5.3): no red, no status. A change of
llvm-recipe or cxx starts a segment.
"""

import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "benchmark-lib"),
                str(HERE.parent / "benchmark-compare")]
import bench_record  # noqa: E402
from compare import ALLOC_STEP, DEFAULT_T  # noqa: E402

# Metric -> (unit, T): benchmark-compare's thresholds, so that the history
# and the pull request gate read a row alike. Allocations per call are
# integers that can start at 0: their deltas are absolute, not percent.
METRICS = {"ir": ("%", DEFAULT_T["ir"]), "allocs": ("abs", ALLOC_STEP),
           "real_time": ("%", DEFAULT_T["real_time"])}
WINDOW = 20
REF_AGO = 50  # the drift reference ends this many nights back
MAX_NIGHTS = 365
NONE = "other"  # the class of a row in no category


def med(xs):
    xs = [x for x in xs if x is not None]
    return bench_record.median(xs) if xs else None


def mad_sigma(xs):
    m = med(xs)
    return 1.4826 * med([abs(x - m) for x in xs])


def delta(v, b, unit):
    """v against b: percent, or for "abs" the difference."""
    if v is None or b is None:
        return None
    if unit == "abs":
        return v - b
    return 100 * (v / b - 1) if v > 0 and b > 0 else None


def sig(v, n=6):
    return None if v is None else float(f"{v:.{n}g}")


def role(rec) -> str:
    """'' for main's own record."""
    return rec.get("provenance", {}).get("role", "")


def printable(s) -> str:
    """No control characters or lone surrogates: an SVG is XML."""
    return "".join(c for c in str(s) if c.isprintable())


def segment(rec) -> str:
    prov = rec.get("provenance", {})
    seg = printable(prov.get("llvm-recipe", "?"))
    return f"{seg} · {printable(prov['cxx'])}" if prov.get("cxx") else seg


def stamp(rec) -> datetime:
    """The record's date; raises ValueError for one that is no date."""
    return datetime.strptime(rec["date"], "%Y-%m-%dT%H:%MZ")


def value(rec, metric) -> dict:
    """name -> the median of its samples."""
    return {r["name"]: bench_record.median(bench_record.samples(r))
            for r in rec["results"] if r["metric"] == metric}


def nights_of(recs: list, metrics=METRICS) -> dict:
    """The adapter: one label's checked records (with real dates) -> one
    night per UTC date, from the first day of the month MAX_NIGHTS before
    the last main record to that record (a date without one is missed).
    A night is main's newest record of that date (no role), the rebuild
    of its commit nearest in time and that date's reference build. Its
    rows are those of the newest main record."""
    newest = lambda rs: max(rs, key=stamp)  # noqa: E731
    days, rebuilds = {}, {}
    for rec in recs:
        days.setdefault(rec["date"][:10], {}).setdefault(role(rec), []) \
            .append(rec)
        if role(rec) == "rebuild":
            rebuilds.setdefault(rec["commit"], []).append(rec)
    mains = sorted(d for d, by in days.items() if "" in by)
    hist = {"rows": [], "nights": [], "values": {m: [] for m in metrics},
            "unit": {m: u for m, (u, _) in metrics.items()},
            "threshold": {m: t for m, (_, t) in metrics.items()}}
    if not mains:
        return hist
    last = newest(days[mains[-1]][""])
    hist["rows"] = rows = sorted({r["name"] for r in last["results"]
                                  if r["metric"] in metrics})
    end = date.fromisoformat(mains[-1])
    # Whole months, so that a month's data stays the same once it is over.
    start = max(date.fromisoformat(mains[0]),
                (end - timedelta(days=MAX_NIGHTS)).replace(day=1))
    for day in (start + timedelta(days=k)
                for k in range((end - start).days + 1)):
        by = days.get(day.isoformat(), {})
        if "" not in by:
            hist["nights"].append({"date": day.isoformat(),
                                   "status": "missed"})
            for m in metrics:
                hist["values"][m].append(None)
            continue
        main = newest(by[""])
        # A night with no new commit measures yesterday's again: its own
        # rebuild is the one nearest in time.
        reb = min(rebuilds.get(main["commit"], []), default=None,
                  key=lambda r: abs(stamp(r) - stamp(main)))
        ref = by.get("reference")
        hist["nights"].append({"date": day.isoformat(),
                               "commit": main["commit"],
                               "seg": segment(main), "status": "ok"})
        for m in metrics:
            got = value(main, m)
            again = value(reb, m) if reb else {}
            hist["values"][m].append({
                "main": [sig(got.get(n)) for n in rows],
                "rebuild": [sig(again.get(n)) for n in rows] if reb else None,
                "reference": value(newest(ref), m) if ref else {},
            } if got else None)
    return hist


def rolling(idx, seg, get, noise, N, T, unit):
    """One series' baseline and band at each night of \\p idx (ok nights)
    with N earlier nights in its segment, and its delta when outside."""
    base, band, out = {}, {}, {}
    for k, i in enumerate(idx):
        prev = [j for j in idx[:k] if seg[j] == seg[i]][-N:]
        out[i] = 0.0
        h = [v for v in map(get, prev) if v is not None]
        b = med(h)
        if len(prev) < N or not h or (unit == "%" and not b):
            continue  # no baseline yet in this segment
        s = mad_sigma(h)
        nz = max((x for x in map(noise, prev) if x is not None), default=0.0)
        base[i] = b
        band[i] = max(T, 5 * (100 * s / b if unit == "%" else s)) + nz
        dv = delta(get(i), b, unit)
        if dv is not None and abs(dv) > band[i]:
            out[i] = dv
    return base, band, out


def reds(idx, out, sign):
    """[onset, last]: runs of nights outside in direction \\p sign, two
    nights or more."""
    runs, k = [], 0
    while k < len(idx):
        n = k
        while n < len(idx) and out[idx[n]] * sign > 0:
            n += 1
        if n - k >= 2:
            runs.append([idx[k], idx[n - 1]])
        k = max(n, k + 1)
    return runs


def analyse(hist: dict, metric: str, classes: dict, window=WINDOW):
    """Everything the page and the charts show for \\p metric, as JSON:
    per-night lists are indexed by night, per-row lists by row. \\p classes
    maps a row to its class."""
    N, T, unit = window, hist["threshold"][metric], hist["unit"][metric]
    nights, vals, rows = hist["nights"], hist["values"][metric], hist["rows"]
    gates = bench_record.METRICS[metric]
    R, n = range(len(rows)), len(nights)
    ok = [i for i, v in enumerate(vals) if v]
    if not ok:
        return None
    seg = [x.get("seg") for x in nights]
    in_cur = [i for i in ok if seg[i] == seg[ok[-1]]]
    end = len(in_cur) - REF_AGO
    refw = in_cur[max(0, end - N):end] if end > 0 else in_cur[:N]
    main = {i: vals[i]["main"] for i in ok}
    reb = {i: vals[i]["rebuild"] or [None] * len(rows) for i in ok}
    ref = [med(main[i][r] for i in refw) for r in R]
    pct = {i: [delta(main[i][r], ref[r], unit) for r in R] for i in ok}
    rpct = {i: [delta(reb[i][r], ref[r], unit) for r in R] for i in ok}
    noise = {i: [abs(d) if (d := delta(main[i][r], reb[i][r], unit))
                 is not None else None for r in R] for i in ok}
    cls = [classes.get(name, NONE) for name in rows]
    names = list(dict.fromkeys(c for c in [*classes.values(), NONE]
                               if c in cls))
    members = {c: [r for r in R if cls[r] == c] for c in names}
    line = {c: {i: med(pct[i][r] for r in members[c]) for i in ok}
            for c in names}
    cnoise = {}
    for i in ok:
        d = [abs(line[c][i] - x) for c in names
             if line[c][i] is not None
             and (x := med(rpct[i][r] for r in members[c])) is not None]
        cnoise[i] = max(d) if d else None
    # The reference row: the median of its cases' deltas against their
    # baselines, outside when beyond the median of their bands.
    rix = [i for i in ok if vals[i]["reference"]]
    cases = sorted({c for i in rix for c in vals[i]["reference"]})
    per = [rolling(rix, seg, lambda i, c=c: vals[i]["reference"].get(c),
                   lambda i: None, N, T, unit) for c in cases]
    refout, refmove = {}, {}
    for i in rix:
        ds = [delta(vals[i]["reference"].get(c), p[0][i], unit)
              for c, p in zip(cases, per) if i in p[0]]
        bs = [p[1][i] for p in per if i in p[1]]
        refmove[i] = med(ds)
        refout[i] = (refmove[i] if refmove[i] is not None and bs
                     and abs(refmove[i]) > med(bs) else 0.0)
    moved = {i: s for s in (1, -1) for a, b in reds(rix, refout, s)
             for i in rix if a <= i <= b}
    base, band, red, events = {}, {}, [], {}
    for r in R:
        b, w, out = rolling(ok, seg, lambda i: main[i][r],
                            lambda i: noise[i][r], N, T, unit)
        for i in b:
            base.setdefault(i, [None] * len(rows))[r] = b[i]
            band.setdefault(i, [None] * len(rows))[r] = w[i]
        # Red: slower, outside two nights running. A night the reference
        # build was red slower too is machine moved: not counted.
        for i in out:
            if moved.get(i) == 1 and out[i] > 0:
                out[i] = 0.0
        red.append(reds(ok, out, 1) if gates else [])
        for j, _ in red[-1]:
            events.setdefault(j, []).append([r, sig(out[j], 4)])
    cur = in_cur[-N:]

    def drift(xs, ys):
        xs, ys = [x for x in xs if x is not None], [y for y in ys
                                                    if y is not None]
        if not xs or not ys:
            return [None, False]
        dv = med(xs) - med(ys)
        t = max(T, 3 * 1.2533 * mad_sigma(xs) * math.sqrt(2 / N))
        return [sig(dv, 4), abs(dv) > t]
    steps = []
    for p, k in zip(ok, ok[1:]):
        if seg[k] != seg[p]:
            before = [i for i in ok if i <= p][-N:]
            after = [i for i in ok if i >= k][:N]
            st = {c: (med(line[c][i] for i in after),
                      med(line[c][i] for i in before)) for c in names}
            steps.append({"k": k, "from": seg[p], "to": seg[k], "st": {
                c: None if None in v else sig(v[0] - v[1], 4)
                for c, v in st.items()}})
    rownoise = [max((noise[i][r] for i in cur if noise[i][r] is not None),
                    default=0.0) for r in R]
    per_night = lambda d, f=lambda v: v: [  # noqa: E731
        f(d[i]) if i in d and d[i] is not None else None for i in range(n)]
    r3 = lambda xs: [None if x is None else round(x, 3) for x in xs]  # noqa
    a = {"metric": metric, "T": T, "unit": unit, "gates": gates, "ok": ok,
         "refw": refw, "ref": [sig(x) for x in ref], "classes": names,
         "cls": [names.index(c) for c in cls],
         "line": {c: per_night(line[c], lambda v: sig(v, 4)) for c in names},
         "cnoise": per_night(cnoise, lambda v: sig(v, 4)),
         "refmove": per_night(refmove, lambda v: sig(v, 4)),
         "moved": sorted([i, s] for i, s in moved.items()),
         "base": per_night(base, lambda xs: [sig(x) for x in xs]),
         "band": per_night(band, r3),
         "events": sorted([j, sorted(e, key=lambda x: -abs(x[1] or 0))]
                          for j, e in events.items()),
         "red": red,
         "drift": {c: drift([line[c][i] for i in cur],
                            [line[c][i] for i in refw]) for c in names},
         "rdrift": [drift([pct[i][r] for i in cur], [pct[i][r] for i in refw])
                    for r in R],
         "steps": steps, "rownoise": r3(rownoise)}
    a["status"] = [status(a, main[ok[-1]][r], r, ok[-1]) for r in R]
    return a


def status(a: dict, v, r: int, i: int) -> str:
    """Row \\p r's verdict at night \\p i, \\p v its value there, against
    its band: steady, slower or faster (outside, not red), red, nb (no
    baseline yet), na (no value) or unmarked (time). site/app.js
    rowStatus() makes the same comparisons for a pinned night."""
    if not a["gates"]:
        return "unmarked"
    b, w = (a["base"][i] or [None] * (r + 1))[r], \
        (a["band"][i] or [None] * (r + 1))[r]
    if v is None:
        return "na"
    if b is None:
        return "nb"
    if any(j <= i <= e for j, e in a["red"][r]):
        return "red"
    d = delta(v, b, a["unit"])
    if d is None or abs(d) <= w:
        return "steady"
    return "slower" if d > 0 else "faster"
