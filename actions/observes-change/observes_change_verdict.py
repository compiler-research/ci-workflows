#!/usr/bin/env python3
"""Combine what every platform reported into one verdict.

A test counts as observing the change if it failed at baseline on any row,
since a defect can be invisible everywhere but under valgrind. The check
fails only for a touched test that ran somewhere, failed nowhere, and whose
pre-change form passes with the change too. A row that skipped it (an unmet
REQUIRES:, a GTEST_SKIP, a pytest skip or xfail) reports no evidence; so does
a row that could not build it without the change, or one where it fails with
the change as well. A test no row ran leaves the question open rather than
answered in the negative; and one whose pre-change form fails is an edit this
change forced, which belongs with it.

How many rows saw it is reported rather than collapsed: failing everywhere
is an ordinary regression test, while failing on exactly one is either the
most valuable kind of test in the suite or a flake, and a pass/fail bit
cannot tell a reviewer which.

The per-platform matrix is also written out. Accumulated across changes, a
test that is never the only one to fail is a candidate for merging -- a
claim about defects caught rather than lines executed.
"""

import argparse
import json
import os
import sys
import textwrap
from pathlib import Path


def load(vdir):
    out = []
    for p in sorted(Path(vdir).rglob("*.json")):
        try:
            out.append(json.loads(p.read_text()))
        except (json.JSONDecodeError, OSError):
            print(f"skipping unreadable verdict {p}", file=sys.stderr)
    return out


# A job that ended so has sent no verdict, whatever its steps were.
UNFINISHED = ("failure", "cancelled", "timed_out")


def run_jobs():
    """(name, conclusion, step names) of every job of this run, latest
    attempt; None if the API cannot say. It is only used to name rows that
    did not report."""
    env = os.environ
    token, repo, run_id = (env.get("GH_TOKEN"), env.get("GITHUB_REPOSITORY"),
                           env.get("GITHUB_RUN_ID"))
    if not (token and repo and run_id):
        return None
    try:
        from observes_change import api_get
        data = json.loads(api_get(f"repos/{repo}/actions/runs/{run_id}/"
                                  "jobs?filter=latest&per_page=100", token))
        return [(j["name"], j.get("conclusion"),
                 [st["name"] for st in j.get("steps") or []])
                for j in data["jobs"]]
    except Exception as e:  # noqa: BLE001 -- only a note depends on it
        print(f"could not list the run's jobs: {type(e).__name__}: {e}",
              file=sys.stderr)
        return None


def unfinished(jobs):
    """The jobs that ended without succeeding."""
    return sorted(n for n, c, _ in jobs or [] if c in UNFINISHED)


def unreported(jobs, platforms):
    """The rows that ended without succeeding and sent no verdict.

    A row is a job with every step the rows that reported have in common
    -- the observes steps among them -- whether or not they ran: a job
    lists the steps a failure skipped. Other jobs of the run, and rows of
    a run in which none reported, cannot be told apart this way.
    """
    rows = [set(st) for n, _, st in jobs or [] if n in platforms]
    if not rows:
        return []
    shared = set.intersection(*rows)
    return sorted(n for n, c, st in jobs
                  if c in UNFINISHED and n not in platforms
                  and shared <= set(st))


