// The nightly benchmark history (docs/benchmarks.md, "History dashboard"). Plain JS,
// no build step, no library, served once from ci-workflows' Pages for every project.
// benchmark-dashboard's history.py applies the rules (RFC-schema-v1 §5.2) and writes
// docs/data/ on a project's results branch; this page draws it. Its own
// arithmetic is display only: each row's delta vs the reference window, and
// rowStatus() for a pinned night, which makes history.status()'s comparisons on
// history.py's baselines and bands (checked by hand in a browser, not in CI).
'use strict';
const $ = (s, r = document) => r.querySelector(s);
const SHAPES = ['circle', 'square', 'diamond', 'bar'];
const METRICS = {
  ir: { name: 'instructions per call', unit: 'Ir' },
  allocs: { name: 'allocations per call', unit: 'allocs' },
  real_time: { name: 'time per call', unit: 'ns' },
};
const S = { h: null, m: {}, metric: 'ir', a: null, cls: 'all', row: null, pin: null, hover: null,
  range: null, sort: { k: 'delta', dir: -1 }, q: '', hot: false, status: 'all',
  want: null, wantSha: null, pr: null, prErr: null, prOn: true, p: null }; // want: the #pr-<n> asked for; pr: its file; p: prAnalyse()

// ---- numbers -------------------------------------------------------------
const median = xs => { const s = Float64Array.from(xs).sort(), n = s.length;
  return n ? (n % 2 ? s[n >> 1] : (s[n / 2 - 1] + s[n / 2]) / 2) : null; };
const nn = xs => xs.filter(x => x != null && !Number.isNaN(x));
// A metric's deltas are percent, or for allocations ("abs") a difference per call.
const U = () => S.a?.unit ?? S.h?.metrics[S.metric]?.unit ?? '%';
const deltaOf = (v, b) => (v == null || b == null ? null : U() === 'abs' ? v - b : v > 0 && b > 0 ? 100 * (v / b - 1) : null);
const fmtU = x => (U() === 'abs' ? String(+x.toFixed(2)) : x.toFixed(1) + '%'); // a band's width
const fmtP = (v, d = 1) => (v == null ? '—' : U() === 'abs' ? (v > 0 ? '+' : '') + +v.toFixed(2) :
  (Math.abs(v) < 0.05 && d === 1 ? '0.0' : (v > 0 ? '+' : '') + v.toFixed(d)) + '%');
const fmtV = v => (v == null ? '—' : v >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : v >= 1e4 ? (v / 1e3).toFixed(1) + 'k' : String(+v.toFixed(1)));
const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const runs = idx => idx.reduce((o, i) => ((o.length && o.at(-1).at(-1) === i - 1) ? o.at(-1).push(i) : o.push([i]), o), []);

// ---- data checks -----------------------------------------------------------
// A project's data comes from its own branch, so it is checked on load before anything
// is drawn: datafile.py's rules again (its tests define them). A file that does not hold
// is refused whole; its numbers index each other.
class Bad extends Error {}
const DATE = /^\d{4}-\d{2}-\d{2}$/, MONTH = /^\d{4}-\d{2}$/, HEX40 = /^[0-9a-f]{40}$/, ROW = /^[\x21-\x7e][\x20-\x7e]{0,199}$/;
const STATUS = ['steady', 'slower', 'faster', 'red', 'nb', 'na', 'unmarked'], UNITS = ['%', 'abs'];
const need = (c, what) => { if (!c) throw new Bad(what); };
const isNum = x => typeof x === 'number' && Number.isFinite(x), numN = x => x === null || isNum(x);
const isIdx = (x, n) => Number.isInteger(x) && x >= 0 && x < n, isArr = (x, n) => Array.isArray(x) && (n == null || x.length === n);
const isText = (x, n = 300) => typeof x === 'string' && x.length <= n && !/[\x00-\x1f\x7f]/.test(x);
const isObj = x => x !== null && typeof x === 'object' && !Array.isArray(x);
function checkHistory(h) {
  need(isObj(h), 'history.json is no object');
  if (h.version !== 1) throw new Bad(`data version ${String(h.version).slice(0, 12)}; this page reads version 1`);
  need(isText(h.env, 40) && Number.isInteger(h.window) && h.window > 0 && h.window <= 1000, 'env or window');
  need(isArr(h.rows) && h.rows.length <= 10000 && h.rows.every(r => typeof r === 'string' && ROW.test(r)), 'rows');
  need(isArr(h.nights) && h.nights.length <= 400 && h.nights.every(n => isObj(n) && typeof n.date === 'string' && DATE.test(n.date) &&
    (n.status === 'missed' || (n.status === 'ok' && typeof n.commit === 'string' && HEX40.test(n.commit) && isText(n.seg)))), 'nights');
  need(isArr(h.classes) && h.classes.length <= 9 && h.classes.every(c => isText(c, 40)) && isArr(h.cls, h.rows.length) &&
    h.cls.every(c => isIdx(c, h.classes.length || 1)), 'classes');
  need(isArr(h.hot) && isObj(h.metrics), 'hot or metrics');
  h.hot = h.hot.filter(r => isIdx(r, h.rows.length));
  h.metrics = Object.fromEntries(Object.entries(h.metrics).filter(([m, x]) => m in METRICS && isObj(x) && isNum(x.T) &&
    UNITS.includes(x.unit) && isArr(x.chunks) && x.chunks.length <= 14 && x.chunks.every(c => typeof c === 'string' && MONTH.test(c))));
  return h;
}
function checkMetric(a, h, m) {
  const n = h.nights.length, R = h.rows.length, N = x => isIdx(x, n), classes = h.classes;
  need(isObj(a) && a.metric === m && isNum(a.T) && UNITS.includes(a.unit) && typeof a.gates === 'boolean', `${m}: identity`);
  need(isArr(a.ok) && a.ok.length && a.ok.every(i => N(i) && h.nights[i].status === 'ok') && isArr(a.refw) && a.refw.length && a.refw.every(N), `${m}: nights`);
  need(isArr(a.ref, R) && a.ref.every(numN) && isArr(a.rownoise, R) && a.rownoise.every(isNum), `${m}: per row`);
  need(isObj(a.line) && classes.every(c => isArr(a.line[c], n) && a.line[c].every(numN)) &&
    isArr(a.cnoise, n) && a.cnoise.every(numN) && isArr(a.refmove, n) && a.refmove.every(numN), `${m}: per night`);
  need(isArr(a.moved) && a.moved.every(x => isArr(x, 2) && N(x[0]) && (x[1] === 1 || x[1] === -1)), `${m}: moved`);
  need(isArr(a.events) && a.events.every(e => isArr(e, 2) && N(e[0]) && isArr(e[1]) && e[1].every(x => isArr(x, 2) && isIdx(x[0], R) && numN(x[1]))), `${m}: events`);
  need(isArr(a.red, R) && a.red.every(rs => isArr(rs) && rs.every(x => isArr(x, 2) && N(x[0]) && N(x[1]))), `${m}: red`);
  const dr = x => isArr(x, 2) && numN(x[0]) && typeof x[1] === 'boolean';
  need(isObj(a.drift) && classes.every(c => dr(a.drift[c])) && isArr(a.rdrift, R) && a.rdrift.every(dr), `${m}: drift`);
  need(isArr(a.steps) && a.steps.every(x => isObj(x) && N(x.k) && isText(x.from) && isText(x.to) && isObj(x.st) &&
    Object.entries(x.st).every(([c, v]) => classes.includes(c) && numN(v))), `${m}: steps`);
  need(isArr(a.status, R) && a.status.every(x => STATUS.includes(x)), `${m}: status`);
  return a;
}
function checkMonth(c, name, R) {
  const L = c?.dates?.length, row = x => x === null || (isArr(x, c.rows.length) && x.every(numN));
  need(isObj(c) && isArr(c.dates) && L <= 31 && c.dates.every(d => typeof d === 'string' && DATE.test(d) && d.startsWith(name)) &&
    isArr(c.rows) && c.rows.length <= R + 10000 && c.rows.every(r => typeof r === 'string' && ROW.test(r)) &&
    ['main', 'rebuild', 'base', 'band'].every(k => isArr(c[k], L) && c[k].every(row)), `${name}: month`);
  return c;
}

