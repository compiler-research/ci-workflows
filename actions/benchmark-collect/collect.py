#!/usr/bin/env python3
"""Merges run records of one commit and label into one run record.

  collect.py --inputs GLOB [--inputs GLOB]... --env-label L
             [--provenance JSON] --commit SHA --out FILE

Pure: no network, no token. A file that is not a run record, or is
malformed, is skipped with a warning; so is a result whose name and
metric another input already gave, or a run record of another commit or
environment label. The merged record's provenance is --provenance's, not
the inputs'. Other input formats (Google Benchmark JSON) come with the
consumers that write them.
"""

import argparse
import glob
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmark-lib"))
import bench_record  # noqa: E402


def warn(msg: str):
    print(f"::warning title=benchmark-collect::{msg}", flush=True)


def read(path: str, commit: str, env: str) -> dict:
    """The record of one input file."""
    with open(path, "rb") as fh:
        data = bench_record.loads(fh.read())
    rec = bench_record.check(data)
    if rec["commit"] != commit or rec["env"] != env:
        raise bench_record.Invalid(
            f"a record of {rec['commit'][:7]} on {rec['env']}, not "
            f"{commit[:7]} on {env}")
    return rec


def collect(paths, commit: str, env: str, provenance: dict,
            date: str) -> dict:
    results, seen, load = [], set(), None
    for path in paths:
        try:
            got = read(path, commit, env)
        except (OSError, ValueError) as e:
            warn(f"{path}: skipped: {e}")
            continue
        for r in got["results"]:
            key = (r["name"], r["metric"])
            if key in seen:
                warn(f"{path}: {r['name']} {r['metric']}: given twice; "
                     "the first kept")
                continue
            seen.add(key)
            results.append(r)
        load = load or got.get("load")
    rec = {"schema": 1, "commit": commit, "date": date, "env": env,
           "results": results}
    if provenance:
        rec["provenance"] = provenance
    if load and len(load) == 3:
        rec["load"] = [round(float(x), 2) for x in load]
    return bench_record.check(rec)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", action="append", required=True)
    ap.add_argument("--env-label", required=True)
    ap.add_argument("--provenance", default="{}")
    ap.add_argument("--commit", required=True)
    ap.add_argument("--date", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if not bench_record.ENV.fullmatch(a.env_label):
        raise SystemExit(f"error: env-label {a.env_label!r} is malformed")
    paths = sorted({p for g in a.inputs for p in glob.glob(g)})
    rec = collect(paths, a.commit, a.env_label,
                  bench_record.loads(a.provenance),
                  a.date or time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
    Path(a.out).write_text(bench_record.dump(rec))
    print(f"{a.out}: {len(rec['results'])} results from {len(paths)} files")
    gho = os.environ.get("GITHUB_OUTPUT")
    if gho:
        with open(gho, "a") as fh:
            fh.write(f"record={a.out}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
