"""The README charts of the nightly history: summary.svg (one line per
class) and class-<slug>.svg (a class's rows), each with a -dark twin for
<picture>; summary.svg alone also follows the reader's colour scheme.
They draw history.analyse()'s output only. Stdlib only.
"""

import math
import re
from html import escape

import history

SHAPES = ["circle", "square", "diamond", "bar"]
# The page's palette (site/style.css), so that the two read alike.
LIGHT = dict(bg="#ffffff", ink="#1f2328", ink2="#59636e", grid="#e7e7e7",
             axis="#c2c2c2", band="#dcdcdc", bad="#d1242f", ok="#1a7f37",
             seg="#8250df", c=["#257de0", "#f47230", "#00a383", "#d99500",
                               "#bf3989", "#6e7781", "#0a3069", "#7d4e00"])
DARK = dict(bg="#0d1117", ink="#e6edf3", ink2="#9198a1", grid="#262c36",
            axis="#3d444d", band="#30363d", bad="#f85149", ok="#3fb950",
            seg="#ab7df8", c=["#338ced", "#e76624", "#00a888", "#d28e05",
                              "#db61a2", "#8b949e", "#79c0ff", "#c69026"])
# The charts show the last 90 nights: a README needs the recent trend, and
# a chart of the whole history would be redrawn, and stored, every night.
SHOWN = 90
STATUS = {"steady": ("✓ within band", "ok"), "nb": ("⚪ no baseline", "t2"),
          "unmarked": ("", "t2"),
          "slower": ("△ slower, not red", "t2"), "faster": ("▼ faster", "ok"),
          "na": ("not comparable", "t2"), "red": ("▲ slower", "bad")}


def files(classes) -> list:
    """class-<slug> per class, distinct even where two names slug alike."""
    out = []
    for c in classes:
        f = "class-" + (re.sub(r"[^a-z0-9]+", "-", c.lower()).strip("-")
                        or "x")
        out.append(f if f not in out else f"{f}-{len(out)}")
    return out


def style(theme):
    def rules(p):
        r = [f".bg{{fill:{p['bg']}}}", f"text{{fill:{p['ink']}}}",
             f".t2{{fill:{p['ink2']}}}", f".grid{{stroke:{p['grid']}}}",
             f".axis{{stroke:{p['axis']}}}", f".band{{fill:{p['band']}}}",
             f".bad{{fill:{p['bad']}}}", f".sbad{{stroke:{p['bad']}}}",
             f".ok{{fill:{p['ok']}}}", f".seg{{stroke:{p['seg']}}}",
             f".tseg{{fill:{p['seg']}}}",
             f".cell{{stroke:{p['axis']};fill:none}}",
             f".hollow{{stroke:{p['ink2']};fill:{p['bg']}}}"]
        for i, c in enumerate(p["c"]):
            r += [f".s{i}{{stroke:{c}}}", f".f{i}{{fill:{c}}}"]
        return "".join(r)
    base = ("text{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',"
            "Helvetica,Arial,sans-serif;font-size:11px}.b{font-weight:600}"
            ".sm{font-size:10px}.lg{font-size:14px}.ln{fill:none;"
            "stroke-width:2;stroke-linejoin:round}.thin{stroke-width:1.5}"
            ".grid,.axis,.seg,.sbad{stroke-width:1}.seg{stroke-dasharray:4 3}")
    if theme == "dark":
        return base + rules(DARK)
    return (base + rules(LIGHT) + "@media (prefers-color-scheme:dark){"
            + rules(DARK) + "}")


def svg(w, h, title, desc, body, theme):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" '
            f'height="{h}" viewBox="0 0 {w} {h}" role="img" '
            f'aria-labelledby="t d"><title id="t">{escape(title)}</title>'
            f'<desc id="d">{escape(history.printable(desc))}</desc><style>{style(theme)}</style>'
            f'<rect class="bg" width="{w}" height="{h}" rx="6"/>'
            f'{"".join(body)}</svg>\n')


def T(x, y, s, cls="", anchor="start"):
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    return (f'<text x="{x:.1f}" y="{y:.1f}" class="{cls}"{a}>'
            f'{escape(history.printable(s))}</text>')


def mark(shape, x, y, cls, r=4):
    if shape == "circle":
        return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" class="{cls}"/>'
    pts = {"square": [(-r, -r), (r, -r), (r, r), (-r, r)],
           "diamond": [(0, -r - 1), (r + 1, 0), (0, r + 1), (-r - 1, 0)],
           "triangle": [(0, -r - 1), (r + 1, r), (-r - 1, r)],
           "bar": [(-r - 1, -r / 2), (r + 1, -r / 2), (r + 1, r / 2),
                   (-r - 1, r / 2)]}[shape]
    p = " ".join(f"{x + a:.1f},{y + b:.1f}" for a, b in pts)
    return f'<polygon points="{p}" class="{cls}"/>'


