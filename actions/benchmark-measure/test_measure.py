#!/usr/bin/env python3
"""Unit tests for measure.py and bench_region.c: a small harness is built
with the system's C compiler and measured as a consumer's would be."""

import contextlib
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure  # noqa: E402

SHA = "688cff667b63056e77e2822b5bb00c3c18c56376"
ENV = "z840-x86_64-u2404-r1"
# Each op: K mallocs (and frees). The first op also fills a lazy cache of
# 5 blocks, which the N-difference must cancel. A forked child records a
# region of its own, which must not count. With "noregion", no region;
# with "fail", a line on stderr and exit status 3 at the end; with "ab",
# a region "other" after each op's; a third argument touches that many
# MiB more before the end. BENCH_KEEP: each op keeps a block of that many
# bytes; below 0, frees one of -BENCH_KEEP bytes that was allocated before
# the region. BENCH_FILTER names the region; BENCH_LAYOUT=<seed> adds seed
# malloc/free pairs per op, and fails unless BENCH_LAYOUT_PAD is 173 bytes
# per seed.
HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
void bench_region_begin(const char *) __attribute__((weak));
void bench_region_end(long) __attribute__((weak));
static void *cache[5];
static volatile long sink;
static long keep;
static char *older;
static void op(int k) {
  if (keep > 0) sink += (long)malloc(keep);
  if (keep < 0) free(older);
  if (!cache[0])
    for (int i = 0; i < 5; ++i) cache[i] = malloc(100);
  for (int i = 0; i < k; ++i) { char *p = malloc(64 + i); sink += (long)p;
    free(p); }
}
int main(int argc, char **argv) {
  const char *e = getenv("BENCH_OPS");
  long n = e ? atol(e) : 50;
  keep = getenv("BENCH_KEEP") ? atol(getenv("BENCH_KEEP")) : 0;
  int k = atoi(argv[1]);
  const char *name = getenv("BENCH_FILTER") ? getenv("BENCH_FILTER") : "op";
  if (getenv("BENCH_LAYOUT")) {
    k += atoi(getenv("BENCH_LAYOUT"));
    const char *pad = getenv("BENCH_LAYOUT_PAD");
    if (!pad || strlen(pad) != 173 * (size_t)atol(getenv("BENCH_LAYOUT")))
      return 5;
  }
  if (argc > 2 && !strcmp(argv[2], "noregion")) return 0;
  if (bench_region_begin && fork() == 0) {
    bench_region_begin("child"); for (long i = 0; i < n; ++i) op(9);
    bench_region_end(n); bench_region_begin("flush"); _exit(0);
  }
  wait(0);
  for (long i = 0; i < n; ++i) {
    /* Per op, outside the region: not counted. */
    char *q = malloc(32); sink += (long)q; free(q);
    if (keep < 0) older = malloc(-keep);
    if (bench_region_begin) bench_region_begin(name);
    op(k);
    if (bench_region_end) bench_region_end(1);
    if (argc > 2 && !strcmp(argv[2], "ab") && bench_region_begin) {
      bench_region_begin("other"); op(1); bench_region_end(1);
    }
  }
  if (argc > 3) {
    size_t m = (size_t)atol(argv[3]) << 20; char *b = malloc(m);
    memset(b, 1, m); sink += b[m - 1];
  }
  if (argc > 2 && !strcmp(argv[2], "fail")) {
    fputs("harness: it broke\n", stderr); return 3;
  }
  return 0;
}
"""


@unittest.skipUnless(sys.platform.startswith("linux"),
                     "LD_PRELOAD and /proc: Linux only")
class Harness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "h.c").write_text(HARNESS)
        subprocess.run(["cc", "-O1", str(d / "h.c"), "-o", str(d / "h")],
                       check=True)
        cls.bin = str(d / "h")
        cls.libs = measure.build_libs(d / "lib")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def measure(self, counter, head, base="", k=3, extra=()):
        d = Path(self.tmp.name)
        args = ["--counter", counter, "--command", head,
                "--env-label", ENV, "--commit", SHA, "--out",
                str(d / "head.json"), "--repetitions", str(k),
                "--lib-dir", str(d / "lib"), *extra]
        if base:
            args += ["--base-command", base, "--base-commit", "1" * 40,
                     "--base-out", str(d / "base.json")]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.rc = measure.main(args)
        recs = [json.loads((d / f).read_text()) for f in
                (("base.json", "head.json") if base else ("head.json",))]
        return recs, out.getvalue()

    def samples(self, rec, metric, name=None):
        return next(r["samples"] for r in rec["results"]
                    if r["metric"] == metric and name in (None, r["name"]))


class TestAlloc(Harness):
    def test_the_n_difference_counts_per_op_only(self):
        (base, head), _ = self.measure("alloc", f"{self.bin} 4",
                                       f"{self.bin} 2")
        # The 5 lazy blocks are not counted, nor the forked child's region.
        self.assertEqual({r["name"] for r in head["results"]}, {"op"})
        self.assertEqual(self.samples(base, "allocs"), [2.0] * 3)
        self.assertEqual(self.samples(head, "allocs"), [4.0] * 3)
        self.assertEqual(self.samples(head, "alloc_bytes"),
                         [64 + 65 + 66 + 67.0] * 3)
        # What it frees it does not keep; the lazy cache cancels out.
        self.assertEqual(self.samples(head, "retained_bytes"), [0.0] * 3)

    def test_retained_bytes_are_what_a_call_keeps(self):
        # 1000 bytes is also glibc's usable size of such a block.
        with mock.patch.dict(os.environ, {"BENCH_KEEP": "1000"}):
            (head,), _ = self.measure("alloc", f"{self.bin} 2")
        self.assertEqual(self.samples(head, "retained_bytes"), [1000.0] * 3)
        self.assertEqual(self.samples(head, "allocs"), [3.0] * 3)
        # A call that frees more than it keeps: no sample.
        with mock.patch.dict(os.environ, {"BENCH_KEEP": "-1000"}):
            (head,), _ = self.measure("alloc", f"{self.bin} 2")
        self.assertNotIn("retained_bytes", {r["metric"] for r in
                                            head["results"]})

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_dhat_agrees(self):
        """The oracle: DHAT's totals with the same N-difference."""
        def blocks(n):
            out = subprocess.run(
                ["valgrind", "--tool=dhat", "--dhat-out-file=/dev/null",
                 self.bin, "4"], env=dict(os.environ, BENCH_OPS=str(n)),
                capture_output=True, text=True).stderr
            m = re.search(r"Total:\s+([\d,]+) bytes in ([\d,]+) blocks",
                          out)
            return [int(x.replace(",", "")) for x in m.groups()]
        b1, b2 = blocks(100), blocks(200)
        (head,), _ = self.measure("alloc", f"{self.bin} 4")
        # DHAT sees the whole process: also the 32-byte block each op
        # allocates outside the region, which the region excludes.
        self.assertEqual((b2[1] - b1[1]) / 100,
                         self.samples(head, "allocs")[0] + 1)
        self.assertEqual((b2[0] - b1[0]) / 100,
                         self.samples(head, "alloc_bytes")[0] + 32)