// history.py's analysis and its monthly chunks, as the renderers read it: per night
// (index into history.json's nights) and per row (index into its rows).
function prep(h, a, chunks) {
  const R = h.rows.length, rr = [...Array(R).keys()], night = new Map(h.nights.map((n, i) => [n.date, i]));
  a.values = []; a.base = []; a.band = [];
  for (const c of chunks) {
    const ix = c.rows.map(n => S.rowIx.get(n));
    const put = xs => { if (!xs) return null; const o = rr.map(() => null); xs.forEach((v, k) => { if (ix[k] != null) o[ix[k]] = v; }); return o; };
    c.dates.forEach((d, k) => { const i = night.get(d); if (i == null) return;
      a.values[i] = { main: put(c.main[k]), rebuild: put(c.rebuild[k]) }; a.base[i] = put(c.base[k]); a.band[i] = put(c.band[k]); });
  }
  const v = a.values; S.a = a; // deltaOf reads the unit
  a.pct = {}; a.rpct = {};
  for (const i of a.ok) {
    need(v[i]?.main, `no values for ${esc(h.nights[i].date)}`);
    a.pct[i] = v[i].main.map((x, r) => deltaOf(x, a.ref[r]));
    a.rpct[i] = v[i].rebuild ? v[i].rebuild.map((x, r) => deltaOf(x, a.ref[r])) : rr.map(() => null);
  }
  a.moved = new Map(a.moved);
  a.events = Object.fromEntries(a.events);
  a.drift = Object.fromEntries(Object.entries(a.drift).map(([c, [dv, on]]) => [c, { dv, on }]));
  a.rdrift = a.rdrift.map(([dv, on]) => ({ dv, on }));
  a.members = Object.fromEntries(h.classes.map((c, ci) => [c, rr.filter(r => h.cls[r] === ci)]));
  return a;
}
async function loadMetric(m) {
  const f = checkMetric(await getJson(`${RAW}docs/data/${m}.json`), S.h, m);
  return prep(S.h, f, await Promise.all(S.h.metrics[m].chunks.map(async c => checkMonth(await getJson(`${RAW}docs/data/${m}/${c}.json`), c, S.h.rows.length))));
}

// ---- state helpers ---------------------------------------------------------
const nights = () => S.h.nights;
const CL = () => S.h.classes;
const shape = ci => SHAPES[ci % SHAPES.length];
const clsOf = r => CL()[S.h.cls[r]];
const at = () => S.pin ?? S.a.ok.at(-1);
const vis = () => { const n = nights().length, r = S.range || [0, n - 1]; return [Math.max(0, r[0]), Math.min(n - 1, r[1])]; };
const nearestOk = i => S.a.ok.reduce((b, j) => (Math.abs(j - i) < Math.abs(b - i) ? j : b), S.a.ok[0]);
const hotTag = r => (S.hot_.has(r) ? 'HOT' : '');
const T = () => S.a?.T ?? S.h.metrics[S.metric]?.T ?? 2;
const short = s => esc(String(s).slice(0, 7));
const commitUrl = s => `https://github.com/${S.h.repo}/commit/${encodeURIComponent(s)}`;

function rowStatus(r, i = at()) { // history.status(), at a pinned night
  const a = S.a, now = a.pct[i]?.[r], nz = a.rownoise[r], v = a.values[i]?.main[r], b = a.base[i]?.[r], w = a.band[i]?.[r];
  const run = a.red[r].find(([j, e]) => j <= i && i <= e), late = a.red[r].some(([j]) => j <= i && j > a.refw.at(-1));
  const dr = late ? { on: false } : a.rdrift[r]; // a red step after the reference window already explains the drift
  const d = deltaOf(v, b);
  let st;
  if (!a.gates) st = { k: 'unmarked', w: '—', c: 'st-n', t: 'Time is history only until A/A data gives it a band (RFC §5.3)' };
  else if (v == null) st = { k: 'na', w: '⚪ not measured', c: 'st-n' };
  else if (b == null) st = { k: 'nb', w: '⚪ no baseline', c: 'st-n', t: `No verdict until the segment has ${+S.h.window} nights` };
  else if (run) st = { k: 'red', w: '▲ slower ' + nights()[run[0]].commit.slice(0, 7), c: 'st-bad', j: run[0] };
  else if (d == null || Math.abs(d) <= w) st = { k: 'steady', w: '✓ within band', c: 'st-ok' };
  else if (d > 0) st = { k: 'slower', w: '△ slower, one night', c: 'st-n', t: 'Outside its band, not yet 2 nights running' };
  else st = { k: 'faster', w: '▼ faster', c: 'st-ok' };
  return { ...st, now, nz, drift: dr.on ? dr.dv : null };
}
const FILTER = { steady: ['steady', 'nb', 'unmarked'], slower: ['red', 'slower'], faster: ['faster'] };

// ---- pull request overlay ----------------------------------------------------
// A PR's numbers are head vs base in ONE job on one machine (Ir deterministic,
// same-job noise); main's history moves night to night by its band. So each
// row's PR Δ is read against that row's band on the last night: "this PR moves
// the row ×N more than main moves on its own". Time is never read against history.
// Before the first night there is no band: the Δ is read against T alone.
const PRKEY = { ir: 'ir', allocs: 'allocs' };
const prOn = () => !!(S.pr && S.prOn && S.p);
const PRST = { up: { s: '▲', w: 'beyond band', c: 'st-bad' }, down: { s: '▼', w: 'faster beyond band', c: 'st-ok' },
  within: { s: '≈', w: "within main's noise", c: 'st-n' }, same: { s: '=', w: 'unchanged', c: 'st-n' }, nc: { s: '⚪', w: 'not comparable', c: 'st-n' } };
