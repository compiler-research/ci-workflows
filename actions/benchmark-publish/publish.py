#!/usr/bin/env python3
"""Appends run records to the results branch.

  publish.py --mode nightly --records DIR --remote URL --branch B
             --env-label L --commit SHA --event E --ref REF
             --default-ref REF [--watch FILE]

For a publish job only (docs/benchmarks.md, Nightly): it runs no
consumer code. A mode makes the files to add from its input, and
refuses an event it is not for; the append is the modes' own.

nightly: the records of the measurement job's artifact, on schedule, or
on workflow_dispatch of the default branch: head.json and base.json,
regular files, and watch/, whose bench-watch.json action.yml passes as
--watch, nothing else. Both are checked before anything is
written: schema 1, the run's commit and environment label, at most
MAX_BYTES and MAX_RESULTS results. A record whose machine is not known to
be exclusive (bench_record.machine()) loses its time and RSS rows, as a
pull request's comparison does; one of no results (a side that did not
build) is left out. Each goes to
records/<env>/<day>-<commit>[-<role>].json, the day of the run's
earliest record, a path made of checked fields only; one that is there
already is kept, so a run is written once and publishing it again
changes nothing.

Writers are serialised by the push: fetch, append, commit, push, and on
a rejected push start again from the fetched branch, at most ATTEMPTS
times; any other push failure fails. The branch is never created and
never force-pushed: until a maintainer creates it, nothing is written.
"""

import argparse
import datetime
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "benchmark-lib"))
import bench_record  # noqa: E402

ATTEMPTS = 5
GIT_TIMEOUT = 300
NAMES = ("base.json", "head.json")
MAX_BYTES, MAX_RESULTS = 4 << 20, 5000
# Control characters and lone surrogates, which schema 1 lets through
# in provenance and every later reader of the branch would trip on.
BAD_TEXT = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")


def checked_date(rec: dict, now: datetime.datetime):
    """Raises Invalid unless the date is a real one, at most a day ahead."""
    try:
        when = datetime.datetime.strptime(rec["date"], "%Y-%m-%dT%H:%MZ")
    except ValueError:
        raise bench_record.Invalid(f"date {rec['date']} is no date")
    if when.replace(tzinfo=datetime.timezone.utc) > \
            now + datetime.timedelta(days=1):
        raise bench_record.Invalid(f"date {rec['date']} is in the future")


def warn(msg: str):
    print(f"::warning title=benchmark-publish::{msg}", flush=True)