class TestLines(unittest.TestCase):
    def test_a_name_opened_again_adds_up(self):
        # A, B, A: bench_region.c writes A's line twice.
        with tempfile.TemporaryDirectory() as d:
            out = Path(d, "bench-out")
            out.write_text("7\ttime\tA\t2\t100\n7\ttime\tB\t1\t50\n"
                           "8\ttime\tA\t9\t9\n7\ttime\tA\t2\t100\n"
                           "7\tcallgrind\tC\t1\t-\n7\tcallgrind\tC\t3\t-\n")
            got = measure.regions(out, 7)
        self.assertEqual(got["A"], (4, ["200"]))
        self.assertEqual(measure.per_op("time", {"A": got["A"]}),
                         {"real_time": {"A": 50.0}})
        self.assertEqual(got["C"], (4, ["-"]))

    def test_a_count_below_0_is_no_sample(self):
        # A cache that shrank between the N and the 2N run.
        a, b = {"x": (100, ["500", "9"])}, {"x": (200, ["400", "9"])}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(measure.per_op("alloc", a, b), {})
        self.assertIn("x: N-difference below 0", out.getvalue())

    def test_a_harness_that_ignores_bench_ops_says_so(self):
        a, b = {"x": (50, ["500", "9"])}, {"x": (50, ["500", "9"])}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(measure.per_op("alloc", a, b), {})
        self.assertIn("x: 50 ops with BENCH_OPS 100, 50 with 200",
                      out.getvalue())