const fmtX = x => (x == null ? '' : '×' + (x < 10 ? x.toFixed(1) : Math.round(x)));
function prAnalyse() {
  const P = S.pr, a = S.a, k = PRKEY[S.metric];
  if (!k) return null;
  const last = a ? a.ok.at(-1) : null, Tm = S.h.metrics[S.metric]?.T ?? 2;
  const rows = S.rowNames.map((name, r) => {
    const v = P.rows[name]?.[k], same = !!v && v[0] === v[1], dv = same ? 0 : v ? deltaOf(v[1], v[0]) : null;
    const band = (a && (a.band[last]?.[r] || Tm + a.rownoise[r])) || Tm, x = dv == null ? null : Math.abs(dv) / band; // no baseline yet: T + rebuild noise; no history: T
    const st = same ? 'same' : dv == null ? 'nc' : x <= 1 ? 'within' : dv > 0 ? 'up' : 'down';
    const now = a?.pct[last]?.[r], proj = dv == null || now == null ? now : U() === 'abs' ? now + dv : ((1 + now / 100) * (1 + dv / 100) - 1) * 100;
    const al = P.rows[name]?.allocs;
    return { v, dv, band, x, st, proj, da: al ? al[1] - al[0] : null, acc: P.accepted.includes(name) };
  });
  const ghost = a ? Object.fromEntries(CL().map(c => [c, median(nn(a.members[c].map(r => rows[r].proj)))])) : {};
  const by = st => rows.map((o, r) => [r, o]).filter(([, o]) => o.st === st).sort((p, q) => q[1].x - p[1].x);
  return { rows, ghost, last, up: by('up'), down: by('down'), within: by('within'), same: by('same'), nc: by('nc') };
}
const SHA = /^[0-9a-f]{40}$/, NAME = /^[A-Za-z0-9_ :+<>(),.&*~=!'-]{1,120}$/;
// The project is ?repo=<owner>/<name>: a repository of compiler-research, or clad
// (vgvassilev/clad). The CSP lets the page read their raw files alone; a project's data
// is on its benchmark-results branch.
const REPO = (r => ((/^compiler-research\/[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(r) && !r.includes('..')) || r === 'vgvassilev/clad' ? r : null))(
  new URLSearchParams(location.search).get('repo') || 'compiler-research/CppInterOp');
const RAW = `https://raw.githubusercontent.com/${REPO}/benchmark-results/`;
const getJson = async u => { const r = await fetch(u, { cache: 'no-cache' }); if (!r.ok) throw new Error(r.status); return r.json(); };
async function loadPr() { // the file is data, not trusted: prfile.check()'s checks again
  const key = S.want == null ? null : `${S.want}@${S.wantSha || ''}`;
  if (key === S.prKey && !S.prErr) return;
  S.prKey = key; S.pr = null; S.prErr = null; if (S.want == null) return;
  const base = `${RAW}pr/${S.want}/`, ok2 = v => Array.isArray(v) && v.length === 2 && v.every(x => Number.isFinite(x) && x >= 0);
  try {
    let sha = S.wantSha;
    if (!sha) { const ix = await getJson(base + 'index.json'); sha = (ix.shas || []).find(s => SHA.test(s)); }
    if (!sha) throw new Error('no SHA');
    const P = await getJson(base + sha + '.json');
    if (S.prKey !== key) return; // the hash moved on while this loaded
    if (P.version !== 1 || P.pr !== S.want) throw new Error('not this PR');
    const known = S.empty ? n => NAME.test(n) : n => S.rowIx.has(n);
    P.rows = Object.fromEntries(Object.entries(P.rows && typeof P.rows === 'object' && !Array.isArray(P.rows) ? P.rows : {}).filter(([n, o]) => known(n) && o && ok2(o.ir) && (o.allocs == null || ok2(o.allocs))));
    P.accepted = (Array.isArray(P.accepted) ? P.accepted : []).filter(n => typeof n === 'string' && known(n));
    P.new_rows = (Array.isArray(P.new_rows) ? P.new_rows : []).filter(n => typeof n === 'string' && NAME.test(n)).slice(0, 50);
    for (const k of ['sha', 'merge_sha', 'base_sha']) if (!SHA.test(P[k] || '')) P[k] = null;
    P.sha = sha; S.pr = P; S.sort = { k: 'pr', dir: -1 };
    if (S.empty) S.rowNames = Object.keys(P.rows).sort();
  } catch (err) { if (S.prKey === key) S.prErr = `PR #${S.want}: no results yet. The benchmarks job has not finished, or measured nothing; this page shows them once ci-status has written them.`; }
}
function renderPr() {
  const el = $('#prbar'), P = S.pr; el.hidden = !P && !S.prErr;
  if (!P) { el.innerHTML = S.prErr ? `<p class="warn">${esc(S.prErr)}</p>` : ''; return; }
  const p = S.p, prUrl = `https://github.com/${S.h.repo}/pull/${+P.pr}`;
  const sha = s => (s ? `<a href="${commitUrl(s)}" target="_blank" rel="noopener"><code>${short(s)}</code></a>` : '—');
  const dt = Array.isArray(P.text_size) && P.text_size.length === 2 && P.text_size.every(Number.isFinite) ? P.text_size[1] - P.text_size[0] : null;
  const str = v => (typeof v === 'string' ? v : ''), env = str(P.env_claimed), exp = S.h.env || str(P.env_expected), run = typeof P.run === 'string' && /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/actions\/runs\/\d+$/.test(P.run) ? P.run : '';
  const last = S.a && nights()[S.a.ok.at(-1)];
  el.innerHTML = `<div class="bar"><h2>PR <a href="${prUrl}" target="_blank" rel="noopener">#${+P.pr}</a> ${esc(typeof P.title === 'string' ? P.title.slice(0, 200) : '')}</h2>` +
    (S.empty ? '' : `<label><input type="checkbox" id="pr-on"${S.prOn ? ' checked' : ''}> show PR</label>`) + '</div>' +
    `<p>head ${sha(P.sha)}${P.merge_sha ? ` <span class="muted">(merged as ${sha(P.merge_sha)})</span>` : ''} · base ${sha(P.base_sha)}` +
    (typeof P.date === 'string' ? ` · measured ${esc(P.date.slice(0, 10))}` : '') + (env ? ` on <b>${esc(env.slice(0, 40))}</b>` : '') +
    ` · .text ${dt == null ? '—' : `${dt > 0 ? '+' : ''}${dt} B`}` + (run ? ` · <a href="${esc(run)}">run</a>` : '') + '</p>' +
    `<p class="muted">The comparison is head vs base in one job; the history is main's nightlies. A row counts only if the PR moves it more than main moves on its own (its band).</p>` +
    (S.empty ? `<p class="warn">No nightly history yet: each row's Δ is read against the threshold T alone.</p>` : '') +
    (env && exp && env !== exp ? `<p class="warn">⚠ measured on ${esc(env.slice(0, 40))}, main's nightlies on ${esc(exp.slice(0, 40))}: the Δ% carry over, the absolute values do not.</p>` : '') +
    (p ? '' : `<p class="warn">${METRICS[S.metric].name}: a PR's time is judged in its own job only (the Perf line), never against history.</p>`) +
    (last ? `<details class="muted small"><summary>How the PR is drawn</summary><p>The PR column puts each row's head-vs-base Δ on top of the last night ` +
      `(${esc(last.date)}, <code>${short(last.commit)}</code>): main if it merged. Hollow, dashed: never a night, never in the baseline.` +
      (P.new_rows.length ? ` Not on main's row list, not shown: ${esc(P.new_rows.join(', '))}.` : '') + '</p></details>' : '');
}
function prTip() {
  const p = S.p, a = S.a;
  return `<b>PR #${+S.pr.pr} if merged</b><br>on top of ${esc(nights()[p.last].date)}<table>` + CL().map((c, ci) =>
    `<tr><td><svg width="12" height="10" aria-hidden="true">${mark(shape(ci), 6, 5, 'ghost s' + ci, 3)}</svg> ${esc(c)}</td><td class="num">${fmtP(a.line[c][p.last])} → ${fmtP(p.ghost[c])}</td></tr>`).join('') + '</table>' +
    `<span class="st-bad">▲ ${p.up.length} beyond main's band</span>` + p.up.slice(0, 4).map(([r, o]) => `<br>${esc(S.rowNames[r])} ${fmtP(o.dv)} ${fmtX(o.x)}`).join('') +
    `<br><span class="st-ok">▼ ${p.down.length} faster</span> · ≈ ${p.within.length + p.same.length} within noise`;
}

// ---- svg helpers -----------------------------------------------------------
const mark = (sh, x, y, cls, r = 4) => {
  if (sh === 'circle') return `<circle cx="${x}" cy="${y}" r="${r}" class="${cls}"/>`;
  const P = { square: [[-r, -r], [r, -r], [r, r], [-r, r]], diamond: [[0, -r - 1], [r + 1, 0], [0, r + 1], [-r - 1, 0]],
    triangle: [[0, -r - 1], [r + 1, r], [-r - 1, r]], bar: [[-r - 1, -r / 2], [r + 1, -r / 2], [r + 1, r / 2], [-r - 1, r / 2]] }[sh];
  return `<polygon points="${P.map(([a, b]) => `${(x + a).toFixed(1)},${(y + b).toFixed(1)}`).join(' ')}" class="${cls}"/>`;
};
const txt = (x, y, s, cls = '', anchor = 'start') => `<text x="${x.toFixed(1)}" y="${y.toFixed(1)}" class="${cls}" text-anchor="${anchor}">${esc(s)}</text>`;
const pts = (xs, x, y) => xs.map(([i, v]) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
function scaleY(vals, top, bot, pad = 0.5) {
  let lo = Math.min(...vals) - pad, hi = Math.max(...vals) + pad;
  const step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000].find(t => (hi - lo) / t <= 7) || 1000;
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
  const y = v => bot - (bot - top) * (v - lo) / (hi - lo);
  return { y, lo, hi, step };
}
function grid(W, m, sy) {
  let s = '';
  for (let v = sy.lo; v <= sy.hi + 1e-9; v += sy.step)
    s += `<line x1="${m.l}" x2="${W - m.r}" y1="${sy.y(v)}" y2="${sy.y(v)}" class="${v === 0 ? 'axis' : 'grid'}"/>` +
      txt(m.l - 5, sy.y(v) + 4, v ? `${v > 0 ? '+' : ''}${v}${U() === 'abs' ? '' : '%'}` : '0', 't2', 'end');
  return s;
}
function xAxis(x, i0, i1, y, W) {
  const every = Math.max(1, Math.ceil((i1 - i0) / Math.max(2, Math.floor(W / 70)))); let s = '';
  for (let i = i0; i <= i1; i += every) s += txt(x(i), y, nights()[i].date.slice(5), 't2', 'middle');
  return s;
}
// pointer: hover, click to pin, drag to zoom (brush); keyboard: ←/→, Enter, Escape.
function interact(el, x, i0, i1, m, onHover, onPick, brush = true) {
  const svg = el.querySelector('svg'), toIdx = px => Math.round(i0 + (px - m.l) * (i1 - i0) / (svg.clientWidth - m.l - m.r));
  const clamp = i => Math.max(i0, Math.min(i1, i));
  let down = null;
  const px = e => e.clientX - svg.getBoundingClientRect().left;
  svg.onpointerdown = e => { down = px(e); svg.setPointerCapture(e.pointerId); };
  svg.onpointermove = e => {
    const p = px(e); onHover(clamp(toIdx(p)), p);
    const b = svg.querySelector('.brush');
    if (down != null && brush && Math.abs(p - down) > 6) b.setAttribute('x', Math.min(p, down)), b.setAttribute('width', Math.abs(p - down));
  };
  svg.onpointerleave = () => { if (down == null) onHover(null); };
  svg.onpointerup = e => {
    if (down == null) return;
    const p = px(e), a = clamp(toIdx(Math.min(p, down))), b = clamp(toIdx(Math.max(p, down)));
    if (brush && Math.abs(p - down) > 6 && b - a >= 3) { S.range = [a, Math.min(b, nights().length - 1)]; down = null; render(); return; }
    down = null; onPick(clamp(toIdx(p)));
  };
  el.onkeydown = e => {
    const h = el._k ?? at();
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      const k = clamp(h + (e.key === 'ArrowLeft' ? -1 : 1)); el._k = k; onHover(k, x(k)); e.preventDefault();
    } else if (e.key === 'Enter' || e.key === ' ') { onPick(h); e.preventDefault(); }
    else if (e.key === 'Escape') { el._k = null; S.pin = null; onHover(null); render(); }
  };
  el.onblur = () => { el._k = null; onHover(null); };
}
function placeTip(tip, host, px, html) {
  if (px == null) { tip.hidden = true; return; }
  tip.innerHTML = html; tip.hidden = false;
  const hostR = host.getBoundingClientRect(), card = host.closest('.card').getBoundingClientRect();
  const left = hostR.left - card.left + px, w = tip.offsetWidth;
  tip.style.left = Math.max(4, left + 14 + w > card.width ? left - w - 14 : left + 14) + 'px';
  tip.style.top = (hostR.top - card.top + 34) + 'px';
}
const commitLink = n => `<a href="${commitUrl(n.commit)}" target="_blank" rel="noopener"><code>${short(n.commit)}</code></a>`;

// ---- devops strip ----------------------------------------------------------
function renderStrip() {
  const a = S.a, ns = nights(), last = ns.at(-1), ran = a.ok.length, nz = [...a.rownoise], refEnd = ns[a.refw.at(-1)].date;
  const cells = [
    ['Last night', `${esc(last.date)} ${last.status === 'ok' ? '✓ ran' : '✗ missed'}`],
    ['Runner', S.h.env], ['Segment', ns[a.ok.at(-1)].seg],
    ['Nights', `${ran}/${ns.length} · ${ns.length - ran} missed`],
    ['Rebuild noise / row', `±${fmtU(median(nz) ?? 0)} median · ${nz.filter(v => v > T()).length} > ${fmtU(T())}`],
    ['Machine moved', `○ ${a.moved.size} night${a.moved.size === 1 ? '' : 's'}`],
  ];
  $('#strip').innerHTML = cells.map(([h, v]) => `<div class="cell"><span>${h}</span><b>${esc(v)}</b></div>`).join('');
  const m = METRICS[S.metric];
  $('#sub').innerHTML = `${m.name} · median of each class · ${U() === 'abs' ? 'difference per call' : '%'} vs the reference window (${a.refw.length} nights to ${esc(refEnd)})` +
    (a.gates ? '' : ' · <strong>time: history only, never gates</strong>');
  $('#h-chart').textContent = `Class medians, ${m.unit} ${U() === 'abs' ? 'per call' : '%'} vs the reference window`;
}

// ---- main chart ------------------------------------------------------------
function legend(i) {
  const a = S.a, v = i != null && a.line[CL()[0]][i] != null ? i : a.ok.at(-1);
  $('#legend').innerHTML = CL().map((c, ci) => {
    const dr = a.drift[c], g = dr.on ? ` ${dr.dv > 0 ? '↗' : '↘'} drift ${fmtP(dr.dv)}` : '';
    return `<button type="button" data-cls="${esc(c)}" aria-pressed="${S.cls === c}"><svg width="14" height="12" aria-hidden="true">${mark(shape(ci), 7, 6, 'f' + ci, 3.5)}</svg>${esc(c)} <span class="v">${fmtP(a.line[c][v])}</span>${esc(g)}</button>`;
  }).join('') + `<button type="button" data-cls="all" aria-pressed="${S.cls === 'all'}">all classes</button>`;
}

function renderChart() {
  const el = $('#chart'), W = Math.max(300, el.clientWidth), narrow = W < 560, H = narrow ? 250 : 330;
  const m = { l: 42, r: 12, t: 34, b: 22 }, a = S.a, ns = nights(), [i0, i1] = vis(), Tp = T(), gates = a.gates;
  // With a PR shown (and the last night in view) the x domain grows by a PR column: its ghost at gi, its ▲ rows right of it.
  const pv = prOn() && i1 === ns.length - 1, G = Math.max(1, Math.round((i1 - i0) * 0.08)), gi = i1 + G, iEnd = pv ? i1 + 2 * G : i1;
  const x = i => m.l + (W - m.l - m.r) * (i - i0) / Math.max(1, iEnd - i0);
  const okv = a.ok.filter(i => i >= i0 && i <= i1);
  const hv = [...CL().flatMap(c => nn(okv.map(i => a.line[c][i]))), Tp + 0.5, -1], hlo = Math.min(...hv) - 4, hhi = Math.max(...hv) + 4;
  const sy = scaleY([...hv, ...(pv ? nn(Object.values(S.p.ghost)).map(v => Math.max(hlo, Math.min(hhi, v))) : [])], m.t + 8, H - m.b), y = sy.y;
  const gy = {}; let kl = 0, kh = 0; // a ghost beyond the history's range sits at its edge, stacked and labelled: the nights stay readable
  if (pv) for (const c of CL()) { const v = S.p.ghost[c]; gy[c] = v == null ? null : v < hlo ? y(hlo) - 12 * kl++ : v > hhi ? y(hhi) + 12 * kh++ : y(v); }
  let s = `<svg width="${W}" height="${H}" role="img" aria-label="${esc(chartDesc())}">`;
  s += `<defs><clipPath id="clip"><rect x="${m.l}" y="0" width="${W - m.l - m.r}" height="${H}"/></clipPath></defs><g clip-path="url(#clip)">`;
  const rw = a.refw;
  const rl = Math.max(x(rw[0]), m.l), rr = Math.min(x(rw.at(-1)), W - m.r);
  if (rr > rl) s += `<rect x="${x(rw[0])}" y="${m.t}" width="${x(rw.at(-1)) - x(rw[0])}" height="${H - m.b - m.t}" class="band" opacity=".3"/>` + (rr - rl < 120 ? '' :
    txt((rl + rr) / 2, H - m.b - 6, narrow ? 'reference window' : `reference window: ${rw.length} nights to ${esc(ns[rw.at(-1)].date)}`, 't2', 'middle'));
  s += '</g>' + grid(W, m, sy) + '<g clip-path="url(#clip)">';
  if (gates) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(Tp)}" y2="${y(Tp)}" class="axis" stroke-dasharray="2 3"/>` + txt(m.l + 4, y(Tp) - 4, `PR threshold +${fmtU(Tp)}`, 't2');
  const cn = a.ok.filter(i => a.cnoise[i] != null);
  for (const run of runs(cn.filter(i => i >= i0 - 1 && i <= i1 + 1))) { // grey band: rebuild noise of the class medians
    const top = run.map(i => [i, Math.max(...cn.filter(j => i - rw.length < j && j <= i).map(j => a.cnoise[j]))]);
    s += `<polygon class="band" points="${pts(top, x, y)} ${pts(top.slice().reverse().map(([i, v]) => [i, -v]), x, y)}"/>`;
  }
  for (const st of a.steps) {
    if (st.k < i0 || st.k > i1) continue;
    const big = Object.entries(st.st).filter(([, v]) => v != null && Math.abs(v) >= 0.5).sort((p, q) => Math.abs(q[1]) - Math.abs(p[1]));
    s += `<line x1="${x(st.k - .5)}" x2="${x(st.k - .5)}" y1="${m.t}" y2="${H - m.b}" class="seg-l"/>` + txt(x(st.k - .5) + 4, m.t + 10, `${st.from} → ${st.to}`, 'tseg b');
    if (!narrow) s += txt(x(st.k - .5) + 4, m.t + 23, 'step ' + big.map(([c, v]) => `${c} ${fmtP(v)}`).join(', '), 't2');
  }
  CL().forEach((c, ci) => { // lines: gaps at missed nights; segments touching a machine-moved night are faded
    const dim = S.cls !== 'all' && S.cls !== c ? ' dim' : '';
    const shown = a.ok.filter(i => a.line[c][i] != null && i >= i0 && i <= i1);
    for (const run of runs(a.ok.filter(i => a.line[c][i] != null))) for (let k = 1; k < run.length; k++) {
      const p = run[k - 1], q = run[k]; if (q < i0 || p > i1) continue;
      const fad = a.moved.has(p) || a.moved.has(q) ? ' faded' : '';
      s += `<polyline class="ln s${ci}${dim}${fad}" points="${pts([[p, a.line[c][p]], [q, a.line[c][q]]], x, y)}"/>`;
    }
    // A night alone (the first, or between missed ones) and each line's end: the class's mark, not colour alone.
    for (const run of runs(shown)) for (const i of run.length === 1 ? run : [run.at(-1)])
      s += mark(shape(ci), x(i), y(a.line[c][i]), `f${ci}${dim}`, 3.5);
  });
  if (pv) { // the PR column: hollow ghosts dashed from the last night; ▲ = the PR's rows beyond main's band, off-scale ones at the top
    const p = S.p, gx = x(gi), cx = x(i1 + G / 2);
    s += `<rect x="${cx}" y="${m.t}" width="${W - m.r - cx}" height="${H - m.b - m.t}" class="prcol"/>` +
      txt(W - m.r - 3, H - m.b - 6, narrow ? `PR #${+S.pr.pr}` : `PR #${+S.pr.pr} if merged`, 'tpr b', 'end');
    CL().forEach((c, ci) => { const dim = S.cls !== 'all' && S.cls !== c ? ' dim' : '';
      const v = p.ghost[c], off = v < hlo || v > hhi;
      if (v == null || a.line[c][p.last] == null) return;
      s += `<polyline class="ln prdash s${ci}${dim}" points="${x(p.last)},${y(a.line[c][p.last])} ${gx},${gy[c]}"/>` + mark(shape(ci), gx, gy[c], `ghost s${ci}${dim}`, 4.5) +
        (off ? txt(gx - 8, gy[c] + 4, `${v < hlo ? '↓' : '↑'} ${fmtP(v)}`, `f${ci} b`, 'end') : ''); });
    let yy = -1e9;
    for (const [r, o] of p.up.filter(([, o]) => o.proj != null).sort((u, v) => v[1].proj - u[1].proj)) {
      const ty = yy = Math.max(yy + 9, Math.max(m.t + 6, Math.min(H - m.b - 18, y(o.proj))));
      s += `<g>${mark('triangle', gx + 13, ty, 'bad', 3.5)}<title>${esc(S.rowNames[r])} ${fmtP(o.dv)}, ${fmtX(o.x)} main's band</title></g>`;
    }
    if (p.up.length && !narrow) s += txt(gx + 20, m.t + 10, `${p.up.length}`, 'bad b');
  }
  s += `<line x1="${m.l}" x2="${W - m.r}" y1="${m.t - 12}" y2="${m.t - 12}" class="grid"/>` + txt(m.l - 5, m.t - 8, 'runner', 't2', 'end');
  for (const i of a.moved.keys()) if (i >= i0 && i <= i1) s += `<circle cx="${x(i)}" cy="${m.t - 12}" r="4" class="hollow"><title>${esc(ns[i].date)}: machine moved (the reference build was red ${a.moved.get(i) > 0 ? 'slower' : 'faster'}): reds that way are not counted</title></circle>`;
  ns.forEach((n, i) => { if (n.status !== 'ok' && i >= i0 && i <= i1) s += txt(x(i), m.t - 8, '✗', 'bad b', 'middle'); });
  for (const [j, evs] of Object.entries(a.events)) { // ▲ red onsets, at the class of their Hot (or first) row
    if (j < i0 || j > i1) continue;
    const c = clsOf(eventLead(evs)[0][0]), px = x(+j), py = y(a.line[c][j] ?? 0);
    s += mark('triangle', px, py - 1, 'bad', 5) + txt(px + 7, py - 8, ns[j].commit.slice(0, 7), 'b');
  }
  if (S.pin != null && S.pin >= i0 && S.pin <= i1) s += `<line x1="${x(S.pin)}" x2="${x(S.pin)}" y1="${m.t - 4}" y2="${H - m.b}" class="pin"/>`;
  s += `<line class="cursor" x1="-9" x2="-9" y1="${m.t - 4}" y2="${H - m.b}"/><g class="dots"></g>`;
  s += `<rect class="brush" x="0" y="${m.t}" width="0" height="${H - m.b - m.t}"/></g>` + xAxis(x, i0, i1, H - 6, W) + '</svg>';
  el.innerHTML = s;
  const cursor = el.querySelector('.cursor'), dots = el.querySelector('.dots');
  interact(el, x, i0, iEnd, m, (i, px) => {
    S.hover = i; legend(i ?? S.pin);
    if (i == null) { cursor.setAttribute('x1', -9); cursor.setAttribute('x2', -9); dots.innerHTML = ''; placeTip($('#tip'), el, null); return; }
    if (i > i1) { // the PR column
      cursor.setAttribute('x1', x(gi)); cursor.setAttribute('x2', x(gi));
      dots.innerHTML = CL().map((c, ci) => (gy[c] == null ? '' : mark(shape(ci), x(gi), gy[c], 'f' + ci, 3.5))).join('');
      placeTip($('#tip'), el, x(gi), prTip()); return;
    }
    cursor.setAttribute('x1', x(i)); cursor.setAttribute('x2', x(i));
    dots.innerHTML = CL().map((c, ci) => (a.line[c][i] == null ? '' : mark(shape(ci), x(i), y(a.line[c][i]), 'f' + ci, 3.5))).join('');
    placeTip($('#tip'), el, x(i), nightTip(i));
  }, i => { S.pin = S.pin === nearestOk(i) ? null : nearestOk(i); render(); });
}
const eventLead = evs => { const h = evs.filter(e => S.hot_.has(e[0])); return h.length ? h : evs; };
function nightTip(i) {
  const n = nights()[i], a = S.a;
  let h = `<b>${esc(n.date)}</b>${S.pin === i ? ' · pinned' : ''}`;
  if (n.status !== 'ok') return h + '<br><span class="st-bad">✗ missed</span>: no record of main';
  h += `<br>${commitLink(n)} · ${esc(n.seg)}`;
  if (a.line[CL()[0]][i] == null && !a.ok.includes(i)) return h + '<br>not measured';
  if (a.moved.has(i)) h += `<br>○ machine moved: reference build ${fmtP(a.refmove[i])}, reds that way not counted`;
  h += '<table>' + CL().map((c, ci) => `<tr><td><svg width="12" height="10" aria-hidden="true">${mark(shape(ci), 6, 5, 'f' + ci, 3)}</svg> ${esc(c)}</td><td class="num">${fmtP(a.line[c][i])}</td></tr>`).join('') + '</table>';
  if (a.events[i]) h += `<span class="st-bad">▲ ${a.events[i].length} rows turn red here</span>`;
  return h + (S.pin === i ? '' : '<br><span class="muted">click or Enter to pin</span>');
}
function chartDesc() {
  const a = S.a, last = a.ok.at(-1);
  return `Class medians, last night ${esc(nights()[last].date)}: ` + CL().map(c => `${c} ${fmtP(a.line[c][last])}${a.drift[c].on ? ' drifting' : ''}`).join(', ') + '.';
}