def runs(idx):
    """Split sorted night indices into runs of consecutive nights."""
    out = []
    for i in idx:
        out[-1].append(i) if out and out[-1][-1] == i - 1 else out.append([i])
    return out


def fp(v):
    return f"{round(v, 1) + 0:+.1f}%"


def summary(h, a, env, theme):
    W, H, X0, X1, Y0, Y1 = 900, 440, 52, 700, 112, 362
    nights, n, Tp = h["nights"], len(h["nights"]), a["T"]
    F = max(0, n - SHOWN)
    ok = [i for i in a["ok"] if i >= F]
    names, line, last = a["classes"], a["line"], a["ok"][-1]
    vals = [line[c][i] for c in names for i in ok if line[c][i] is not None]
    vals += [Tp + 1, -Tp - 2.5]
    lo, hi = math.floor(min(vals)) - 1, math.ceil(max(vals)) + 1
    x = lambda i: X0 + (X1 - X0) * (i - F) / max(1, n - 1 - F)  # noqa
    y = lambda v: Y1 - (Y1 - Y0) * (v - lo) / (hi - lo)  # noqa: E731
    end = nights[-1]
    nz = sorted(a["rownoise"]) or [0]
    cells = [("Last night", f"{end['date']} "
              f"{'✓ ran' if end['status'] == 'ok' else '✗ missed'}"),
             ("Runner", env), ("Segment", nights[last]["seg"]),
             ("Nights", f"{len(a['ok'])}/{n} · {n - len(a['ok'])} missed"),
             ("Rebuild noise / row", f"±{history.med(nz):.1f}% median · "
              f"{sum(v > Tp for v in nz)} > {Tp:g}%"),
             ("Machine moved", f"○ {len(a['moved'])} nights")]
    b = [T(16, 24, "Nightly benchmarks", "b lg"),
         T(176, 24, "instructions per call · median of each class · "
                    f"% vs the reference window · last {SHOWN} nights",
           "t2")]
    cx = 16
    for k, v in cells:
        w = 6.3 * max(len(k), len(v)) + 16
        b += [f'<rect x="{cx}" y="34" width="{w:.0f}" height="36" rx="4" '
              'class="cell"/>', T(cx + 7, 48, k, "t2 sm"),
              T(cx + 7, 63, v, "b sm")]
        cx += w + 6
    rw = a["refw"]
    if rw[-1] >= F:
        r0 = max(rw[0], F)
        b += [f'<rect x="{x(r0):.1f}" y="{Y0 - 6}" '
              f'width="{x(rw[-1]) - x(r0):.1f}" height="{Y1 - Y0 + 6}" '
              'class="band" opacity="0.3"/>',
              T((x(r0) + x(rw[-1])) / 2, Y1 - 6, f"reference window: "
                f"{len(rw)} nights to {nights[rw[-1]]['date']}", "t2 sm",
                "middle")]
    for v in range(lo, hi + 1):
        if v % (1 if hi - lo <= 8 else 2) == 0:
            b += [f'<line x1="{X0}" x2="{X1}" y1="{y(v):.1f}" '
                  f'y2="{y(v):.1f}" class="{"axis" if v == 0 else "grid"}"/>',
                  T(X0 - 6, y(v) + 4, f"{v:+d}%" if v else "0", "t2 sm",
                    "end")]
    b += [f'<line x1="{X0}" x2="{X1}" y1="{y(Tp):.1f}" y2="{y(Tp):.1f}" '
          'class="axis" stroke-dasharray="2 3"/>',
          T(X0 + 4, y(Tp) - 4, f"PR threshold +{Tp:g}%", "t2 sm")]
    cn = a["cnoise"]
    for run in runs([i for i in ok if cn[i] is not None]):
        top = [(x(i), y(max(cn[j] for j in ok if i - len(rw) < j <= i
                            and cn[j] is not None))) for i in run]
        pts = top + [(px, 2 * y(0) - py) for px, py in top[::-1]]
        b.append('<polygon class="band" points="'
                 + " ".join(f"{p:.1f},{q:.1f}" for p, q in pts) + '"/>')
    b += [T(X0 - 6, 96, "runner", "t2 sm", "end"),
          f'<line x1="{X0}" x2="{X1}" y1="92" y2="92" class="grid"/>']
    moved = [i for i, _ in a["moved"] if i >= F]
    miss = [i for i, m in enumerate(nights) if m["status"] != "ok" and i >= F]
    b += [mark("circle", x(i), 92, "hollow", 4) for i in moved]
    b += [T(x(i), 96, "✗", "bad b", "middle") for i in miss]
    if moved:
        b.append(T(x(moved[0]) - 8, 96, "machine moved, reference build "
                   "too: not counted", "t2 sm", "end"))
    if miss:
        b.append(T(x(miss[-1]) + 8, 96, f"{len(miss)} missed", "t2 sm"))
    for st in (st for st in a["steps"] if st["k"] > F):
        k = st["k"]
        big = ", ".join(f"{c} {v:+.1f}%" for c, v in sorted(
            ((c, v) for c, v in st["st"].items() if v is not None),
            key=lambda e: -abs(e[1])) if abs(v) >= 0.5)
        b += [f'<line x1="{x(k - .5):.1f}" x2="{x(k - .5):.1f}" '
              f'y1="{Y0 - 6}" y2="{Y1}" class="seg"/>',
              T(x(k - .5) + 5, Y0 + 6, f"segment: {st['from']} → {st['to']}",
                "tseg b sm"), T(x(k - .5) + 5, Y0 + 19, f"step {big}",
                                "t2 sm")]
    ends = []
    for ci, c in enumerate(names):
        for run in runs([i for i in ok if line[c][i] is not None]):
            p = " ".join(f"{x(i):.1f},{y(line[c][i]):.1f}" for i in run)
            b.append(f'<polyline class="ln s{ci}" points="{p}"/>')
        if line[c][last] is not None:
            ends.append([y(line[c][last]), ci, c])
    ends.sort()
    for k in range(1, len(ends)):  # end labels apart; a drift takes 2 lines
        gap = 26 if a["drift"][ends[k - 1][2]][1] else 13
        ends[k][0] = max(ends[k][0], ends[k - 1][0] + gap)
    for ly, ci, c in ends:
        b += [mark(SHAPES[ci % 4], X1 + 14, ly, f"f{ci}", 3.5),
              T(X1 + 24, ly + 4, f"{c} {fp(line[c][last])}", "b sm")]
        dv, on = a["drift"][c]
        if on:
            b.append(T(X1 + 24, ly + 17, f"{'↗' if dv > 0 else '↘'} drift "
                       f"{dv:+.1f}% vs reference", "b sm"))
    rows, hot = h["rows"], h["hot"]
    for j, evs in ((j, e) for j, e in a["events"] if j >= F):
        lead = [e for e in evs if rows[e[0]] in hot] or evs
        c = names[a["cls"][lead[0][0]]]
        px, ty = x(j), y(lo + 2.2)
        py = y(line[c][j]) if line[c][j] is not None else ty
        rng = (f"{min(e[1] for e in lead):+.0f}…{max(e[1] for e in lead):+.0f}%"
               if len(lead) > 1 else f"{lead[0][1]:+.0f}%")
        fns = sorted({rows[e[0]].removeprefix("E ").split("(")[0]
                      for e in lead})
        b += [f'<line x1="{px:.1f}" x2="{px:.1f}" y1="{py + 6:.1f}" '
              f'y2="{ty - 12:.1f}" class="sbad" stroke-dasharray="2 2"/>',
              mark("triangle", px, py, "bad", 5),
              T(px + 6, ty, f"▲ {nights[j]['commit'][:7]}", "b sm"),
              T(px + 6, ty + 13, f"{len(evs)} rows slower: {', '.join(fns)} "
                f"{rng}"[:90], "sm"),
              T(px + 6, ty + 26, f"since {nights[j]['date']} · class {c}",
                "t2 sm")]
    for k in range(F, n, max(1, math.ceil((n - F) / 9))):
        b.append(T(x(k), Y1 + 14, nights[k]["date"][5:], "t2 sm", "middle"))
    b += [T(16, H - 40, "Grey band: rebuild noise of the class medians "
            "(main built twice each night). ▲ a row over its band 2 nights "
            "running,", "t2 sm"),
          T(16, H - 27, "drawn at its first night and commit. ↗/↘ drift: "
            "current window median vs the reference window beyond T_drift "
            "(RFC §5.2), never gates.", "t2 sm"),
          T(16, H - 10, f"{len(rows)} rows · {env} · benchmark-dashboard",
            "b sm")]
    desc = (f"Last night {end['date']} {end['status']}. "
            + " ".join(f"{c}: {fp(line[c][last])}"
                       f"{' drifting' if a['drift'][c][1] else ''}."
                       for c in names if line[c][last] is not None)
            + "".join(f" Regression at {nights[j]['commit'][:7]} on "
                      f"{nights[j]['date']} ({len(e)} rows)."
                      for j, e in a["events"])
            + "".join(f" Segment {s['from']} to {s['to']}."
                      for s in a["steps"]))
    return svg(W, H, "Nightly benchmarks: instructions per call by class",
               desc, b, theme)


