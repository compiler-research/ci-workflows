#!/usr/bin/env python3
"""Writes the data of the history dashboard into a results branch's docs/.

  dashboard.py --root DIR [--out DIR] [--env LABEL] [--watch F] [--window N]

For the nightly publish job (docs/benchmarks.md, "History dashboard"),
after it appended its records and before it commits: it reads
ROOT/records/<env>/*.json, the run records of one label, and writes OUT
(ROOT/docs): the data that the page (site/, served once from
ci-workflows' Pages) reads, data/history.json and per metric
data/<metric>.json and data/<metric>/<YYYY-MM>.json, and summary.svg and
class-<class>.svg (each with a -dark twin) for a README. It runs no
consumer code; a record that does not check out is skipped with a
warning.

--watch is the repository's bench-watch.json (its categories are the
classes; its cases are the hot rows), checked as benchmark-compare checks
it. --env defaults to the label of the newest record of main.
"""

import argparse
import json
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "benchmark-lib"),
                str(HERE.parent / "benchmark-compare")]
import bench_record  # noqa: E402
import compare  # noqa: E402
import history  # noqa: E402
import svg  # noqa: E402



def records(root: Path, env: str, today: date, cache=None) -> tuple:
    """The records of label \\p env under \\p root that check out, have a
    real date not after \\p today + 1 and are recent enough to be drawn,
    and the label (by default the newest main record's). One that does
    not is skipped with a warning naming it: records are kept for good,
    so one bad record must not break every later night. \\p cache, the
    record of each path under \\p root, carries what was read to the next
    call, in this checkout or another: a record is never changed once
    written."""
    cache = {} if cache is None else cache
    first = (today - timedelta(days=history.MAX_NIGHTS + 31)).isoformat()
    got = []
    for p in sorted((root / "records").glob(f"{env or '*'}/*.json")):
        if p.name[:10] < first and p.name[:4].isdigit():
            continue  # <day>-<commit>: older than any night drawn
        key = p.relative_to(root)  # the same in another checkout
        if key not in cache:
            try:
                rec = bench_record.load(p)
                when = history.stamp(rec).date()
                if when > today + timedelta(days=1):
                    raise ValueError(f"dated {rec['date']}, in the future")
                cache[key] = rec
            except (OSError, ValueError) as e:
                print(f"::warning title=benchmark-dashboard::{key}: {e}")
                cache[key] = None
        if cache[key]:
            got.append(cache[key])
    if not env:
        mains = [r for r in got if not history.role(r)]
        env = max(mains, key=history.stamp)["env"] if mains else ""
    return [r for r in got if r["env"] == env], env


def build(root: Path, out: Path, env="", watch="", window=history.WINDOW,
          today=None, cache=None) -> dict:
    """Writes \\p out; returns history.json's content."""
    recs, env = records(root, env, today or date.today(), cache)
    cases, cats = compare.watch_file(watch)
    classes = {r: c for c, rows in cats.items() for r in rows}
    h = history.nights_of(recs)
    hot = {c for e in cases for c in e["cases"]}
    h["hot"] = [n for n in h["rows"] if n in hot]
    out.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(out / "data", ignore_errors=True)
    for old in out.glob("*.svg"):
        old.unlink()
    (out / "data").mkdir()
    meta = {"version": 1, "env": env, "window": window, "rows": h["rows"], "nights": h["nights"],
            "classes": [], "cls": [],
            "hot": [h["rows"].index(n) for n in h["hot"]], "metrics": {}}
    for m in history.METRICS:
        a = history.analyse(h, m, classes, window)
        if a is None:
            continue
        meta["classes"], meta["cls"] = a["classes"], a["cls"]
        meta["metrics"][m] = {"T": a["T"], "unit": a["unit"],
                              "chunks": chunks(h, a, out / "data" / m)}
        write(out / "data" / f"{m}.json", {k: v for k, v in a.items() if k
                                           not in ("classes", "cls", "base",
                                                   "band")})
        if m == "ir":
            files = svg.files(a["classes"])
            for theme, sfx in (("auto", ""), ("dark", "-dark")):
                (out / f"summary{sfx}.svg").write_text(
                    svg.summary(h, a, env, theme), encoding="utf-8")
                for ci, f in enumerate(files):
                    (out / f"{f}{sfx}.svg").write_text(
                        svg.class_chart(h, a, ci, theme), encoding="utf-8")
    write(out / "data" / "history.json", meta)
    return meta


def chunks(h: dict, a: dict, d: Path) -> list:
    """A metric's per-night values, baselines and bands, one file a month
    (data/<metric>/<YYYY-MM>.json), each row list of the rows it has: a
    month that is over is written the same every night, so the branch
    grows by a night's data, not by the whole history."""
    d.mkdir()
    rows, vals, months = h["rows"], h["values"][a["metric"]], {}
    for i in a["ok"]:
        months.setdefault(h["nights"][i]["date"][:7], []).append(i)
    for month, idx in months.items():
        have = [r for r in range(len(rows))
                if any(vals[i]["main"][r] is not None for i in idx)]

        def pick(xs):
            return None if xs is None else [xs[r] for r in have]
        write(d / f"{month}.json", {
            "dates": [h["nights"][i]["date"] for i in idx],
            "rows": [rows[r] for r in have],
            "main": [pick(vals[i]["main"]) for i in idx],
            "rebuild": [pick(vals[i]["rebuild"]) for i in idx],
            "base": [pick(a["base"][i]) for i in idx],
            "band": [pick(a["band"][i]) for i in idx]})
    return sorted(months)


def write(path: Path, data):
    path.write_text(json.dumps(data, separators=(",", ":")) + "\n",
                    encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--env", default="")
    ap.add_argument("--watch", default="")
    ap.add_argument("--window", type=int, default=history.WINDOW)
    a = ap.parse_args(argv)
    meta = build(a.root, a.out or a.root / "docs", a.env, a.watch, a.window)
    print(f"{meta['env'] or 'no records'}: {len(meta['nights'])} nights, "
          f"{len(meta['rows'])} rows, {sorted(meta['metrics'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