function renderNotes() {
  const a = S.a, ns = nights(), rows = S.rowNames, li = [], p = prOn() && S.p, prUrl = S.pr && `https://github.com/${S.h.repo}/pull/${+S.pr.pr}`;
  if (p) { // the PR first: what it moves beyond main's own night-to-night band
    const w = p.up[0], name = w && rows[w[0]];
    li.push(`<li><span class="${p.up.length ? 'st-bad' : 'st-ok'}">${p.up.length ? '▲' : '✓'} PR</span> <a href="${prUrl}">#${+S.pr.pr}</a>: ` +
      (w ? `${p.up.length} row${p.up.length === 1 ? '' : 's'} beyond main's band (worst <a href="${href('row-' + encodeURIComponent(name))}">${esc(name)}</a> ${fmtP(w[1].dv)}, ${fmtX(w[1].x)} band)` : "no row beyond main's band") +
      `, ${p.down.length} faster, ${p.within.length + p.same.length} within noise${p.nc.length ? `, ${p.nc.length} not comparable` : ''}` +
      (p.up.length ? ` <button type="button" data-pr="pr-up">show rows</button>` : '') + '</li>');
  }
  for (const [j, evs] of Object.entries(a.events)) {
    const lead = eventLead(evs), c = clsOf(lead[0][0]), fns = [...new Set(lead.map(e => rows[e[0]].replace(/^E /, '').split('(')[0]))];
    const rng = lead.length > 1 ? `${fmtP(Math.min(...lead.map(e => e[1])), 0)}…${fmtP(Math.max(...lead.map(e => e[1])), 0)}` : fmtP(lead[0][1], 0);
    li.push(`<li><span class="st-bad">▲ red</span> ${commitLink(ns[j])}: ${evs.length} rows slower since ${esc(ns[j].date)} · ${S.hot_.has(lead[0][0]) ? 'Hot: ' : ''}${esc(fns.slice(0, 6).join(', '))} ${rng} · class ${esc(c)} <button type="button" data-show="${esc(c)}">show rows</button></li>`);
  }
  for (const st of a.steps) li.push(`<li><span class="tseg">┆ segment</span> ${esc(st.from)} → ${esc(st.to)} on ${esc(ns[st.k].date)}: step ${Object.entries(st.st).map(([c, v]) => `${esc(c)} ${fmtP(v)}`).join(', ')}</li>`);
  for (const c of CL()) if (a.drift[c].on) li.push(`<li><b>${a.drift[c].dv > 0 ? '↗' : '↘'} drift</b> ${esc(c)} ${fmtP(a.drift[c].dv)}: current window vs reference window, beyond T_drift; never gates</li>`);
  if (a.moved.size) li.push(`<li>○ machine moved ${esc([...a.moved.keys()].map(i => ns[i].date.slice(5)).join(', '))}: the reference build was red; reds the same way are not counted</li>`);
  const miss = ns.map((n, i) => (n.status !== 'ok' ? i : -1)).filter(i => i >= 0);
  const lastOk = a.ok.at(-1), seen = a.ok.filter(i => ns[i].seg === ns[lastOk].seg).length;
  if (a.gates && !a.base[lastOk]) li.push(`<li>⚪ ${seen} night${seen === 1 ? '' : 's'} in this segment: rows have no baseline, and no verdict, until it has ${+S.h.window + 1}</li>`);
  if (miss.length) li.push(`<li><span class="st-bad">✗</span> ${miss.length} missed: ${esc(miss.slice(-12).map(i => ns[i].date.slice(5)).join(', '))}</li>`);
  li.push(`<li class="muted">Grey band: rebuild noise of the class medians. Drag across the chart to zoom; “all” resets. ${S.pin != null ? `Table shows pinned night ${esc(ns[S.pin].date)} (Escape unpins).` : 'Table shows the last night; click a night to pin it.'}</li>`);
  $('#notes').innerHTML = li.join('');
}