def git(d, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(d), "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True, text=True, check=check, timeout=GIT_TIMEOUT,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))


def nightly(a) -> dict:
    """{path on the branch: text} of the night's records; raises Invalid
    if any is wrong, so that a night is stored whole or not at all."""
    # Why: only the default branch's history is published (RFC 6.4); a
    # schedule runs on the default branch only, and its event names no
    # repository to compare the ref with.
    if not (a.event == "schedule" or a.event == "workflow_dispatch"
            and a.ref == a.default_ref):
        warn(f"not on {a.event} of {a.ref}: nothing published")
        return {}
    # watch/ holds the watch file, which action.yml passes as --watch.
    paths = sorted(p for p in Path(a.records).iterdir() if p.name != "watch")
    # Why: the artifact is the measuring job's, which runs the
    # repository's code; its names reach the log.
    if any(p.name not in NAMES or p.is_symlink() or not p.is_file()
           for p in paths):
        raise bench_record.Invalid(f"files other than {' and '.join(NAMES)}")
    recs = []
    for p in paths:
        if p.stat().st_size > MAX_BYTES:
            raise bench_record.Invalid(f"{p.name}: over {MAX_BYTES} bytes")
        recs.append((p, bench_record.load(p)))
    # One day for the run's records, which can be collected either side
    # of midnight.
    day = min((r["date"] for _, r in recs), default="")[:10]
    out = {}
    for p, rec in recs:
        if len(rec["results"]) > MAX_RESULTS:
            raise bench_record.Invalid(f"{p.name}: over {MAX_RESULTS} results")
        if (rec["commit"], rec["env"]) != (a.commit, a.env_label):
            raise bench_record.Invalid(
                f"{p.name}: a record of {rec['commit'][:12]} on "
                f"{rec['env']}, not of this run")
        checked_date(rec, datetime.datetime.now(datetime.timezone.utc))
        if any(BAD_TEXT.search(k + v)
               for k, v in rec.get("provenance", {}).items()):
            raise bench_record.Invalid(f"{p.name}: control characters")
        if bench_record.machine(rec) != "exclusive" and any(
                r["metric"] in bench_record.LOADED for r in rec["results"]):
            warn(f"{p.name}: the machine is not known to be ours: no time "
                 "or RSS rows")
            rec = dict(rec, results=[r for r in rec["results"] if r["metric"]
                                     not in bench_record.LOADED])
        if not rec["results"]:
            warn(f"{p.name}: no results, left out")
            continue
        role = rec.get("provenance", {}).get("role")
        name = (f"records/{rec['env']}/{day}-{rec['commit']}"
                f"{'-' + role if role else ''}.json")
        if name in out:
            raise bench_record.Invalid(f"two records for {name}")
        out[name] = bench_record.dump(rec)
    return out


MODES = {"nightly": nightly}


def attempt(files: dict, a, d: Path) -> str:
    """One fetch-append-push: 'pushed', 'nothing new', 'no branch' or
    'rejected'."""
    git(d, "init", "-q")
    git(d, "remote", "add", "origin", a.remote)
    # Absent (exit 2) is the maintainer's choice; any other failure is
    # not absence.
    got = git(d, "ls-remote", "--exit-code", "origin",
              f"refs/heads/{a.branch}", check=False)
    if got.returncode == 2:
        return "no branch"
    if got.returncode != 0:
        raise SystemExit(f"error: cannot read {a.branch}: "
                         f"{got.stderr.strip()}")
    git(d, "fetch", "-q", "--depth=1", "origin", a.branch)
    git(d, "checkout", "-q", "-B", a.branch, "FETCH_HEAD")
    new = []
    for name, text in files.items():
        target = d / name
        if target.exists():
            if target.read_text() != text:
                warn(f"{name}: the branch has another record of that night; "
                     "it is kept")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git(d, "add", name)
        new.append(name)
    if not new:
        return "nothing new"
    # The dashboard's data from every record, in the same commit; a
    # night's records are kept even if their data cannot be made.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                               / "benchmark-dashboard"))
        import dashboard
        dashboard.build(d, d / "docs", env=a.env_label, watch=a.watch,
                        cache=a.read)
        git(d, "add", "-A", "docs")
    except (Exception, SystemExit) as e:
        warn(f"the dashboard was not rebuilt: {e}")
    git(d, "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-q", "-m", "Add benchmark records",
        "-m", "\n".join(new))
    got = git(d, "push", "-q", "origin", f"HEAD:refs/heads/{a.branch}",
              check=False)
    if got.returncode == 0:
        return "pushed"
    # Why: only another writer's push is worth a retry; a token without
    # write access, or a ruleset's refusal, fails the job.
    if "[rejected]" in got.stderr or "fetch first" in got.stderr:
        return "rejected"
    raise SystemExit(f"error: cannot push {a.branch}: {got.stderr.strip()}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=sorted(MODES))
    for opt in ("--records", "--remote", "--branch", "--env-label",
                "--commit", "--event", "--ref", "--default-ref"):
        ap.add_argument(opt, required=True)
    ap.add_argument("--watch", default="")
    a = ap.parse_args(argv)
    if a.watch and not Path(a.watch).is_file():
        a.watch = ""
    a.read = {}  # the records the dashboard read, for the next attempt
    files = MODES[a.mode](a)
    if not files:
        return 0
    for i in range(ATTEMPTS):
        with tempfile.TemporaryDirectory() as d:
            got = attempt(files, a, Path(d))
        print(f"{a.commit[:12]}: {got}")
        if got == "no branch":
            warn(f"no {a.branch} branch: nothing published "
                 "(docs/benchmarks.md, Nightly)")
        if got != "rejected":
            return 0
        if i + 1 < ATTEMPTS:
            time.sleep(2 * (i + 1))
    print(f"::error title=benchmark-publish::the records of {a.commit} on "
          f"{a.env_label} not pushed after {ATTEMPTS} attempts")
    return 1


if __name__ == "__main__":
    sys.exit(main())
