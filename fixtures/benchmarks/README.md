# Benchmark fixtures

Real outputs of one real run, for the benchmark actions' tests. Nothing
here was written or edited by hand.

## CppInterOp (`cppinterop/`)

The benchmark-measure and benchmark-collect steps of
compiler-research/CppInterOp#1306's benchmarks job, with its arguments,
run with the final version of this pull request's actions on the
records' environment, z840-x86_64-u2404-r1: one z840-class machine
(Intel Xeon E5-2690 v4, 56 logical CPUs, Ubuntu 24.04, gcc 13.3.0, lld,
valgrind 3.22.0), shared with other builds (1-minute load 4-8). LLVM is
llvm23rel: LLVM 23.1.8 at llvm-project 8bd1f7f0e771, Release, assertions
off, built with the arguments of the `llvm-release-23` recipe.

Both sides are compiler-research/CppInterOp#1306 as of 9d726e38, a
version of that pull request that a later push replaces, built with its
`benchmarks/ci-build.sh`, each with one more commit to
`lib/CppInterOp/CppInterOp.cpp`, so that the pair has rows that move:

- base 17f689d9 (the base record's commit): `Cpp::IsEnumType` first runs
  `for (volatile int I = 0; I < 200; I = I + 1);`
- head 264d70cd: `Cpp::IsSubclass` first runs
  `static auto* Kept = new std::vector<std::string>();`,
  `Kept->emplace_back(100, 'x');` and a 300-iteration loop as the base's.

| path | what |
| --- | --- |
| `base.json.gz`, `head.json.gz` | the base's and the head's records as `benchmark-collect` wrote them (gzip -9n): `ir` (callgrind, K=1), `allocs`, `alloc_bytes`, `retained_bytes` (K=3, N=100/200), the start-up's (`--startup`, K=5) and the hot cases' (`--hot=50`, K=15) `real_time` and `peak_rss`, and `.text` |
| `bench-watch.json` | the base's, as `CppInterOpTests --bench --list-watch` wrote it: the hot rows, the watched functions and the categories |
| `dumps/{base,head}/*.cg.gz` | six of the 368 regions' callgrind dumps the `ir` step kept (`--keep-dumps`), as `bench_record.dump_file()` names them: `IsSubclass`, `IsSubclass(same)`, `E IsSubclass(null)`, `IsEnumType`, `Construct` and `GetFunctionAddress_str` |

The steps, from a directory with the two checkouts as `base/` and `head/`
(`BENCH` is `build/unittests/CppInterOp/bin/Release/CppInterOpTests
--bench`):

```
measure.py --counter callgrind --repetitions 1 --keep-dumps DIR ...
measure.py --counter alloc --repetitions 3 ...
measure.py --counter time --repetitions 5 --process-name start-up \
  --command "head/$BENCH --startup" --text-of head/build/lib/libCppInterOp.so ...
measure.py --counter time --repetitions 15 --process-name "hot cases" \
  --command "head/$BENCH --hot=50" ...
collect.py --inputs "$RUNNER_TEMP/record-*.json" ...        # head.json
collect.py --inputs "$RUNNER_TEMP/base-record-*.json" ...   # base.json
```

each with `--command "head/$BENCH"`, `--base-command "base/$BENCH"` and
`--env-label z840-x86_64-u2404-r1`, as the job's steps pass them.