// ---- row table -------------------------------------------------------------
function spark(r, i0, i1, w = 140, h = 24, clip = 5) {
  const a = S.a, x = i => 1 + (w - 2) * (i - i0) / Math.max(1, i1 - i0), y = v => h / 2 - (h / 2 - 2) * Math.max(-clip, Math.min(clip, v)) / clip;
  const nz = Math.min(clip, a.rownoise[r]), ci = S.h.cls[r];
  let s = `<svg width="${w}" height="${h}" aria-hidden="true"><rect x="0" y="${y(nz)}" width="${w}" height="${Math.max(1, y(-nz) - y(nz))}" class="band"/>`;
  for (const st of a.steps) if (st.k > i0 && st.k <= i1) s += `<line x1="${x(st.k - .5)}" x2="${x(st.k - .5)}" y1="0" y2="${h}" class="seg-l"/>`;
  for (const run of runs(a.ok.filter(i => i >= i0 && i <= i1 && a.pct[i][r] != null)))
    s += `<polyline class="ln w14 s${ci}" points="${pts(run.map(i => [i, a.pct[i][r]]), x, y)}"/>`;
  for (const [j] of a.red[r]) if (j >= i0 && j <= i1 && a.pct[j][r] != null) s += mark('triangle', x(j), y(a.pct[j][r]) + 1, 'bad', 3);
  return s + '</svg>';
}
function rowList(filter) {
  const pp = prOn() ? S.p : null;
  return S.rowNames.map((name, r) => ({ r, name, cls: S.empty ? '' : clsOf(r), st: S.empty ? null : rowStatus(r), p: pp?.rows[r] })).filter(filter);
}
function renderTable() {
  if (S.empty) return renderPrTable();
  const a = S.a, [i0, i1] = vis(), q = S.q.toLowerCase();
  const pp = prOn() ? S.p : null, prs = { 'pr-up': ['up'], 'pr-moves': ['up', 'down'] }[S.status];
  const list = rowList(o => (S.cls === 'all' || o.cls === S.cls) && (!q || o.name.toLowerCase().includes(q)) && (!S.hot || hotTag(o.r)) &&
    (S.status === 'all' || (prs ? !pp || prs.includes(o.p.st) : S.status === 'drift' ? o.st.drift != null : FILTER[S.status].includes(o.st.k))));
  // PR impact: ×band signed, so ▲ rows lead and ▼ rows trail (flip the sort for the biggest ▼)
  const key = { name: o => o.name.toLowerCase(), delta: o => Math.abs(o.st.now ?? -1), noise: o => o.st.nz,
    pr: o => (o.p?.x == null ? -1e9 : o.p.x * Math.sign(o.p.dv)) }[pp || S.sort.k !== 'pr' ? S.sort.k : 'delta'];
  $('#rows').classList.toggle('pr-off', !pp);
  list.sort((p, o) => (key(p) < key(o) ? -1 : key(p) > key(o) ? 1 : 0) * S.sort.dir);
  sortMarks();
  $('#count').textContent = `${list.length} of ${S.rowNames.length} rows · at ${esc(nights()[at()].date)}${S.pin != null ? ' (pinned)' : ''}` +
    (pp ? ` · PR #${+S.pr.pr}: ▲ ${pp.up.length} ▼ ${pp.down.length} ≈ ${pp.within.length + pp.same.length}` : '');
  $('#th-hist').textContent = `History ${esc(nights()[i0].date.slice(5))}…${esc(nights()[i1].date.slice(5))}${pp ? '' : ', ±5% clipped'}`;
  $('#rows tbody').innerHTML = list.slice(0, 2000).map(({ r, name, cls, st, p }) => {
    const tag = hotTag(r), dr = st.drift == null ? '' : `<span class="drift">${st.drift > 0 ? '↗' : '↘'} drift ${fmtP(st.drift)}</span>`;
    return `<tr${S.row === name ? ' class="sel"' : ''}><td>${tag ? `<span class="tag">${tag}</span>` : ''}<a href="${href('row-' + encodeURIComponent(name))}">${esc(name)}</a></td>` +
      `<td>${esc(cls)}</td><td>${spark(r, i0, i1, pp ? 100 : 140)}</td>` + (pp ? prCells(p) : '') + `<td class="num"><b>${fmtP(st.now)}</b></td><td class="num">±${fmtU(st.nz)}</td>` +
      `<td><span class="${st.c}"${st.t ? ` title="${st.t}"` : ''}>${esc(st.w)}</span>${dr}</td></tr>`;
  }).join('') || '<tr><td colspan="8" class="muted">No rows match the filters.</td></tr>';
}
function sortMarks() {
  document.querySelectorAll('#rows th').forEach(th => { const b = th.querySelector('button');
    if (b && b.dataset.sort === S.sort.k) th.setAttribute('aria-sort', S.sort.dir < 0 ? 'descending' : 'ascending'); else th.removeAttribute('aria-sort'); });
}
function renderPrTable() { // no history yet: the PR's rows, Δ vs T only
  const q = S.q.toLowerCase(), pp = S.p, prs = { 'pr-up': ['up'], 'pr-moves': ['up', 'down'] }[S.status];
  const list = pp ? rowList(o => (!q || o.name.toLowerCase().includes(q)) && (!prs || prs.includes(o.p.st))) : [];
  const key = { name: o => o.name.toLowerCase(), pr: o => (o.p.x == null ? -1e9 : o.p.x * Math.sign(o.p.dv)) }[S.sort.k] || (o => o.name);
  list.sort((p, o) => (key(p) < key(o) ? -1 : key(p) > key(o) ? 1 : 0) * S.sort.dir);
  sortMarks();
  $('#th-vs').textContent = 'vs T (no history yet)';
  $('#count').textContent = pp ? `${list.length} of ${S.rowNames.length} rows · PR #${+S.pr.pr}: ▲ ${pp.up.length} ▼ ${pp.down.length} ≈ ${pp.within.length + pp.same.length}` : '';
  $('#rows tbody').innerHTML = list.map(({ name, p }) => `<tr><td>${esc(name)}</td>${prCells(p)}<td class="num">${p.v ? `${fmtV(p.v[0])} → ${fmtV(p.v[1])}` : '—'}</td></tr>`).join('') ||
    `<tr><td colspan="4" class="muted">${pp ? 'No rows match the filters.' : 'No nightly results yet.'}</td></tr>`;
}