class TestRuns(Harness):
    def test_time_interleaved(self):
        (base, head), _ = self.measure("time", f"{self.bin} 1",
                                       f"{self.bin} 50", k=5)
        self.assertEqual(len(self.samples(head, "real_time", "op")), 5)
        self.assertGreater(min(self.samples(base, "real_time", "op")), 0)
        self.assertEqual(base["commit"], "1" * 40)

    def test_the_process_peak_rss_and_wall_time(self):
        (base, head), _ = self.measure("time", f"{self.bin} 1 x 72",
                                       f"{self.bin} 1 x 8")
        b, h = (self.samples(r, "peak_rss", "h") for r in (base, head))
        self.assertEqual((len(b), len(h)), (3, 3))
        # 64 MiB more touched, per run.
        for x, y in zip(b, h):
            self.assertAlmostEqual((y - x) / (1 << 20), 64, delta=4)
        self.assertEqual(len(self.samples(head, "real_time", "h")), 3)
        # The process's per-run wall time is longer than its regions'.
        self.assertGreater(min(self.samples(head, "real_time", "h")),
                           max(self.samples(head, "real_time", "op")))
        (head,), _ = self.measure("time", f"{self.bin} 1",
                                  extra=["--process-name", "start-up"])
        self.assertEqual(len(self.samples(head, "peak_rss", "start-up")), 3)
        # Not with another counter: valgrind's RSS is not the program's.
        for counter in ["alloc"] + ["callgrind"] * bool(
                shutil.which("valgrind")):
            (head,), _ = self.measure(counter, f"{self.bin} 1")
            self.assertNotIn("peak_rss", {r["metric"]
                                          for r in head["results"]})

    def test_a_head_that_records_nothing_fails(self):
        # The time counter's process rows count as something; alloc has
        # only the regions.
        for how in ("noregion", "fail"):
            (base, head), out = self.measure(
                "alloc", f"{self.bin} 1 {how}", f"{self.bin} 1")
            self.assertEqual(head["results"], [], how)
            self.assertTrue(base["results"], how)
            self.assertEqual(self.rc, 1, how)
            self.assertIn("the head recorded nothing", out)
            # Why it failed: the run's stderr, in the log.
            self.assertIn("no regions recorded" if how == "noregion"
                          else "exit status 3\n  harness: it broke", out)
        (base, head), out = self.measure("time", f"{self.bin} 1",
                                         f"{self.bin} 1")
        self.assertEqual(self.rc, 0)
        # The base's: not the pull request's doing, a warning.
        (base, head), out = self.measure("alloc", f"{self.bin} 1",
                                         f"{self.bin} 1 fail")
        self.assertEqual((base["results"], self.rc), ([], 0))
        self.assertTrue(head["results"])
        self.assertIn("::warning title=benchmark-measure::the base recorded "
                      "nothing", out)

    def test_a_start_up_without_a_region_is_timed(self):
        (head,), out = self.measure("time", f"{self.bin} 1 noregion",
                                    extra=["--process-name", "start-up"])
        self.assertEqual(self.rc, 0)
        self.assertEqual({(r["name"], r["metric"]) for r in head["results"]},
                         {("start-up", "real_time"),
                          ("start-up", "peak_rss")})
        self.assertNotIn("no regions recorded", out)

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_callgrind_reads_the_regions_dump(self):
        (base, head), _ = self.measure("callgrind", f"{self.bin} 8",
                                       f"{self.bin} 1")
        b, h = self.samples(base, "ir"), self.samples(head, "ir")
        # Deterministic, and 7 more malloc/free pairs per op cost more.
        self.assertEqual(len(set(b)), 1)
        self.assertGreater(h[0], b[0] + 7 * 20)

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_callgrind_k1_keeps_the_dumps(self):
        keep = Path(self.tmp.name) / "dumps"
        (base, head), _ = self.measure(
            "callgrind", f"{self.bin} 8", f"{self.bin} 1", k=1,
            extra=("--keep-dumps", str(keep)))
        self.assertEqual(len(self.samples(head, "ir")), 1)
        for side, rec in (("base", base), ("head", head)):
            with gzip.open(keep / side / measure.bench_record.dump_file(
                    "op"), "rt") as fh:
                text = fh.read()
            # The ops line, then the region's dumps: 50 ops of one each,
            # whose totals add up to the record's Ir per op.
            self.assertTrue(text.startswith("desc: Ops: 50\n"))
            total = sum(map(int, re.findall(r"^totals: (\d+)", text, re.M)))
            self.assertAlmostEqual(total / 50, self.samples(rec, "ir")[0],
                                   places=2)

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_callgrind_adds_up_a_name_opened_again(self):
        # op, other, op, ...: op's 50 dumps, one per op, cost what op's
        # calls cost in a row.
        keep = Path(self.tmp.name) / "dumps-ab"
        (alone, again), _ = self.measure(
            "callgrind", f"{self.bin} 8 ab", f"{self.bin} 8", k=1,
            extra=("--keep-dumps", str(keep)))
        ir = self.samples(again, "ir", "op")[0]
        self.assertAlmostEqual(ir, self.samples(alone, "ir", "op")[0],
                               delta=ir / 100)
        with gzip.open(keep / "head" / measure.bench_record.dump_file(
                "op"), "rt") as fh:
            totals = re.findall(r"^totals: (\d+)", fh.read(), re.M)
        self.assertEqual(len(totals), 50)
        self.assertAlmostEqual(sum(map(int, totals)) / 50, ir, places=2)

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_layouts(self):
        out = Path(self.tmp.name) / "layouts"
        args = ["--counter", "callgrind", "--layouts", "2", "--filter",
                "S.a:S.b", "--command", f"{self.bin} 8", "--base-command",
                f"{self.bin} 1", "--base-commit", "1" * 40, "--commit",
                SHA, "--env-label", ENV, "--layout-dir", str(out),
                "--lib-dir", str(Path(self.tmp.name) / "lib")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(measure.main(args), 0)
        ir = {f.stem: self.samples(json.loads(f.read_text()), "ir", "S.a:S.b")
              for f in out.iterdir()}
        self.assertEqual(sorted(ir), ["base-1", "base-2", "head-1",
                                      "head-2"])
        # Seed 2 runs one more malloc/free pair per op than seed 1.
        self.assertGreater(ir["base-2"][0], ir["base-1"][0] + 20)
        self.assertGreater(ir["head-1"][0], ir["base-2"][0])
        for bad in (("--layouts", "9"), ("--filter", ""),
                    ("--counter", "time")):
            i = args.index(bad[0])
            with self.assertRaises(SystemExit):
                measure.main(args[:i] + list(bad) + args[i + 2:])

    def test_text_size_is_the_sections(self):
        so = self.libs["region"]
        (head,), _ = self.measure("time", f"{self.bin} 1",
                                  extra=("--text-of", str(so)))
        got = next(r for r in head["results"]
                   if r["metric"] == "text_size")
        self.assertEqual(got["name"], "libbench_region.so")
        if shutil.which("size"):
            line = next(x for x in subprocess.run(
                ["size", "-A", str(so)], capture_output=True,
                text=True).stdout.splitlines() if x.startswith(".text "))
            self.assertEqual(got["value"], int(line.split()[1]))
        self.assertEqual(measure.so_name("/x/libCppInterOp.so.2.1"),
                         "libCppInterOp.so")
        self.assertEqual(measure.so_name("libfoo.solib.so"),
                         "libfoo.solib.so")

    def test_settings_errors_fail(self):
        # K=1 is for callgrind only; so are the dumps.
        for bad in (("--repetitions", "2"), ("--env-label", "Bad Label"),
                    ("--keep-dumps", self.tmp.name)):
            with self.assertRaises(SystemExit):
                self.measure("time", f"{self.bin} 1", extra=bad)
        with self.assertRaises(SystemExit):
            self.measure("callgrind", f"{self.bin} 1", k=0)

    def test_the_preload_stays_in_the_measured_process(self):
        self.measure("time", f"{self.bin} 1")
        self.assertNotIn("LD_PRELOAD", os.environ)


if __name__ == "__main__":
    unittest.main()
