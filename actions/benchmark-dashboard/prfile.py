"""A pull request's file on the results branch, pr/<n>/<sha>.json, version
1 (docs/benchmarks.md, "History dashboard"): its one definition. The
writer (benchmark-publish's pr mode) stores only what check() returns;
site/app.js loadPr() makes the same checks again on what it fetches,
as the branch is data the page does not trust. Stdlib only."""

import math
import re

VERSION = 1
SHA = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[A-Za-z0-9_ :+<>(),.&*~=!'-]{1,120}")
METRICS = ("ir", "allocs")
MAX_ROWS, MAX_NEW, MAX_TITLE, MAX_ENV = 5000, 50, 200, 40


class Invalid(ValueError):
    """A file whose identity does not check out; its message says why."""


def pair(v) -> bool:
    return (isinstance(v, list) and len(v) == 2 and all(
        isinstance(x, (int, float)) and not isinstance(x, bool)
        and math.isfinite(x) and x >= 0 for x in v))


def text(v, n) -> str:
    return "".join(c for c in v if c.isprintable())[:n] \
        if isinstance(v, str) else ""


def check(data, known=None) -> dict:
    """\\p data cleaned: its identity (version, number, SHAs) must hold,
    else Invalid; a row, name or field that does not is left out. Rows
    must be on \\p known (main's row list), or before the first night
    merely names."""
    if not (isinstance(data, dict) and data.get("version") == VERSION
            and isinstance(data.get("pr"), int)
            and not isinstance(data["pr"], bool) and data["pr"] > 0
            and isinstance(data.get("sha"), str)
            and SHA.fullmatch(data["sha"])):
        raise Invalid("not a pull request file of version 1")
    ok = (lambda n: n in known) if known is not None else NAME.fullmatch
    rows, given = {}, data.get("rows")
    for name, m in list((given if isinstance(given, dict) else {})
                        .items())[:MAX_ROWS]:
        if (isinstance(name, str) and ok(name) and isinstance(m, dict)
                and pair(m.get("ir"))
                and ("allocs" not in m or pair(m["allocs"]))):
            rows[name] = {k: m[k] for k in METRICS if k in m}
    names = lambda v, f: [x for x in v if isinstance(x, str) and f(x)] \
        if isinstance(v, list) else []  # noqa: E731
    run = data.get("run")
    return {
        "version": VERSION, "pr": data["pr"], "sha": data["sha"],
        **{k: data[k] for k in ("merge_sha", "base_sha")
           if isinstance(data.get(k), str) and SHA.fullmatch(data[k])},
        "title": text(data.get("title"), MAX_TITLE),
        "env_claimed": text(data.get("env_claimed"), MAX_ENV),
        "env_expected": text(data.get("env_expected"), MAX_ENV),
        "date": text(data.get("date"), 17),
        **({"run": run} if isinstance(run, str) and re.fullmatch(
            r"https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+", run)
           else {}),
        **({"text_size": data["text_size"]} if pair(data.get("text_size"))
           else {}),
        "rows": rows,
        "accepted": names(data.get("accepted"), lambda n: n in rows),
        "new_rows": names(data.get("new_rows"), NAME.fullmatch)[:MAX_NEW],
    }
