#!/usr/bin/env python3
"""Runs a benchmark command K times under one counter and writes run records.

  measure.py --counter callgrind|alloc|time --command ARGV
             [--base-command ARGV] [--repetitions K] [--text-of SO]...
             [--base-text-of SO]... --env-label L
             --commit SHA [--base-commit SHA] --out FILE [--base-out FILE]
             [--lib-dir DIR] [--keep-dumps DIR]
  measure.py --counter callgrind --layouts K --filter TESTS
             --command ARGV --base-command ARGV --layout-dir DIR
             --env-label L --commit SHA --base-commit SHA

ARGV is split like a shell would split it, then run without a shell. With
--base-command, base and head runs are interleaved: base 1, head 1, base 2,
... in one job, on one machine, from the same builds (docs/benchmarks.md).

The measured program marks its regions with bench_region_begin/end from
libbench_region.so (libbench_alloc.so for alloc), preloaded here into its
own environment only. Each region line in BENCH_OUT carries a pid; only the
lines of the process launched here count, so a child that inherits the
variables cannot change the result.

Per op:
  callgrind  Ir of the region's callgrind dump / ops
  time       ns / ops; and of the whole process, under its name (the
             command's file name, or --process-name): its peak RSS in
             bytes and its wall time in ns, one sample per run
  alloc      (count(2N) - count(N)) / N from two processes with BENCH_OPS
             N and 2N: first-call and lazy-init allocations cancel out, as
             in DHAT's N-difference. Also alloc_bytes, and retained_bytes:
             the bytes a call keeps (live bytes at a region's end minus at
             its start), none if a call frees more than it keeps.

A region opened again after another adds up with its earlier calls.

K is at least 3, or 1 for callgrind, whose Ir does not move between runs.
A region that a run did not record, or a run that failed or timed out,
gives that run no sample, and the run's last lines of stderr go to the log;
a result with fewer than K's minimum of samples is left out with a warning,
so the compare step shows it as not comparable. A head that records
nothing at all fails the step (exit 1), after its record is written: a
crashing benchmark must not pass as a clean comparison. A base that
records nothing is a warning only, as the pull request did not break it:
benchmark-compare reports the base's missing metrics not measured.

With --keep-dumps DIR (callgrind), each region's dump of the last run is
kept as DIR/<side>/<bench_record.dump_file(name)>, gzipped, behind a
"desc: Ops: N" line: benchmark-compare attributes a red row's change from
it.

With --layouts K, the command and the base's run the tests TESTS names
alone (BENCH_FILTER=TESTS) on K other heap layouts, the seeds 1 to K
(BENCH_LAYOUT=<seed>, which the command reads), and an environment longer
by LAYOUT_PAD bytes per seed (BENCH_LAYOUT_PAD, which nothing reads),
which moves the stack. The 2K runs go in parallel, callgrind's count
being the same whatever else runs; each writes DIR/<side>-<seed>.json.
benchmark-compare --layouts judges the rows red on one layout by all of
them (docs/benchmarks.md, layout-sensitive rows).
"""

import argparse
import concurrent.futures
import gzip
import os
import re
import shlex
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "benchmark-lib"))
import bench_record  # noqa: E402
import bench_report  # noqa: E402

HERE = Path(__file__).resolve().parent
COUNTERS = ("callgrind", "alloc", "time")
METRIC = {"callgrind": "ir", "time": "real_time", "alloc": "allocs"}
TIMEOUT = 3600   # seconds per run
ALLOC_N = 100    # BENCH_OPS of the first alloc run; the second has 2N
TAIL = 20        # lines of a failed run's stderr shown
LAYOUT_PAD = 173  # bytes of environment per layout seed
MAX_LAYOUTS = bench_report.MAX_LAYOUTS
TRIGGER = re.compile(r"^desc: Trigger: Client Request: (.*)$", re.M)
TOTALS = re.compile(r"^totals: (\d+)", re.M)


