"""The dashboard's data files, version 1, as the page reads them from a
project's benchmark-results branch: data/history.json, data/<metric>.json
and data/<metric>/<YYYY-MM>.json (docs/benchmarks.md, "History
dashboard"). The page is served for many projects, so it trusts none of
them: site/app.js checkHistory(), checkMetric() and checkMonth() make the
checks below again on load. dashboard.py's own output must pass them
(test_dashboard.py), and their tests are these rules' definition.
Stdlib only."""

import math
import re

VERSION = 1
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
MONTH = re.compile(r"\d{4}-\d{2}")
HEX40 = re.compile(r"[0-9a-f]{40}")
ROW = re.compile(r"[\x21-\x7e][\x20-\x7e]{0,199}")
METRICS = ("ir", "allocs", "real_time")
STATUS = ("steady", "slower", "faster", "red", "nb", "na", "unmarked")
UNITS = ("%", "abs")


class Bad(ValueError):
    """A file that does not hold; the page draws nothing of it."""


def need(cond, what):
    if not cond:
        raise Bad(what)


def num(x) -> bool:
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x))


def num_n(x) -> bool:
    return x is None or num(x)


def idx(x, n) -> bool:
    return isinstance(x, int) and not isinstance(x, bool) and 0 <= x < n


def arr(x, n=None) -> bool:
    return isinstance(x, list) and (n is None or len(x) == n)


def text(x, n=300) -> bool:
    return (isinstance(x, str) and len(x) <= n
            and not re.search(r"[\x00-\x1f\x7f]", x))


def check_history(h) -> dict:
    need(isinstance(h, dict), "history.json is no object")
    need(h.get("version") == VERSION and not isinstance(h["version"], bool),
         f"data version {h.get('version')!r}; the page reads version 1")
    need(text(h.get("env"), 40) and idx(h.get("window"), 1001)
         and h["window"] > 0, "env or window")
    rows, nights = h.get("rows"), h.get("nights")
    need(arr(rows) and len(rows) <= 10000 and all(
        isinstance(r, str) and ROW.fullmatch(r) for r in rows), "rows")
    need(arr(nights) and len(nights) <= 400 and all(
        isinstance(x, dict) and isinstance(x.get("date"), str)
        and DATE.fullmatch(x["date"]) and (
            x.get("status") == "missed" or x.get("status") == "ok"
            and isinstance(x.get("commit"), str)
            and HEX40.fullmatch(x["commit"]) and text(x.get("seg")))
        for x in nights), "nights")
    classes, cls = h.get("classes"), h.get("cls")
    need(arr(classes) and len(classes) <= 9
         and all(text(c, 40) for c in classes) and arr(cls, len(rows))
         and all(idx(c, len(classes) or 1) for c in cls), "classes")
    need(arr(h.get("hot")) and isinstance(h.get("metrics"), dict),
         "hot or metrics")
    h["hot"] = [r for r in h["hot"] if idx(r, len(rows))]
    h["metrics"] = {m: x for m, x in h["metrics"].items()
                    if m in METRICS and isinstance(x, dict)
                    and num(x.get("T")) and x.get("unit") in UNITS
                    and arr(x.get("chunks")) and len(x["chunks"]) <= 14
                    and all(isinstance(c, str) and MONTH.fullmatch(c)
                            for c in x["chunks"])}
    return h


def check_metric(a, h, m) -> dict:
    n, R, classes = len(h["nights"]), len(h["rows"]), h["classes"]

    def night(x):
        return idx(x, n)
    need(isinstance(a, dict) and a.get("metric") == m and num(a.get("T"))
         and a.get("unit") in UNITS and isinstance(a.get("gates"), bool),
         f"{m}: identity")
    need(arr(a.get("ok")) and a["ok"] and all(
        night(i) and h["nights"][i]["status"] == "ok" for i in a["ok"])
        and arr(a.get("refw")) and a["refw"] and all(map(night, a["refw"])),
        f"{m}: nights")
    need(arr(a.get("ref"), R) and all(map(num_n, a["ref"]))
         and arr(a.get("rownoise"), R) and all(map(num, a["rownoise"])),
         f"{m}: per row")
    need(isinstance(a.get("line"), dict) and all(
        arr(a["line"].get(c), n) and all(map(num_n, a["line"][c]))
        for c in classes) and all(
        arr(a.get(k), n) and all(map(num_n, a[k]))
        for k in ("cnoise", "refmove")), f"{m}: per night")
    need(arr(a.get("moved")) and all(
        arr(x, 2) and night(x[0]) and x[1] in (1, -1)
        and not isinstance(x[1], bool) for x in a["moved"]), f"{m}: moved")
    need(arr(a.get("events")) and all(
        arr(e, 2) and night(e[0]) and arr(e[1]) and all(
            arr(x, 2) and idx(x[0], R) and num_n(x[1]) for x in e[1])
        for e in a["events"]), f"{m}: events")
    need(arr(a.get("red"), R) and all(
        arr(rs) and all(arr(x, 2) and night(x[0]) and night(x[1])
                        for x in rs) for rs in a["red"]), f"{m}: red")

    def drift(x):
        return arr(x, 2) and num_n(x[0]) and isinstance(x[1], bool)
    need(isinstance(a.get("drift"), dict)
         and all(drift(a["drift"].get(c)) for c in classes)
         and arr(a.get("rdrift"), R) and all(map(drift, a["rdrift"])),
         f"{m}: drift")
    need(arr(a.get("steps")) and all(
        isinstance(x, dict) and night(x.get("k")) and text(x.get("from"))
        and text(x.get("to")) and isinstance(x.get("st"), dict)
        and all(c in classes and num_n(v) for c, v in x["st"].items())
        for x in a["steps"]), f"{m}: steps")
    need(arr(a.get("status"), R) and all(x in STATUS for x in a["status"]),
         f"{m}: status")
    return a


def check_month(c, name, R) -> dict:
    need(isinstance(c, dict) and arr(c.get("dates"))
         and len(c["dates"]) <= 31 and arr(c.get("rows")), f"{name}: month")
    L, w = len(c["dates"]), len(c["rows"])
    need(all(isinstance(d, str) and DATE.fullmatch(d) and d.startswith(name)
             for d in c["dates"])
         and len(c["rows"]) <= R + 10000
         and all(isinstance(r, str) and ROW.fullmatch(r) for r in c["rows"])
         and all(arr(c.get(k), L) and all(
             x is None or arr(x, w) and all(map(num_n, x)) for x in c[k])
             for k in ("main", "rebuild", "base", "band")), f"{name}: month")
    return c