def class_chart(h, a, ci, theme, top=12, clip=5.0):
    rows, nights, n = h["rows"], h["nights"], len(h["nights"])
    F = max(0, n - SHOWN)
    ok = [i for i in a["ok"] if i >= F]
    cname, last = a["classes"][ci], a["ok"][-1]
    mem = [r for r in range(len(rows)) if a["cls"][r] == ci]
    ref = a["ref"]
    main = {i: h["values"][a["metric"]][i]["main"] for i in a["ok"]}
    pct = {i: [history.delta(v, b, a["unit"]) for v, b in zip(main[i], ref)]
           for i in main}
    hot = [r for r in mem if rows[r] in h["hot"]]
    pick = (hot + sorted((r for r in mem if r not in hot),
                         key=lambda r: -abs(pct[last][r] or 0)))[:top]
    W, RH, Y0, SX0, SX1 = 900, 26, 70, 300, 610
    H = Y0 + RH * len(pick) + 30
    sx = lambda i: SX0 + (SX1 - SX0) * (i - F) / max(1, n - 1 - F)  # noqa
    b = [T(16, 24, f"{cname} · {len(mem)} rows · instructions per call, "
                   "% vs the reference window", "b lg"),
         T(16, 44, f"Hot rows first, then the largest moves. Sparklines "
                   f"share one scale, ±{clip:g}%, clipped; grey = the row's "
                   "rebuild noise.", "t2 sm"),
         T(SX0, 62, nights[F]["date"], "t2 sm"),
         T(SX1, 62, nights[-1]["date"], "t2 sm", "end"),
         T(670, 62, "now", "t2 sm", "end"),
         T(745, 62, "rebuild noise", "t2 sm", "end"),
         T(760, 62, "status", "t2 sm")]
    b += [mark("circle", sx(i), 52, "hollow", 3) for i, _ in a["moved"]
          if i >= F]
    b += [T(sx(i), 56, "✗", "bad sm", "middle") for i in range(F, n)
          if nights[i]["status"] != "ok"]
    for k, r in enumerate(pick):
        cy = Y0 + RH * k + 17
        sy = lambda v: cy - 4 - 10 * max(-clip, min(clip, v)) / clip  # noqa
        now, nz = pct[last][r], a["rownoise"][r]
        tag = "HOT " if r in hot else ""
        b += [f'<rect x="10" y="{cy - 17}" width="{W - 20}" height="{RH}" '
              f'class="band" opacity="{0.35 * (k % 2 == 0)}"/>',
              T(16, cy, tag, "b sm tseg"),
              T(16 + 6.4 * len(tag), cy, rows[r][:44], "sm"),
              f'<rect x="{SX0}" y="{sy(nz):.1f}" width="{SX1 - SX0}" '
              f'height="{sy(-nz) - sy(nz):.1f}" class="band"/>',
              f'<line x1="{SX0}" x2="{SX1}" y1="{sy(0):.1f}" '
              f'y2="{sy(0):.1f}" class="grid"/>']
        b += [f'<line x1="{sx(s["k"] - .5):.1f}" x2="{sx(s["k"] - .5):.1f}" '
              f'y1="{cy - 15}" y2="{cy + 7}" class="seg"/>' for s in a["steps"]
              if s["k"] > F]
        for run in runs([i for i in ok if pct[i][r] is not None]):
            p = " ".join(f"{sx(i):.1f},{sy(pct[i][r]):.1f}" for i in run)
            b.append(f'<polyline class="ln thin s{ci}" points="{p}"/>')
        for j, _ in a["red"][r]:
            if j >= F and pct[j][r] is not None:
                b.append(mark("triangle", sx(j), sy(pct[j][r]) - 2, "bad",
                              3.5))
        key = history.status(a, main[last][r], r, last)
        word, cls = STATUS[key]
        if key == "red":
            word += " " + nights[a["red"][r][-1][0]]["commit"][:7]
        b += [T(670, cy, "—" if now is None else fp(now), "b sm", "end"),
              T(745, cy, f"±{nz:.1f}%", "t2 sm", "end"),
              T(760, cy, word, f"b sm {cls}")]
    b.append(T(16, H - 10, "dashed = segment · ▲ red onset · ○ machine moved "
                           "· ✗ missed · HOT from bench-watch.json · "
                           "benchmark-dashboard", "b sm"))
    desc = "; ".join(f"{rows[r]} {'n/a' if pct[last][r] is None else fp(pct[last][r])}"
                     for r in pick)
    return svg(W, H, f"Nightly benchmarks: {cname} rows", desc, b, theme)