def warn(msg: str):
    print(f"::warning title=benchmark-measure::{msg}", flush=True)


def build_libs(lib_dir: Path) -> dict:
    """libbench_region.so and libbench_alloc.so from bench_region.c."""
    lib_dir.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, flags in (("region", []), ("alloc", ["-DBENCH_ALLOC"])):
        so = lib_dir / f"libbench_{name}.so"
        src = HERE / "bench_region.c"
        if not so.exists() or so.stat().st_mtime < src.stat().st_mtime:
            # Why: other measure steps may be running from this directory:
            # write aside, then rename, so no run loads a half-written
            # library.
            tmp = so.with_name(f"{so.name}.{os.getpid()}.tmp")
            subprocess.run(["cc", "-O2", "-shared", "-fPIC", *flags,
                            str(src), "-o", str(tmp), "-ldl"], check=True)
            os.replace(tmp, so)
        out[name] = so
    return out


def regions(path: Path, pid: int) -> dict:
    """name -> (ops, fields) of the lines process \\p pid wrote, the lines
    of one name added up; its peak RSS line under None."""
    got = {}
    try:
        text = path.read_text(errors="replace")
    except FileNotFoundError:
        return got
    for line in text.splitlines():
        f = line.split("\t")
        if len(f) < 5 or f[0] != str(pid):
            continue
        name = None if f[1] == "rss" else f[2]
        try:
            ops = int(f[3])
        except ValueError:
            continue
        if ops <= 0:
            continue
        fields = f[4:]
        if name in got:
            # A name opened again after another: as callgrind's dumps of
            # it, which callgrind_dumps() adds up.
            was, more = got[name]
            ops += was
            try:
                fields = [str(int(x) + int(y)) for x, y in zip(more, fields)]
            except ValueError:
                pass    # callgrind's "-"
        got[name] = (ops, fields)
    return got


def callgrind_dumps(out_dir: Path, pid: int) -> dict:
    """name -> (Ir, [texts]) of the dumps callgrind wrote for \\p pid, by
    region."""
    got = {}
    for f in sorted(out_dir.glob(f"cg.{pid}.*")):
        text = f.read_text(errors="replace")
        m, t = TRIGGER.search(text), TOTALS.search(text)
        if m and t:
            ir, texts = got.get(m.group(1), (0, []))
            got[m.group(1)] = (ir + int(t.group(1)), texts + [text])
    return got


def tail(path: Path) -> str:
    """The last TAIL lines of a run's stderr, indented for the log."""
    try:
        lines = path.read_text(errors="replace").splitlines()[-TAIL:]
    except OSError:
        return ""
    return "".join(f"\n  {x}" for x in lines)