function prCells(p) {
  const st = PRST[p.st], da = S.metric === 'ir' && p.da ? ` <span class="muted">${p.da > 0 ? '+' : ''}${+p.da.toFixed(2)} allocs</span>` : '';
  const vs = S.empty ? `T ±${fmtU(p.band)}` : `main's band ±${fmtU(p.band)}`;
  return `<td class="num pr-col"><b>${fmtP(p.dv)}</b>${da}</td><td class="pr-col"><span class="${st.c}" title="${esc(`${st.w}: PR Δ ${fmtP(p.dv)} vs ${vs}`)}">${st.s} ${fmtX(p.x)}</span>` +
    (p.acc ? ' <span class="muted">accepted</span>' : '') + '</td>';
}

// ---- row detail ------------------------------------------------------------
function renderDetail() {
  const sec = $('#detail'), r = S.rowIx.get(S.row) ?? -1;
  if (r < 0) { sec.hidden = true; return; }
  sec.hidden = false;
  const a = S.a, ns = nights(), i = at(), st = rowStatus(r, i), j = st.j ?? a.red[r].filter(([o]) => o <= i).at(-1)?.[0], tag = hotTag(r), unit = METRICS[S.metric].unit, V = a.values;
  $('#h-detail').innerHTML = `${tag ? `<span class="tag">${tag}</span>` : ''}${esc(S.row)} <span class="muted">· ${esc(clsOf(r))} · ${METRICS[S.metric].name}</span>`;
  const b = a.base[i]?.[r], bw = a.band[i]?.[r];
  const facts = [['At', `${esc(ns[i].date)}${S.pin != null ? ' (pinned)' : ''}`], ['Value', `${fmtV(V[i]?.main[r])} ${unit}`],
    ['Δ vs reference', fmtP(st.now)], [`Baseline (last ${+S.h.window})`, b ? `${fmtV(b)} ${unit}` : '⚪ no baseline yet'],
    ['Band', bw != null ? `±${fmtU(bw)}` : '—'], ['Rebuild noise', `±${fmtU(st.nz)}`]];
  $('#facts').innerHTML = facts.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join('') +
    `<div><dt>Status</dt><dd class="${st.c}">${esc(st.w)}${st.drift != null ? ` · ${st.drift > 0 ? '↗' : '↘'} drift ${fmtP(st.drift)}` : ''}</dd></div>` +
    (j != null ? `<div><dt>${st.k === 'red' ? 'Red since' : 'Last red'}</dt><dd><span class="st-bad">▲</span> ${esc(ns[j].date)} ${commitLink(ns[j])}</dd></div>` : '');
  const pr = prOn() && S.p.rows[r].v ? S.p.rows[r] : null, prn = `PR #${+S.pr?.pr}`, pst = pr && PRST[pr.st];
  const prText = pr && `${prn}: base ${fmtV(pr.v[0])} → head ${fmtV(pr.v[1])} ${unit} (${fmtP(pr.dv)}) · ${pst.s} ${pst.w}${pr.x == null ? '' : `, ${fmtX(pr.x)} main's band ±${fmtU(pr.band)}`}`;
  const al = pr && S.pr.rows[S.row].allocs;
  if (pr) $('#facts').insertAdjacentHTML('beforeend', `<div class="prfact"><dt>${esc(prn)}</dt><dd><span class="${pst.c}">${esc(prText.slice(prn.length + 2))}</span>` +
    (S.metric === 'ir' && pr.da ? ` · allocs ${fmtV(al[0])} → ${fmtV(al[1])}` : '') + (pr.acc ? ' · accepted' : '') + '</dd></div>');
  const el = $('#dchart'), W = Math.max(300, el.clientWidth), H = 220, m = { l: 42, r: 12, t: 14, b: 22 }, [i0, i1] = vis();
  // The PR step: after the last night, a dashed step to the PR's projected value, main's band drawn around the baseline.
  const pv = pr && pr.proj != null && i1 === ns.length - 1, pl = S.p?.last, G = Math.max(1, Math.round((i1 - i0) * 0.08)), gi = i1 + G, iEnd = pv ? i1 + 2 * G : i1;
  const x = k => m.l + (W - m.l - m.r) * (k - i0) / Math.max(1, iEnd - i0), ok = a.ok.filter(k => k >= i0 && k <= i1);
  const bp = k => deltaOf(a.base[k]?.[r], a.ref[r]); // rolling baseline, against the reference window
  const c0 = pv && (bp(pl) ?? a.pct[pl][r]);
  const vals = nn(ok.flatMap(k => [a.pct[k][r], a.rpct[k][r]]).concat(pv ? [pr.proj, c0 + pr.band, c0 - pr.band] : [])); // the band may be wider than this: it is clipped
  const sy = scaleY([...vals, T(), -T()], m.t, H - m.b), y = sy.y;
  if (Math.max(sy.hi, -sy.lo) >= 100) m.l = 52; // room for "+500%"; x() reads m.l lazily
  let s = `<svg width="${W}" height="${H}" role="img" aria-label="${esc(S.row)} history: ${fmtP(st.now)} vs reference window">` +
    `<defs><clipPath id="dclip"><rect x="${m.l}" y="${m.t}" width="${W - m.l - m.r}" height="${H - m.t - m.b}"/></clipPath></defs>` + grid(W, m, sy) + '<g clip-path="url(#dclip)">';
  const win = a.ok.filter(k => k < i && ns[k].seg === ns[i].seg).slice(-S.h.window); // the baseline window of the selected night
  if (win.length) s += `<rect x="${x(win[0])}" y="${m.t}" width="${x(win.at(-1)) - x(win[0])}" height="${H - m.t - m.b}" class="band" opacity=".3"/>` + txt(x(win[0]) + 4, H - m.b - 5, `baseline window of ${esc(ns[i].date.slice(5))}`, 't2');
  for (const run of runs(ok.filter(k => bp(k) != null && a.band[k]?.[r] != null))) {
    const up = run.map(k => [k, bp(k) + a.band[k][r]]), lo = run.map(k => [k, bp(k) - a.band[k][r]]).reverse();
    s += `<polygon class="band" opacity=".7" points="${pts(up, x, y)} ${pts(lo, x, y)}"/><polyline class="ln axis w1 dash" points="${pts(run.map(k => [k, bp(k)]), x, y)}"/>`;
  }
  if (a.gates) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(T())}" y2="${y(T())}" class="sbad" stroke-dasharray="2 3"/>` + txt(W - m.r - 4, y(T()) - 4, `threshold +${fmtU(T())}`, 't2', 'end');
  for (const stp of a.steps) if (stp.k > i0 && stp.k <= i1) s += `<line x1="${x(stp.k - .5)}" x2="${x(stp.k - .5)}" y1="${m.t}" y2="${H - m.b}" class="seg-l"/>`;
  const ci = S.h.cls[r];
  for (const run of runs(ok.filter(k => a.pct[k][r] != null))) {
    const rb = run.filter(k => a.rpct[k][r] != null);
    if (rb.length) s += `<polyline class="ln axis w1" points="${pts(rb.map(k => [k, a.rpct[k][r]]), x, y)}"/>`;
    s += `<polyline class="ln s${ci}" points="${pts(run.map(k => [k, a.pct[k][r]]), x, y)}"/>`;
  }
  for (const k of ok) if (a.moved.has(k)) s += `<circle cx="${x(k)}" cy="${m.t + 4}" r="3.5" class="hollow"/>`;
  if (pv) s += `<rect x="${x(pl)}" y="${y(c0 + pr.band)}" width="${x(iEnd) - x(pl)}" height="${y(c0 - pr.band) - y(c0 + pr.band)}" class="prband"/>` +
    `<polyline class="ln prdash s${ci}" points="${pts([[pl, a.pct[pl][r]], [i1 + G / 2, a.pct[pl][r]], [i1 + G / 2, pr.proj], [gi, pr.proj]], x, y)}"/>` +
    mark('circle', x(gi), y(pr.proj), `ghost s${ci}`, 4.5) + txt(x(i1 + G / 2) - 4, Math.max(m.t + 10, y(pr.proj) + (pr.proj > c0 ? 4 : 12)),
      `${prn} ${fmtP(pr.dv)} ${fmtX(pr.x)}`, `b ${{ up: 'bad', down: 'okf' }[pr.st] || 't2'}`, 'end');
  if (j != null && j >= i0 && j <= i1 && a.pct[j][r] != null) s += mark('triangle', x(j), y(a.pct[j][r]) - 1, 'bad', 5) + txt(x(j) + 8, y(a.pct[j][r]) + 4, `${ns[j].commit.slice(0, 7)} red onset`, 'b');
  s += `<line x1="${x(i)}" x2="${x(i)}" y1="${m.t}" y2="${H - m.b}" class="pin"/><line class="cursor" x1="-9" x2="-9" y1="${m.t}" y2="${H - m.b}"/><rect class="brush" x="0" y="0" width="0" height="0"/></g>`;
  el.innerHTML = s + xAxis(x, i0, i1, H - 6, W) + '</svg>';
  $('#dnote').textContent = 'Line: main build; thin grey: rebuild of the same commit; grey band: rolling baseline (dashed) ± max(T, 5σ) + rebuild noise, red once outside it 2 nights running; ○ machine moved; dashed purple: segment.' +
    (pv ? ` Dashed step after the last night: ${prn}'s head-vs-base Δ on top of it, inside the shaded band if main moves that much on its own.` : '');
  const cur = el.querySelector('.cursor');
  interact(el, x, i0, iEnd, m, (k, px) => {
    if (pv && k > i1) { cur.setAttribute('x1', x(gi)); cur.setAttribute('x2', x(gi)); placeTip($('#dtip'), el, x(gi), esc(prText) + '<br><span class="muted">head vs base in one job, on top of the last night</span>'); return; }
    if (k == null || !a.pct[k]) { cur.setAttribute('x1', -9); cur.setAttribute('x2', -9); placeTip($('#dtip'), el, null); return; }
    cur.setAttribute('x1', x(k)); cur.setAttribute('x2', x(k));
    placeTip($('#dtip'), el, x(k), `<b>${esc(ns[k].date)}</b> ${commitLink(ns[k])}<br>main ${fmtV(V[k].main[r])} ${unit} (${fmtP(a.pct[k][r])})<br>rebuild ${fmtV(V[k].rebuild?.[r])} ${unit}` +
      (a.base[k]?.[r] != null ? `<br>baseline ${fmtV(a.base[k][r])} · band ±${fmtU(a.band[k][r])}` : '<br>⚪ no baseline yet') + (a.moved.has(k) ? '<br>○ machine moved' : ''));
  }, k => { S.pin = nearestOk(k); render(); }, false);
}

