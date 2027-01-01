"""Run records of schema 1, as the benchmark actions read and write them.

A run record is one commit's measurements on one environment label; see
docs/benchmarks.md and run-record-v1.schema.json, which this module checks
by hand: the actions use the standard library only.
"""

import hashlib
import json
import math
import re

SCHEMA = 1
# Metric -> whether it can gate (head-to-head only); docs/benchmarks.md.
# The RFC's "instructions" (a hardware counter), "cpu_time" and "cycles"
# have no producer in these actions yet: they are in schema 1 so that the
# records of the producer that adds them stay schema 1. retained_bytes,
# the bytes a call keeps, is these actions' own.
METRICS = {
    "ir": True, "instructions": True, "allocs": True, "text_size": True,
    "real_time": False, "cpu_time": False, "cycles": False,
    "alloc_bytes": False, "peak_rss": False, "retained_bytes": False,
}
# The metrics stored as one value, not samples; and those stored either
# way (peak RSS: one value, or one sample per run for its spread).
VALUED = ("text_size",)
EITHER = ("peak_rss",)
MIN_SAMPLES = 3
# callgrind's instruction count ("ir") does not move between runs of one
# binary (the PR 1 study: 368 of 369 rows gave 3 equal samples), so one
# run is enough.
ONE_SAMPLE = ("ir",)
# provenance.role: "reference" marks a reference build's series;
# "rebuild", a second build of a commit whose other build is in the
# series: how far rebuilding moves each row, its rebuild noise. The
# nightly that writes them, and the reading of the noise, come later.
ROLES = ("reference", "rebuild")
# provenance.machine: "exclusive", the job had the machine to itself, or
# "shared", it ran next to other jobs; a record without it, not recorded.
# Time and peak RSS move with the load: they count only from records all
# "exclusive" (machine()).
MACHINES = ("exclusive", "shared")
LOADED = ("real_time", "peak_rss")
SHA = re.compile(r"[0-9a-f]{40}")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z")
# A label is a path part of the results branch, so it starts with no ".";
# "_" is for x86_64, which the RFC's regex left out.
ENV = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
NAME = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,199}")
MAX_PROVENANCE, MAX_VALUE = 8, 120


class Invalid(ValueError):
    """A record that does not check out; its message says why."""


def no_constant(name):
    raise Invalid(f"{name} is not a number JSON allows")


def loads(data):
    """JSON with no NaN or Infinity."""
    return json.loads(data, parse_constant=no_constant)


def finite(x) -> bool:
    try:
        return (isinstance(x, (int, float)) and not isinstance(x, bool)
                and math.isfinite(x) and x >= 0)
    except OverflowError:   # an int beyond any float: 1 and 400 zeros
        return False


def check(rec) -> dict:
    """\\p rec if it is a valid schema-1 record, else raises Invalid."""
    if not isinstance(rec, dict):
        raise Invalid("not an object")
    if rec.get("schema") != SCHEMA:
        raise Invalid(f"schema {rec.get('schema')!r} is not {SCHEMA}")
    known = {"schema", "commit", "date", "env", "provenance", "load",
             "results"}
    if set(rec) - known:
        raise Invalid(f"unknown fields {sorted(set(rec) - known)}")
    for key, pat in (("commit", SHA), ("date", DATE), ("env", ENV)):
        if not (isinstance(rec.get(key), str) and pat.fullmatch(rec[key])):
            raise Invalid(f"{key} {rec.get(key)!r} is malformed")
    prov = rec.get("provenance", {})
    if not (isinstance(prov, dict) and len(prov) <= MAX_PROVENANCE and all(
            isinstance(k, str) and isinstance(v, str) and NAME.fullmatch(k)
            and len(v) <= MAX_VALUE for k, v in prov.items())):
        raise Invalid("provenance is not at most 8 short strings")
    if "role" in prov and prov["role"] not in ROLES:
        raise Invalid(f"role {prov['role']!r} is not one of {ROLES}")
    if "machine" in prov and prov["machine"] not in MACHINES:
        raise Invalid(f"machine {prov['machine']!r} is not one of {MACHINES}")
    if "load" in rec and not (isinstance(rec["load"], list)
                              and len(rec["load"]) == 3
                              and all(map(finite, rec["load"]))):
        raise Invalid("load is not 3 numbers")
    results = rec.get("results")
    if not isinstance(results, list):
        raise Invalid("results is not a list")
    seen = set()
    for r in results:
        if not isinstance(r, dict) or set(r) - {"name", "metric", "samples",
                                                "value"}:
            raise Invalid("a result has unknown fields")
        name, metric = r.get("name"), r.get("metric")
        if not (isinstance(name, str) and NAME.fullmatch(name)):
            raise Invalid(f"name {name!r} is not printable ASCII, 1-200")
        if metric not in METRICS:
            raise Invalid(f"metric {metric!r} is unknown")
        if (name, metric) in seen:
            raise Invalid(f"{name} {metric} appears twice")
        seen.add((name, metric))
        if metric in VALUED or metric in EITHER and "value" in r:
            if "samples" in r or not finite(r.get("value")):
                raise Invalid(f"{name} {metric}: needs one value")
        else:
            s = r.get("samples")
            if "value" in r or not (isinstance(s, list)
                                    and len(s) >= min_samples(metric)
                                    and all(map(finite, s))):
                raise Invalid(f"{name} {metric}: needs at least "
                              f"{min_samples(metric)} samples")
    return rec


def machine(*recs) -> str:
    """The machine state of \\p recs together: "exclusive" if every one's
    is, else "shared" if one's is, else "not recorded"."""
    got = {r.get("provenance", {}).get("machine") for r in recs}
    return ("exclusive" if got == {"exclusive"} else
            "shared" if "shared" in got else "not recorded")


def min_samples(metric: str) -> int:
    return 1 if metric in ONE_SAMPLE else MIN_SAMPLES


def dump_file(name: str) -> str:
    """The file a region's kept callgrind dump has under its side's
    directory (benchmark-measure's keep-dumps): a name is any printable
    ASCII, so a hash of it."""
    return hashlib.sha256(name.encode()).hexdigest()[:20] + ".cg.gz"


def load(path) -> dict:
    with open(path, "rb") as fh:
        return check(loads(fh.read()))


def median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def samples(r: dict) -> list:
    """A result's samples; a valued metric's one value as one sample."""
    return r["samples"] if "samples" in r else [r["value"]]


def renames(path) -> dict:
    """renames.json: {"old": "new"}, one hop. A configuration error raises
    SystemExit: the repository's own settings fail loudly."""
    if not path:
        return {}
    try:
        with open(path, "rb") as fh:
            got = loads(fh.read())
    except FileNotFoundError:
        return {}
    if not (isinstance(got, dict) and all(
            isinstance(k, str) and isinstance(v, str) for k, v in
            got.items())):
        raise SystemExit(f"error: {path}: not an object of names")
    both = set(got) & set(got.values())
    if both:
        raise SystemExit(f"error: {path}: {sorted(both)[0]!r} is both "
                         "renamed and a new name")
    return got


def dump(rec: dict) -> str:
    return json.dumps(check(rec), indent=1, sort_keys=True) + "\n"