def run_once(argv, counter: str, libs: dict, work: Path, ops=None,
             keep=None, proc=None, more=None) -> dict:
    """One process of \\p argv: name -> (ops, [values]). With \\p keep,
    a directory, callgrind's dump of each region is kept there; with
    \\p proc, a dict, the process's wall time and peak RSS go there;
    \\p more, variables added to its environment."""
    out = work / "bench-out"
    out.unlink(missing_ok=True)
    cg = work / "cg"
    cg.mkdir(exist_ok=True)
    for f in cg.iterdir():
        f.unlink()
    env = dict(os.environ, **(more or {}), BENCH_COUNTER=counter,
               BENCH_OUT=str(out))
    # Why: the preload is in the measured process's environment only, never
    # in the job's (docs/benchmarks.md, LD_PRELOAD hygiene).
    env["LD_PRELOAD"] = str(libs["alloc" if counter == "alloc"
                                 else "region"])
    if ops is not None:
        env["BENCH_OPS"] = str(ops)
    else:
        env.pop("BENCH_OPS", None)
    if counter == "callgrind":
        argv = ["valgrind", "--tool=callgrind", "--instr-atstart=no",
                f"--callgrind-out-file={cg}/cg.%p", *argv]
    err = work / "stderr"
    try:
        with open(err, "wb") as fh:
            p = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL,
                                 stderr=fh)
            t0 = time.monotonic_ns()
            try:
                rc = p.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                warn(f"{shlex.join(argv)}: timed out{tail(err)}")
                return {}
            wall = time.monotonic_ns() - t0
    except OSError as e:
        warn(f"{shlex.join(argv)}: {e}")
        return {}
    if rc != 0:
        warn(f"{shlex.join(argv)}: exit status {rc}{tail(err)}")
        return {}
    got = regions(out, p.pid)
    rss = got.pop(None, None)
    # A start-up command may open no region: its process is still timed.
    if proc is not None and rss:
        proc.update(wall=wall, rss=int(rss[1][0]))
    elif not got:
        warn(f"{shlex.join(argv)}: no regions recorded")
    if counter == "callgrind":
        ir = callgrind_dumps(cg, p.pid)
        got = {n: (ops, [ir[n][0]]) for n, (ops, _) in got.items()
               if n in ir}
        if keep:
            keep.mkdir(parents=True, exist_ok=True)
            for n, (ops, _) in got.items():
                with gzip.open(keep / bench_record.dump_file(n), "wt") as fh:
                    fh.write(f"desc: Ops: {ops}\n" + "".join(ir[n][1]))
    return got


def per_op(counter: str, a: dict, b=None) -> dict:
    """metric -> name -> one sample per op, from one run (or, for alloc, the
    N run \\p a and the 2N run \\p b)."""
    out = {}
    if counter != "alloc":
        for name, (ops, vals) in a.items():
            try:
                out.setdefault(METRIC[counter], {})[name] = float(vals[0]) \
                    / ops
            except (ValueError, IndexError):
                pass
        return out
    for name in a.keys() & (b or {}).keys():
        (n1, v1), (n2, v2) = a[name], b[name]
        if n2 <= n1:
            warn(f"{name}: {n1} ops with BENCH_OPS {ALLOC_N}, {n2} with "
                 f"{2 * ALLOC_N}: no sample (is BENCH_OPS read?)")
            continue
        try:
            count = (int(v2[0]) - int(v1[0])) / (n2 - n1)
            size = (int(v2[1]) - int(v1[1])) / (n2 - n1)
        except (ValueError, IndexError):
            continue
        # A negative difference (a cache that shrank) is no sample: a
        # made-up 0 would bias the median (the schema takes no negative).
        if count < 0 or size < 0:
            warn(f"{name}: N-difference below 0; no sample")
            continue
        out.setdefault("allocs", {})[name] = count
        out.setdefault("alloc_bytes", {})[name] = size
        try:
            kept = (int(v2[2]) - int(v1[2])) / (n2 - n1)
        except (ValueError, IndexError):
            continue
        # Why no warning: a case that frees what its set-up made, such as a
        # destructor's, keeps less than nothing on every run.
        if kept >= 0:
            out.setdefault("retained_bytes", {})[name] = kept
    return out