// ---- wiring ----------------------------------------------------------------
function render() {
  const t0 = performance.now();
  S.p = S.pr ? prAnalyse() : null;
  renderPr();
  document.body.classList.toggle('empty', S.empty);
  document.querySelectorAll('.pr-opt').forEach(o => { o.hidden = !prOn(); });
  if (S.empty) {
    $('#sub').textContent = `No nightly results for ${REPO} yet` + (S.want == null ? ': the first night has not run. A pull request\'s results show at #pr-<number>.' : '.');
    $('#rows').classList.toggle('pr-off', !S.p); renderTable(); return;
  }
  renderStrip(); legend(S.pin); renderChart(); renderNotes(); renderTable(); renderDetail();
  document.querySelectorAll('.zoom button').forEach(b => b.setAttribute('aria-pressed', String(rangeName() === b.dataset.range)));
  $('.zoom').hidden = nights().length <= 30;
  $('#f-class').value = S.cls;
  $('#foot').textContent = `${S.rowNames.length} rows · ${S.h.env} · ${S.h.repo} · rendered in ${(performance.now() - t0).toFixed(0)} ms`;
}
const rangeName = () => { const n = nights().length; if (!S.range) return n <= 60 ? '60' : 'all';
  return S.range[1] === n - 1 && S.range[0] === n - 30 ? '30' : S.range[1] === n - 1 && S.range[0] === Math.max(0, n - 60) ? '60' : ''; };
