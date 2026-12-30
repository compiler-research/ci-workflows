#!/usr/bin/env python3
"""What a pull request's changed functions cost, base against head.

For each function a hunk of the pull request's diff is in (git's hunk
header names it), every row whose kept callgrind dumps (benchmark-measure's
keep-dumps: base/ and head/) have it on both sides gives its inclusive
instructions per call of the row, base and head. Of the rows that moved
by at least max(20, 10% of the larger side), the one that moved most is
the function's annotation on its changed lines: a warning when it got
dearer, a notice when cheaper.
"""

import gzip
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare  # noqa: E402
from gh_rest import escape  # noqa: E402

MIN_IR, MIN_PCT = 20, 10
# -U0's hunk header: the head's first line and count, and git's function.
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)")
# The name a function's header line declares: the first word before a
# "(", once template arguments are dropped, that is no decltype.
NAMED = re.compile(r"(?<![\w:~])(?!decltype\b)([A-Za-z_][\w:~]*)\s*\(")
TEMPLATE = re.compile(r"<[^<>]*(<[^<>]*>[^<>]*)*>")
TRIGGER = "desc: Trigger: Client Request: "


def changed(diff: str) -> list:
    """[[path, first, last, name]] per path and function that git names in
    the hunk headers of \\p diff (-U0): the head's lines from the first
    hunk's to the last's. A hunk git names no function for is left out."""
    got, path = {}, None
    for s in diff.split("\n"):
        if s.startswith("+++ "):
            path = s[6:].rstrip("\t") if s.startswith("+++ b/") else None
        elif s.startswith("@@ ") and path:
            m = HUNK.match(s)
            name = m and NAMED.search(TEMPLATE.sub("", m[5]))
            if name:
                first = max(int(m[3]), 1)
                last = first + max(int(m[4] or 1), 1) - 1
                got.setdefault((path, name[1]),
                               [path, first, last, name[1]])[2] = last
    return list(got.values())


def row_name(path: Path) -> str:
    with gzip.open(path, "rt", errors="replace") as fh:
        for s in fh:
            if s.startswith(TRIGGER):
                return s[len(TRIGGER):].strip()
    return path.name


def moved(dumps: str, names: list) -> dict:
    """name -> [[row, base, head, calls base, calls head]] for each row
    whose dumps have a function of that name on both sides: its inclusive
    instructions per call of the row, and how often a call of the row
    calls it. As for watched functions, a name matches every overload,
    and the inclusive cost is the largest (the outermost). A dump that
    does not read is no row."""
    out = {n: [] for n in names}
    for hp in sorted(Path(dumps, "head").glob("*.cg.gz")) if names else ():
        try:
            sides = []
            for p in (Path(dumps, "base", hp.name), hp):
                calls, by = {}, {}
                _, incl, ops = compare.costs(p, calls)
                # Qualified name without parameters, template arguments,
                # return type and anonymous namespaces, by its last part.
                for k in incl:
                    q = compare.short((k[1] or "").replace(
                        "(anonymous namespace)::", "")).split(" ")[-1]
                    by.setdefault(q.rsplit("::", 1)[-1], []).append((q, k))
                sides.append((incl, ops, calls, by))
            row = row_name(hp)
        except (OSError, EOFError, ValueError, IndexError):
            continue
        for n in names:
            got = []
            for incl, ops, calls, by in sides:
                keys = [k for q, k in by.get(n.rsplit("::", 1)[-1], ())
                        if q == n or q.endswith("::" + n)]
                k = max(keys, key=incl.get, default=None)
                got.append(k and (incl[k] / ops, calls.get(k[1], 0) / ops))
            if all(got) and got[0][0]:
                (b, cb), (h, ch) = got
                out[n].append([row, b, h, cb, ch])
    return out


def verdict(rows: list):
    """(the row that moved most, of those beyond max(MIN_IR, MIN_PCT%),
    how many others moved the same way, the other way), or None."""
    big = [r for r in rows
           if abs(r[2] - r[1]) >= max(MIN_IR, MIN_PCT / 100 * max(r[1:3]))]
    if not big:
        return None
    top = max(big, key=lambda r: abs(r[2] - r[1]))
    same = sum((r[2] - r[1]) * (top[2] - top[1]) > 0 for r in big) - 1
    return top, same, len(big) - 1 - same


def command(path: str, first: int, last: int, name: str, v) -> str:
    """\\p name's annotation: a warning if it got dearer, else a notice."""
    (row, b, h, cb, ch), same, other = v
    d = h - b
    calls = (f" ({round(ch)} calls of it)" if round(cb) == round(ch) > 1
             else "" if round(cb) == round(ch)
             else f" (called {cb:.4g} -> {ch:.4g} times)")
    more = ", ".join(f"{n} {w}" for n, w in ((same, "more the same way"),
                                             (other, "the other way")) if n)
    title = f"{name}: {d:+.0f} Ir/call ({100 * d / b:+.0f}%)"
    msg = (f"row {row}: {name} and what it calls, {b:.0f} -> {h:.0f} "
           f"instructions per call of the row{calls}"
           + (f"; rows moved beyond the threshold: {more}" if more else "")
           + ".")
    return (f"::{'warning' if d > 0 else 'notice'} file={escape(path, True)},"
            f"line={first},endLine={last},title={escape(title, True)}::"
            f"{escape(msg)}")