def main(vdir, out, touched=None, jobs=None):
    """touched: the tests the pull request touches, as the rows would find
    them; None when this job has no checkout to find them in. jobs: what
    run_jobs returns."""
    # A row that measured nothing reports nothing, or a verdict that says
    # so; a pull request that touches no tests leaves none at all.
    applicable = [v for v in load(vdir) if v.get("applicable")]
    missing = unreported(jobs, {v["platform"] for v in applicable})
    if not applicable and touched:
        # Not the same as nothing to decide: every row that would have
        # measured stopped before its baseline pass, or never started.
        label = os.environ.get("LABEL") or "no-baseline-check"
        print(f"::error::{len(touched)} touched test(s), but no platform "
              f"reported a baseline pass. Fix the rows and re-run them, or "
              f"label the pull request {label} if it has no baseline.")
        print("\n".join(f"  {t}" for t in touched))
        if unfinished(jobs):
            print(f"\nJobs that did not succeed: "
                  f"{', '.join(unfinished(jobs))}")
        return 1
    if not applicable:
        print("No touched tests on any platform -- nothing to decide.")
        return 0

    total = len(applicable)
    # test -> [(platform, kind)] where it failed at baseline, and
    # test -> [platform] for the rows that ran it at all.
    seen, ran, adapts, every, regated = {}, {}, {}, set(), set()
    # Why the rows that did not run a test did not: a test only some row
    # could not build is a new API, one that fails either way is a setup
    # that cannot tell.
    unbuilt, both = set(), set()
    # test -> [platform] for the rows that left it to a row that had
    # already seen it fail.
    spared = {}
    # test -> (file, line) of an edit that touches only its comments or
    # layout: a hint for a test that turns out blind, never a verdict.
    comments = {}
    for v in applicable:
        for name, r in v["tests"].items():
            every.add(name)
            extra = r.get("extra") or {}
            if extra.get("edits") == "comments":
                comments[name] = (r.get("file", name),
                                  extra.get("edited_line", r.get("line", 1)))
            if r.get("observed_elsewhere"):
                spared.setdefault(name, []).append(v["platform"])
                continue
            # A row that skipped the test learned nothing about it.
            if not r["ran"]:
                if r.get("kind") == "UNBUILT":
                    unbuilt.add(name)
                elif r.get("fails_with_change"):
                    both.add(name)
                continue
            ran.setdefault(name, []).append(v["platform"])
            if r.get("regated"):
                regated.add(name)
            if not r.get("passed"):
                seen.setdefault(name, []).append((v["platform"], r.get("kind")))
            elif r.get("adapts"):
                adapts.setdefault(name, []).append(v["platform"])

    rows, narrow, blind, unrun, forced, moved = [], [], [], [], [], []
    nobuild, nobase = [], []
    for name in sorted(every):
        where = seen.get(name, [])
        # Judge each test against the rows that ran it, not the rows that
        # reported: 5/5 among those that ran it is not 5/20 of the matrix.
        n, m, k = len(where), len(ran.get(name, [])), len(adapts.get(name, []))
        if m == 0 and name in unbuilt:
            rows.append((name, f"does not build at baseline on any of the "
                               f"{total}"))
            nobuild.append(name)
        elif m == 0 and name in both:
            rows.append((name, "fails with the change as well wherever "
                               "it ran"))
            nobase.append(name)
        elif m == 0:
            rows.append((name, f"not run on any of the {total}"))
            unrun.append(name)
        elif n == 0 and k:
            rows.append((name, f"adapts to the change on {k}/{m}"))
            forced.append(name)
        elif n == 0 and name in regated:
            rows.append((name, f"gating edited, passes at baseline on {m}"))
            moved.append(name)
        elif n == 0:
            rows.append((name, f"passes at baseline on all {m}"))
            blind.append(name)
        else:
            rows.append((name, f"observes the change on {n}/{m}"))
            # One row out of many is the interesting end of the range.
            if n == 1 and m > 1:
                narrow.append((name, where[0]))

    # What needs a reviewer's eye, in the text report and the job summary
    # alike: a heading, the tests, and for the text report why they are
    # listed.
    # The rows that left a test to the one that had seen it fail, whatever
    # the verdict on it.
    rows = [(name, s + (f" (+{len(spared[name])} not rechecked)"
                        if name in spared else ""))
            for name, s in rows]

    sections = [
        ("Evidence from a single platform",
         [f"{n} -- only {p} ({k})" for n, (p, k) in narrow],
         "One row and no other is what a defect confined to that row's "
         "configuration looks like: a sanitizer or valgrind row, but "
         "equally the only row with a given toolkit, compiler or "
         "standard-library version. It is also what a flake looks like. "
         "Which one this is depends on whether that row is singular in a "
         "way the change is about."),
        ("Gating edited, so the baseline pass proves nothing", moved,
         "This change edits where these run rather than what they assert, "
         "so the baseline pass measures the new gating against the old "
         "sources and is not evidence either way."),
        ("Adaptations the change forced", forced,
         "These cannot fail without the change, but their pre-change form "
         "fails with it -- edits the change forced, which belong with it. "
         "Whether each adaptation is the right one is a reviewer's call; "
         "that it is not an unrelated edit is not."),
        ("Do not build without the change", nobuild,
         "No platform could run these against the baseline. That is what a "
         "test of a new API looks like. It is not evidence that the test "
         "pins the new behavior, only that it needs the new interface."),
        ("Fail with the change as well", nobase,
         "These fail with the change as well as without it on every "
         "platform that ran them, so the failure at baseline says nothing "
         "about the change. Either the test is broken on those rows, or it "
         "runs here in an environment its own harness does not give it."),
        ("Not run by any platform reporting here", unrun,
         "What they require -- a REQUIRES: feature, a skip condition -- is "
         "absent from every row that reports here. Either a row that has "
         "it should run this check, or the change needs a test the matrix "
         "can execute."),
        ("No platform saw these fail with the change reverted", blind,
         "So they cannot be its regression test. Either the shape they use "
         "does not reach the changed code, or they pin behavior this change "
         "does not affect -- in which case they belong in their own "
         "commit."),
        ("Of these, only comments or layout changed",
         [f"{n} -- {comments[n][0]}:{comments[n][1]}" for n in blind
          if n in comments],
         "Their code is as it was: the change edits only a comment or the "
         "layout at that line. Move that edit out of the change, or label "
         "the pull request " + (os.environ.get("LABEL") or
                                "no-baseline-check") +
         " if it is all that fails this check."),
    ]
    sections = [s for s in sections if s[1]]

    # Said wherever the verdict is read, so that whoever doubts a row that
    # was spared knows how to ask it after all.
    notes = []
    if missing:
        notes.append(f"No verdict from {len(missing)} job(s) that did not "
                     f"succeed: {', '.join(missing)}.")
    nspared = sum(map(len, spared.values()))
    if nspared:
        label = os.environ.get("FULL_LABEL") or "full-baseline"
        notes.append(f"{nspared} check(s) skipped as already observed "
                     f"elsewhere; add the `{label}` label and re-run all "
                     f"jobs to re-check on every platform.")

    width = max(len(r[0]) for r in rows)
    lines = [f"Baseline pass reported by {total} platform(s), "
             f"{len(every)} touched test(s).", *notes, ""]
    lines += [f"  {n:<{width + 2}}{s}" for n, s in rows]
    for heading, items, why in sections:
        lines += ["", f"{heading}:", ""] + [f"  {i}" for i in items]
        lines += [""] + textwrap.wrap(why, 76)
    print("\n".join(lines))
    for n in blind:
        if n in comments:
            f, line = comments[n]
            print(f"::notice file={f},line={line}::Only a comment or the "
                  f"layout of this test changes here, so it cannot observe "
                  f"the change.")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        title = "Tests do not observe the change" if blind else \
                "Tests observe the change"
        md = [f"### {title}", ""] + [f"{n}\n" for n in notes]
        md += ["| test | baseline |", "| --- | --- |"]
        md += [f"| `{n}` | {s} |" for n, s in rows]
        for heading, items, _ in sections:
            md += ["", f"**{heading}**", ""] + [f"- `{i}`" for i in items]
        with open(summary, "a") as f:
            f.write("\n".join(md) + "\n")

    record = {
        "schema": 1,
        "pull_request": os.environ.get("PR_NUMBER"),
        "head_sha": os.environ.get("HEAD_SHA"),
        "base_sha": next((v.get("base_sha") for v in applicable
                          if v.get("base_sha")), None),
        "platforms": sorted(v["platform"] for v in applicable),
        "tests": {
            name: {
                "observed_on": sorted(p for p, _ in seen.get(name, [])),
                "kinds": sorted({k for _, k in seen.get(name, []) if k}),
                "observed": len(seen.get(name, [])),
                "ran_on": sorted(ran.get(name, [])),
                "adapts_on": sorted(adapts.get(name, [])),
                "not_rechecked_on": sorted(spared.get(name, [])),
                "of": len(ran.get(name, [])),
            }
            for name in sorted(every)
        },
        "blind": blind,
        "comments_only": [n for n in blind if n in comments],
        "unrun": unrun,
        "unbuilt": nobuild,
        "fails_with_change": nobase,
        "forced": forced,
        "single_platform": [n for n, _ in narrow],
        "unreported_jobs": missing,
        "verdict": "blind" if blind else "observed",
    }
    Path(out).write_text(json.dumps(record, indent=2))
    print(f"\nWrote {out}")
    return 1 if blind else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("verdict_dir")
    ap.add_argument("--out", default="observes-change-summary.json")
    ap.add_argument("--touched", metavar="FILE",
                    help="the tests the pull request touches, one a line, "
                         "as observes_change.py --list prints them")
    a = ap.parse_args()
    touched = (Path(a.touched).read_text().split() if a.touched else None)
    sys.exit(main(a.verdict_dir, a.out, touched, run_jobs()))