// #pr-<n>[@<sha>] composes with the others: #pr-1251@<sha>&row-<name>, #pr-1251&class-Lookup.
const href = h => '#' + (S.want != null ? `pr-${S.want}${S.wantSha ? '@' + S.wantSha : ''}&` : '') + h;
function fromHash() {
  const parts = location.hash.slice(1).split('&').map(h => { try { return decodeURIComponent(h); } catch (e) { return ''; } });
  const pr = parts.map(h => /^pr-(\d{1,7})(?:@([0-9a-f]{40}))?$/.exec(h)).find(Boolean);
  S.want = pr ? +pr[1] : null; S.wantSha = pr?.[2] || null;
  const h = parts.find(h => h && !h.startsWith('pr-')) || '';
  if (S.empty) return;
  if (h.startsWith('class-') && (CL().includes(h.slice(6)) || h === 'class-all')) { S.cls = h.slice(6); S.row = null; }
  else if (h.startsWith('row-') && S.rowIx.has(h.slice(4))) S.row = h.slice(4);
  else S.row = null;
}
async function setMetric(m) {
  S.metric = m;
  if (!S.m[m]) try { S.m[m] = await loadMetric(m); } catch (err) { $('#sub').textContent = `${METRICS[m].name}: the data does not check out (${err.message}).`; return; } // once, on first switch
  S.a = S.m[m]; render();
}
function wire() {
  const go = h => { h = href(h.slice(1)); if (location.hash !== h) location.hash = h; else { fromHash(); render(); } };
  addEventListener('hashchange', async () => { fromHash(); await loadPr(); render(); if (S.row) $('#h-detail').focus({ preventScroll: true }), $('#detail').scrollIntoView({ block: 'nearest' }); });
  $('#legend').onclick = e => { const b = e.target.closest('button'); if (b) go('#class-' + b.dataset.cls); };
  $('#notes').onclick = e => { const b = e.target.closest('[data-show],[data-pr]'); if (!b) return;
    S.status = b.dataset.pr || 'slower'; $('#f-status').value = S.status; go('#class-' + (b.dataset.show || 'all')); };
  $('#prbar').onchange = e => { if (e.target.id === 'pr-on') { S.prOn = e.target.checked; if (!S.prOn && S.status.startsWith('pr-')) S.status = $('#f-status').value = 'all'; render(); $('#pr-on').focus(); } };
  $('#f-class').onchange = e => go('#class-' + e.target.value);
  $('#f-q').oninput = e => { S.q = e.target.value; renderTable(); };
  $('#f-hot').onchange = e => { S.hot = e.target.checked; renderTable(); };
  $('#f-status').onchange = e => { S.status = e.target.value; renderTable(); };
  $('#close').onclick = () => go('#class-' + S.cls);
  document.querySelector('#rows thead').onclick = e => { const b = e.target.closest('[data-sort]'); if (!b) return;
    S.sort = { k: b.dataset.sort, dir: S.sort.k === b.dataset.sort ? -S.sort.dir : b.dataset.sort === 'name' ? 1 : -1 }; renderTable(); };
  document.querySelectorAll('.zoom button').forEach(b => b.onclick = () => {
    const n = nights().length, k = b.dataset.range; S.range = k === 'all' ? null : [Math.max(0, n - +k), n - 1]; render(); });
  $('#metric').onchange = e => setMetric(e.target.value);
  const themes = ['auto', 'light', 'dark'], th = $('#theme');
  const showTheme = () => { th.textContent = { auto: '◐ auto', light: '☀ light', dark: '☾ dark' }[document.documentElement.dataset.theme]; };
  th.onclick = () => { const r = document.documentElement, t = themes[(themes.indexOf(r.dataset.theme) + 1) % 3];
    r.dataset.theme = t; try { localStorage.setItem('theme', t); } catch (e) {} showTheme(); };
  showTheme();
  let lastW = 0;
  new ResizeObserver(([e]) => { const w = Math.round(e.contentRect.width); if (w !== lastW && S.a) { lastW = w; renderChart(); renderDetail(); } }).observe($('#chart'));
}
(async () => {
  if (!REPO) { $('#sub').textContent = '?repo= names no known project: ?repo=compiler-research/<name> or ?repo=vgvassilev/clad.'; return; }
  let raw = null;
  try { raw = await getJson(`${RAW}docs/data/history.json`); } catch (err) {} // no night yet, or no branch
  try { S.h = raw ? checkHistory(raw) : { env: '', window: 20, rows: [], nights: [], classes: [], cls: [], hot: [], metrics: {} }; }
  catch (err) { $('#sub').textContent = `${REPO}'s data does not check out (${err.message}): nothing is drawn.`; return; }
  if (S.h.nights.length && !S.h.metrics.ir) { $('#sub').textContent = `${REPO}'s data does not check out (metrics): nothing is drawn.`; return; }
  S.h.repo = REPO;
  $('h1').textContent = `${S.h.repo.split('/').pop()} nightly`; document.title = `${S.h.repo.split('/').pop()} nightly benchmarks`;
  S.empty = !S.h.metrics.ir;
  S.rowNames = S.h.rows; S.rowIx = new Map(S.h.rows.map((n, r) => [n, r])); S.hot_ = new Set(S.h.hot);
  for (const inp of document.querySelectorAll('#metric input')) inp.closest('label').hidden = !S.h.metrics[inp.value] && inp.value !== 'ir';
  if (!S.empty) {
    for (const c of CL()) $('#f-class').insertAdjacentHTML('beforeend', `<option value="${esc(c)}">${esc(c)}</option>`);
    try { S.m.ir = await loadMetric('ir'); } catch (err) { $('#sub').textContent = `${REPO}'s data could not be read or does not check out (${err.message}).`; return; }
  }
  fromHash(); await loadPr();
  wire(); render();
})();