def text_size(path: str) -> int:
    """The size of the .text section of ELF file \\p path."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:4] != b"\x7fELF" or data[4] != 2:
        raise ValueError(f"{path}: not a 64-bit ELF file")
    end = "<" if data[5] == 1 else ">"
    shoff, = struct.unpack_from(end + "Q", data, 0x28)
    shentsize, shnum, shstrndx = struct.unpack_from(end + "HHH", data, 0x3A)

    def section(i):
        return struct.unpack_from(end + "IIQQQQIIQQ", data,
                                  shoff + i * shentsize)
    strtab = section(shstrndx)
    for i in range(shnum):
        s = section(i)
        start = strtab[4] + s[0]
        name = data[start:data.index(b"\0", start)]
        if name == b".text":
            return s[5]
    raise ValueError(f"{path}: no .text section")


def so_name(path: str) -> str:
    """libCppInterOp.so.2.1 -> libCppInterOp.so: one series per library."""
    return re.sub(r"(\.so)\..*$", r"\1", os.path.basename(path))


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())


def load_avg():
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:
        return None


def measure(sides: dict, counter: str, k: int, libs: dict,
            keep=None, process: str = "") -> dict:
    """side -> metric -> name -> samples; the sides interleaved per
    repetition. With \\p keep, callgrind's dumps go to keep/<side>; with
    \\p process and the time counter, the process's peak RSS and wall time
    under that name."""
    got = {s: {} for s in sides}
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        for _ in range(k):
            for side, argv in sides.items():
                if counter == "alloc":
                    a = run_once(argv, counter, libs, work, ALLOC_N)
                    b = run_once(argv, counter, libs, work, 2 * ALLOC_N)
                    one = per_op(counter, a, b)
                else:
                    # Only the time counter's preload reports the RSS.
                    proc = {} if process else None
                    one = per_op(counter, run_once(
                        argv, counter, libs, work,
                        keep=keep / side if keep else None, proc=proc))
                    if proc and process not in one.get("real_time", {}):
                        one.setdefault("real_time", {})[process] = \
                            proc["wall"]
                        one["peak_rss"] = {process: proc["rss"]}
                for metric, by in one.items():
                    for name, v in by.items():
                        got[side].setdefault(metric, {}).setdefault(
                            name, []).append(v)
    return got


def record(commit, env_label, by_metric, texts, load) -> dict:
    results = []
    for metric, by in sorted(by_metric.items()):
        for name, xs in sorted(by.items()):
            if len(xs) < bench_record.min_samples(metric):
                warn(f"{name} {metric}: {len(xs)} samples; left out")
                continue
            results.append({"name": name, "metric": metric,
                            "samples": [round(x, 3) for x in xs]})
    for path in texts:
        results.append({"name": so_name(path), "metric": "text_size",
                        "value": text_size(path)})
    rec = {"schema": 1, "commit": commit, "date": now(), "env": env_label,
           "results": results}
    if load:
        rec["load"] = load
    return bench_record.check(rec)


def layouts(sides: dict, k: int, tests: str, libs: dict) -> dict:
    """(side, seed) -> metric -> name -> [sample] of the runs of \\p tests
    on the layouts of seeds 1 to \\p k, in parallel."""
    def one(side, seed):
        more = {"BENCH_FILTER": tests, "BENCH_LAYOUT": str(seed),
                "BENCH_LAYOUT_PAD": "x" * (LAYOUT_PAD * seed)}
        with tempfile.TemporaryDirectory() as d:
            got = per_op("callgrind", run_once(sides[side], "callgrind", libs,
                                               Path(d), more=more))
        return {m: {n: [v] for n, v in by.items()} for m, by in got.items()}
    jobs = [(s, seed) for seed in range(1, k + 1) for s in sides]
    with concurrent.futures.ThreadPoolExecutor(
            min(len(jobs), os.cpu_count() or 1)) as pool:
        return dict(zip(jobs, pool.map(lambda j: one(*j), jobs)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--counter", required=True, choices=COUNTERS)
    ap.add_argument("--command", required=True)
    ap.add_argument("--base-command", default="")
    ap.add_argument("--repetitions", type=int, default=3)
    ap.add_argument("--text-of", action="append", default=[])
    ap.add_argument("--base-text-of", action="append", default=[])
    ap.add_argument("--env-label", required=True)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--base-commit", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--base-out", default="")
    ap.add_argument("--lib-dir", default=os.environ.get("RUNNER_TEMP",
                                                         tempfile.gettempdir()))
    ap.add_argument("--keep-dumps", default="",
                    help="callgrind: keep each region's dump here")
    ap.add_argument("--process-name", default="",
                    help="time: the name of the process's own rows; by "
                    "default the command's file name")
    ap.add_argument("--layouts", type=int, default=0,
                    help="run --filter's tests on this many other layouts")
    ap.add_argument("--filter", default="")
    ap.add_argument("--layout-dir", default="")
    a = ap.parse_args(argv)
    if a.layouts:
        return main_layouts(a)
    if not a.out:
        raise SystemExit("error: --out is required")
    # The caller's own settings: mistakes fail the step.
    least = bench_record.min_samples(METRIC[a.counter])
    if a.repetitions < least:
        raise SystemExit(f"error: repetitions {a.repetitions} is below "
                         f"{least}")
    if a.keep_dumps and a.counter != "callgrind":
        raise SystemExit("error: keep-dumps is for callgrind")
    if not bench_record.ENV.fullmatch(a.env_label):
        raise SystemExit(f"error: env-label {a.env_label!r} is malformed")
    if bool(a.base_command) != bool(a.base_out and a.base_commit):
        raise SystemExit("error: base-command needs base-out and "
                         "base-commit, and they need it")
    sides = {"head": shlex.split(a.command)}
    if a.base_command:
        sides = {"base": shlex.split(a.base_command), **sides}
    libs = build_libs(Path(a.lib_dir))
    load = load_avg()
    process = a.process_name or os.path.basename(sides["head"][0])
    if not bench_record.NAME.fullmatch(process):
        raise SystemExit(f"error: process-name {process!r} is malformed")
    got = measure(sides, a.counter, a.repetitions, libs,
                  Path(a.keep_dumps) if a.keep_dumps else None, process)
    out = {"head": (a.commit, a.text_of, a.out)}
    if a.base_command:
        out["base"] = (a.base_commit, a.base_text_of, a.base_out)
    for side, (commit, texts, path) in out.items():
        rec = record(commit, a.env_label, got[side], texts, load)
        Path(path).write_text(bench_record.dump(rec))
        print(f"{side}: {path}: {len(rec['results'])} results")
    gho = os.environ.get("GITHUB_OUTPUT")
    if gho:
        with open(gho, "a") as fh:
            fh.write(f"record={a.out}\n")
            if a.base_command:
                fh.write(f"base-record={a.base_out}\n")
    if "base" in out and not got["base"]:
        warn("the base recorded nothing: see the warnings above; the base "
             "is not measured")
    if not got["head"]:
        print("::error title=benchmark-measure::the head recorded nothing: "
              "see the warnings above", flush=True)
        return 1
    return 0


def main_layouts(a) -> int:
    """--layouts: the records of each side and layout; the caller's
    mistakes fail the step, a run that records nothing does not."""
    if not (a.counter == "callgrind" and 0 < a.layouts <= MAX_LAYOUTS
            and a.filter and a.layout_dir and a.base_command
            and a.base_commit):
        raise SystemExit(f"error: --layouts is 1 to {MAX_LAYOUTS}, for "
                         "callgrind, with --filter, --layout-dir and the "
                         "base's command and commit")
    if not bench_record.ENV.fullmatch(a.env_label):
        raise SystemExit(f"error: env-label {a.env_label!r} is malformed")
    sides = {"base": shlex.split(a.base_command),
             "head": shlex.split(a.command)}
    libs = build_libs(Path(a.lib_dir))
    out = Path(a.layout_dir)
    out.mkdir(parents=True, exist_ok=True)
    commit = {"base": a.base_commit, "head": a.commit}
    for (side, seed), got in layouts(sides, a.layouts, a.filter,
                                     libs).items():
        rec = record(commit[side], a.env_label, got, [], None)
        (out / f"{side}-{seed}.json").write_text(bench_record.dump(rec))
        print(f"{side} layout {seed}: {len(rec['results'])} results")
    gho = os.environ.get("GITHUB_OUTPUT")
    if gho:
        with open(gho, "a") as fh:
            fh.write(f"layouts={out}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
