# Benchmarks: measure, collect, compare

Three composite actions measure a pull request's base and head in one job
and report the difference as the Perf line of the pull request's status
comment ([ci-status](ci-status.md)), with no service and no credential
beyond the caller's `GITHUB_TOKEN`; a fourth stores a nightly's
records. The design is the run-record schema v1 RFC; this page is its
user's guide.

| action | what it does | permissions |
| --- | --- | --- |
| `benchmark-measure` | runs a command K times under one counter, base and head interleaved, and writes run records | `contents: read` |
| `benchmark-collect` | merges the run records of one commit into one | none |
| `benchmark-compare` | compares the two records row by row; writes the `benchmark-report` artifact and the step summary | `contents: read`, `pull-requests: read` |
| `benchmark-publish` | appends a [nightly](#nightly)'s records to the `benchmark-results` branch | `contents: write` |

All four use Python's standard library only; `benchmark-measure` also
builds `bench_region.c` with the system's `cc`.

## The reusable workflow

`.github/workflows/benchmarks.yml` is the whole job: a caller names a
CMake preset that configures and builds one side, and the command that
runs its cases.

```yaml
benchmarks:
  if: github.event_name == 'pull_request'
  uses: compiler-research/ci-workflows/.github/workflows/benchmarks.yml@main
  permissions: {contents: read, pull-requests: read}
  with:
    llvm-version: '23'                        # setup-llvm, optional
    llvm-flavor: noasserts                    # LLVM without assertions
    cmake-preset: benchmarks                  # configure and build preset
    bench-command: build/bin/CppInterOpTests --bench   # the measured regions
    startup-args: --startup                   # optional: the start-up process
    hot-args: --hot=50                        # optional: the hot cases' time
    watch-file: build/bench-watch.json        # optional, the base's is used
    text-of: build/lib/libCppInterOp.so       # optional: a .text row
    check-mode-file: build/include/CppInterOp/Config.h   # optional
    check-mode-macro: CPPINTEROP_ENABLE_ABI_BREAKING_CHECKS
    layouts: 4                                # optional: red rows on 4 other layouts
```

It checks out the merge commit and the base it was made on (the merge
commit's first parent), builds both (`cmake --preset` and `cmake
--build --preset` in each checkout, with ccache as the compiler
launcher; the preset reads setup-llvm's `LLVM_DIR` and `Clang_DIR` from
the environment), measures them (callgrind, allocations, the start-up's
and the hot cases' time), merges the records
and compares them with the base's `thresholds`, `renames` and watch file
(by default `.github/benchmarks/thresholds.json` and `renames.json`), so
that a pull request's edit of them applies from the next one on ([what
the gate is](#what-the-gate-is)). A head that does not build, or whose
step records nothing, fails the job, with the last lines of the run's
stderr in the log: a benchmark that crashes is not a clean comparison. A
base without the preset (the pull request that adds it), or that does
not build, is not the pull request's doing: the head runs alone, and
the Perf line says "not measured" and why; so does a base that runs
and records nothing in every step. A base step that records nothing (a
crash under valgrind only, say) gives a warning; a metric the base
recorded none of is "not measured (the base recorded none)", and the
rows of a metric it recorded in another step are n/c. With
`check-mode-file`, a side whose header defines `check-mode-macro` to 1
has its checks on; when base and head differ, their costs are not
comparable, nothing is measured, and the Perf line says "not measured:
the check mode differs between base and head". The actions come from the
commit of ci-workflows that the caller's `uses:` names
(`job.workflow_sha`), as ci-status's do. The job needs a `pull_request`
event and fails on any other ([nightly](#nightly) aside); it takes two
builds and a callgrind run of every case, so the caller's workflow
should cancel a superseded push (`concurrency` with
`cancel-in-progress`).

A caller that requires [`actions/all-passed`](../actions/all-passed)
lists the job under its `ignore:` (e.g. `ignore: benchmarks / *`):
all-passed fails on a job it does not wait for that is still running or
failed, and a report-only benchmarks job must not block a merge. A
repository that gates (`gate` in thresholds.json) wants the opposite:
it puts the job in all-passed's `needs` instead, or requires the
`benchmarks / benchmarks` check in its branch protection, or the gate
never blocks a merge.

## Where it runs

Two inputs of the caller pick the machine and name its records; empty,
the job runs on GitHub's `ubuntu-24.04`:

- `runs-on`, the runner's labels as JSON, e.g.
  `'["self-hosted","bench"]'`;
- `env-label`, the run records' `env`, e.g. `dell-bench-u24.04-r1`. A
  run record's `env` is a lower-case letter or digit, then up to 39 of
  `a-z`, `0-9`, `.`, `_`, `-`.

Set and change the two together: without `env-label`, a self-hosted
runner's records are filed under GitHub's label. They are inputs, not
configuration variables, because GitHub passes no configuration
variables to a pull request from a fork (its docs say so of secrets
only; community discussion 44322).

A self-hosted benchmark runner must be Ubuntu 24.04 x86_64 with sudo,
python3, git, cmake, a C/C++ compiler and zstd. Both sides of a
comparison always run in the same job on the same machine. The runner
runs pull requests' code, forks' included: turn on "Require approval for
all external contributors" and limit the runner to the benchmarking
repositories (a runner group with "Selected repositories" and "Allow
public repositories", or the Default group if that is all there is,
which every repository of the organization can use unless restricted). A
called workflow reaches only self-hosted runners available to the
caller, and only when both have the same owner. An offline runner or a
wrong label leaves the job queued.

## Which LLVM

`llvm-version` and `llvm-flavor` are setup-llvm's `version` and
`flavor`; `llvm-flavor` is used only with `llvm-version`. Pass
`llvm-flavor: noasserts`: llvm-release's recipe with assertions off
([`llvm-release-noasserts`](../recipes/llvm-release-noasserts), LLVM 23
on ubuntu-24.04 x86_64, the benchmark runners' platform), built from
release/23.x on its own publish day, so not necessarily at the
llvm-release cell's commit; both sides of a comparison use the one. The
default flavor, kept so that a caller's numbers do not move unasked, is
the llvm-release cell, which has LLVM's assertions on, and with them
LLVM's ABI-breaking checks; a project that includes LLVM's
HandleLLVMOptions compiles its own code with `-UNDEBUG` too.

An assertion costs instructions that the users' builds do not run. On
such an LLVM a comparison charges a pull request for them, or hides what
it costs behind them: reproducing this job on CppInterOp #1251 over the
assertions cell missed 2 of its 5 known instruction-count regressions
and showed 2 rows red that are green without assertions; on an LLVM 23
without assertions it found all 5.

A flavor changes the cost of every row: change `env-label` with it (e.g.
`-r1` to `-r2`), so that no series of records mixes the two LLVMs.

## Reading the Perf line

```
- **Perf:** instructions per call: 1 of 370 rows slower, 312 faster, 56 unchanged, 1 not comparable · 1 row allocates more · ⚪ ` libCppInterOp.so ` +3 KiB (+0.0%, ≤ 4 KiB) · peak memory +0.5% ` hot cases `, +0.8% ` start-up ` (≤ 2%) — vs `0fe430d` on `gh-ubuntu-24.04-x86_64-r1` · [history](…) · accept: ` /ci perf accept GetFunctionAddress_str ` or `/ci perf accept all` · [run](…) · [?](…)
  <details><summary>1 slower row, 1 row allocates more</summary>
  - 🔴 ` GetFunctionAddress_str ` +3.6% (+124 instructions per call): the project's code +118, clang/LLVM +6; ` Cpp::GetFunctionAddress ` +96; allocations 1 → 2 per call
  </details>
  <details><summary>Classes, processes, watched functions</summary>
  - instructions per call by class: ` reflection ` 🔴 1 🟢 207 ⚪ 9 · …
  - ` hot cases `: RSS 114.3 ± 0.2 → 114.8 ± 0.2 MiB (+0.5%, ≤ 2%) · time 2.93 ± 0.02 → 2.91 ± 0.02 s (-0.6%, ≤ 10%)
  - ` start-up `: RSS 56.5 ± 0.3 → 57.0 ± 0.2 MiB (+0.8%, ≤ 2%) · time 25.1 ± 8.8 → 28.2 ± 7.2 ms (+12.7%, runs overlap)
  - time ⚠ 2 moved > 10% (🔥 > 5%)
  - watched functions: 1 of 20 moved
  - 🔴 ` Cpp::GetFunctionAddress ` in ` GetFunctionAddress_str `: 3,410 → 3,528 inclusive (+3.5%), 412 → 530 self instructions per call
  - rebuild noise not measured yet
  </details>
```

Each row is one benchmark (a name) and one metric, base against head,
both built and run in the same job.

- **instructions per call** are counted by Valgrind's callgrind: exact and
  repeatable, not a timing. They are the gating metric: a path that runs
  more instructions is slower on every machine, and the count does not
  depend on how busy the runner was.
  **allocations per call** count `malloc` and friends inside the region;
  **retained bytes per call** are what a call keeps allocated: the live
  bytes at the region's end minus at its start, from the same counter;
  **.text size** is the library's code size.
- **The line** counts the rows of instructions per call: slower (🔴,
  new), faster (🟢), unchanged (⚪) and not comparable; then the rows
  that allocate more, the change of `.text` size against its rule and
  each process's peak memory against its threshold; a clause with
  nothing to say is left out. Two folds under it hold the rows: the
  slower ones and those that allocate more, at most 8 of them named
  ("…and 2 more slower rows"), and the rest (classes, processes, time,
  watched functions); a fold title counts accepted rows apart ("3 slower
  rows (2 new, 1 accepted)"). The line ends with the command that
  accepts the worst new 🔴 row, ready to copy.
  **[history]** links the [dashboard](#nightly), for a repository it
  reads (compiler-research's and vgvassilev/clad), and each row's name
  in the folds links its row there.
- **Categories**, in the second fold ("instructions per call by class:
  `reflection` ⚪ 219 · `lookup` ⚪ 26 · `AST mutation` 🔴 1 ⚪ 50 ·
  `generation` ⚪ 72"), count the rows of each category the repository
  gives its cases (`categories` in bench-watch.json): new and accepted
  🔴 apart, and n/c; each category can have its own thresholds.
  CppInterOp's are the classes of its API, by the rule of its error
  model (a function that mixes them is classified by its worst case):
  - **reflection**: questions about what exists (predicates, getters,
    list lookups); bare metal: 1% and any further allocation is 🔴.
  - **lookup**: reflection lookups by name that can miss; as reflection.
  - **AST mutation**: reflection that changes the AST (completes a class,
    instantiates, declares implicit members, forces a definition); 2%.
  - **generation**: compiles, instantiates, JITs, links, loads,
    constructs, destroys, calls or evaluates, and the interpreter's
    lifetime, paths and streams; long operations: 2%.
- 🔴 the row got worse beyond its threshold: more than 2% more
  instructions (and every head run above every base run), more than half
  an allocation per call more, or more than 4096 B more `.text`. Look at
  where it moved, in the first fold, fix it, or, if it is the price of
  the change, accept it. A row of a gating metric that the base has and
  the head does not
  ("not in the head") is 🔴 too: a case that stops being measured must
  not pass the gate; accept it if the case went on purpose.
- 🟢 better beyond the same threshold. ⚪ neither. **n/c** not
  comparable: the row is missing on one side, or a side measured 0.
- **accepted**: a 🔴 row the repository's CI users accepted with
  `/ci perf accept` ([bot commands](bot-commands.md)); it is counted
  apart, by who accepted it and in which comment ("0 of 370 rows slower
  (5 more accepted: 3 by `alice` [comment](…), 2 by `bob` [comment](…))";
  in the fold, "accepted `Row` by `alice` ([comment](…))"), and does not
  fail the check while it rises no further than it had when it was
  accepted plus one threshold (2% more instructions, half an allocation
  per call, 4096 B); beyond that it is new again. Who accepted a row
  comes from the bot's state, never from the report; a row accepted
  before the bot kept it is "not attributed".
- **not measured**: the line says why: the check mode differs between
  base and head (nothing is measured), the base has no benchmarks (the
  pull request adds them), or the base did not build or recorded
  nothing. There are no rows then. **… not measured (the base recorded
  none)** names the metrics that the head recorded and the base did not
  (a callgrind or alloc step that crashed on the base only): they have
  no rows, and a warning in the log says so; their gate does not judge
  the pull request. The two time steps share their metrics: one of them
  that crashed on the base only leaves its rows n/c.
- **no report for `abc1234`**: the run finished without a report of
  its head (the job was skipped or failed early); a repository that
  turns benchmarks off with `BENCHMARKS_DISABLED` leaves `perf` out of
  ci-status's `show`, so there it means a misconfiguration. **no valid
  report**: an artifact that does not read, a report of another commit,
  or one whose base is not in the base branch ([ci-status](ci-status.md)).
- **Where it moved**, in the first fold, for each 🔴 row: the
  change in instructions per call by where they ran. **the project's
  code** is the project's own library, all of it, not only what the pull
  request changed, but for **clang/LLVM**: the functions in it whose
  qualified name (return type and template arguments aside) starts with
  `clang::` or `llvm::`. The split is by namespace, not by what was
  linked: a template of LLVM's instantiated in the project's code is
  LLVM's, and code inlined into the project's functions is the
  project's.
  **libstdc++**, **libc** (with the dynamic loader) and **other** (code
  JIT-compiled at run time among it) are the rest. Then the two
  functions that changed most, by name: all instantiations of a template
  add up, and a lambda counts under its function; one not of the
  project says how often a call of the row calls it, base → head ("1 →
  3 calls"). A row's allocations follow when they rose too; those of
  rows not listed (only allocating more, or past the first 8) close the
  first fold.
- **Watched functions**, in the second fold whenever the repository
  watches some ([hot rows](#hot-rows-and-watched-functions)): "watched
  functions: 3 of 20 moved", and those 🔴 or 🟢, each function in each
  hot case, base → head, its inclusive instructions per call (with what
  it calls) and its self ones (its own code). 🔴 beyond the case's
  instructions threshold: the hot one, 1%, or its category's where that
  is stricter. The job summary lists all of them; "not in the head's
  dump" there means the compiler inlined it, or the case no longer calls
  it. 🔥 marks a hot row in the summary.
- **time** and **RSS** are shown as mean ± standard deviation over the K
  runs of each side, base → head. They are never 🔴 and never fail the
  check: on a shared runner they move with the machine. A ⚠ marks a
  move beyond the threshold, 10% for time and 2% for peak RSS
  (`thresholds.json`), when also the two sides' runs do not overlap
  (every head run above, or below, every base run); "runs overlap" says
  that a large move of the mean was within the runs' own spread. "time ⚠
  3 moved > 10% (🔥 > 5%)", in the second fold, counts the benchmarks'
  rows of time, a hot row's beyond its own threshold; "peak memory" on
  the line gives each process's change of peak RSS, and the second
  fold its lines (` start-up `), with the whole process's wall time. ⚠
  is worth a look when it repeats on a re-run; it is never a verdict.
  They are compared only when both records say the machine was
  `exclusive` ([Nightly](#nightly)); otherwise "time and RSS not
  compared: the machine was shared" (the job gate gave up waiting), or
  "… the machine's state was not recorded" (no gate wrote it), takes
  their place. A run that timed nothing says nothing of the machine.
- **layout-sensitive**, with `layouts`: rows that were 🔴 on the first
  run and whose change, measured again on other layouts, depends on the
  layout ([layout-sensitive rows](#layout-sensitive-rows)). A fold of
  their own names them with the range of their change ("⚪~ ` IsAllocator
  ` -44.5…+167.7% on 4 layouts"); a 🔴 row that was measured on them
  gives its range too.
- **rebuild noise not measured yet**, in the second fold: there is no
  nightly yet, so every row is judged by the plain rule, more than 2%
  ([rebuild noise](#rebuild-noise)).
- **[run]** links the run, whose compare job's summary has every row.

To look at one row in depth (cache misses included), run the harness on
it under `valgrind --tool=callgrind --cache-sim=yes` locally; cache
behaviour is not part of the Perf line.

## Rebuild noise

The same source of main, built twice, moves some rows: two builds in two
build directories differ by up to 20% instructions on single rows (code
layout, hash-table probes, the loader's path), which no repetition
removes. On compiler-research/CppInterOp#1251, `GetDeallocationIndexes`
+2.7% was such a row: rebuilding main moves it ±6.3%.

A row's rebuild noise will be the largest difference between two builds
of one commit over the last nights, from the [nightly](#nightly), which
builds main a second time and gives that build's record
`provenance.role: rebuild`. The reading of those records in
`benchmark-compare` comes in a later change. Until then every row is
judged by the plain rule, more than 2%, and the Perf note says "rebuild
noise not measured yet", without a warning: a red row can be such a
row.

## Layout-sensitive rows

Where the heap and the stack start changes some rows' counts: a hash of
pointers probes another number of times, `malloc` walks other bins.
Two builds of one commit, or one build run in two environments, then
differ by tens of percent on such a row, both ways, whatever a pull
request changed. On the pair of compiler-research/CppInterOp#1251, one
run a side gave 6 to 12 🔴 rows depending on the layout; 5 were real.

With the workflow's `layouts: K`, the tests of the 🔴 instructions rows
run again, base and head, on K other layouts each: the harness runs the
tests `BENCH_FILTER` names (`:`-separated) alone, on the layout of
`BENCH_LAYOUT=<seed>` (seeds 1 to K), and `benchmark-measure` lengthens
the environment by 173 bytes per seed, which moves the stack. The 2K
runs go min(2K, cores) at once; the memory of 8 callgrind runs at once
on the Dell has not been measured yet. `layouts` is 0 to 8. For each
re-measured row, with d its change on each layout, m their median, s
their range (max − min) and T the row's instructions threshold:

- s ≤ max(T, |m|/2): the change does not depend on the layout, and m
  is judged: 🔴 above T, 🟢 below −T, else ⚪;
- otherwise the row is **layout-sensitive**: ⚪, never 🔴, shown with
  its range and, as a 🔴 row, where its instructions moved on the
  first run.

So a change smaller than about twice a row's range across layouts is
not shown 🔴: DetectResourceDir, whose range was 5.6% on #1251's pair,
goes 🔴 only from about +11%. The fold of layout-sensitive rows says so
and gives each row's change by origin and its top functions; whether
the project's code got dearer is for the reader to judge there (that
split is by namespace, and clang is linked into the project's library,
so it is no verdict).

A row missing on a layout (its run failed) keeps its first run's
verdict. Rows that were not 🔴 are not measured again. The bench
command must read `BENCH_FILTER` and `BENCH_LAYOUT`, and both sides'
watch files must have `"tests"`, each test's gtest name (no `:`) and its
rows; without them on either side, the step says so and the rows keep
their first verdict.

On CppInterOp, the rule was checked on six layouts a side of #1251's
pair: any 4 of them keep its 5 real 🔴 rows 🔴 and give no false 🔴 (15
subsets); 3 gave one false 🔴 in 20 subsets, 2 several. Through the
workflow with K = 4, that pair goes from 12 🔴 rows to its 5 real ones,
for 2 minutes more on 9 tests (z840, 56 cores, 8 runs at once; a
4-vCPU runner takes longer), and main against its own rebuild from 6 🔴
rows to none. A real regression in a path that depends on the layout,
smaller than twice its range, is reported layout-sensitive, not 🔴.
What the layouts do not move, code layout among it, they cannot tell
apart.

## Nightly

With `mode: nightly`, on `schedule` or `workflow_dispatch`, the same
job measures the run's commit against itself. `head/` is built as a
pull request's head is; `rebuild/`, a second checkout of the commit, is
built without ccache, in a directory whose name has another length, so
that the two libraries are two independent builds of one source. The
difference between their rows is the rebuild noise. On CppInterOp
(c7a6f38 with its benchmarks preset, z840), the 369 instruction rows of
two such builds differ by more than 1% on 14 rows, 2% on 9 and 10% on 3
(IsAllocator +29%, IsDeallocator −25%, GetReferencedType −19%); a second
build from the shared ccache, in a directory of the same length, gives
the same code, its paths aside, and no difference on any row: it would
measure nothing. The cold build costs about 2 minutes at 16 jobs
there. The rebuild's record has `provenance.role: rebuild`. Both records
name `llvm-recipe` (setup-llvm's cell key), `cxx` (`$CXX --version`, or
`c++`'s) and `cpu`; a change of `llvm-recipe` or `cxx` starts a new
segment of the history, which is how an LLVM upgrade shows. A nightly
times every case, 5 runs a side interleaved, instead of the hot cases
alone; it compares and annotates nothing, and uploads the two records
as the `benchmark-records` artifact (7 days), which the caller's
`publish` job stores.

On the Dell, the job gate writes `GATE_EXCLUSIVE=1` to
`/tmp/job-gate.state` when a benchmark job has the machine to itself,
and 0 when it waited too long and runs next to other jobs; the gate
clears the file at the start and the end of each job. The job records
it as the records' `provenance.machine`, `exclusive` or `shared`;
anything else (no gate, a hosted runner) records none. Time and RSS
count only from an `exclusive` machine: `benchmark-publish` stores a
nightly's records without them otherwise, with the instruction and
allocation counts, which do not depend on the load, and a pull
request's comparison drops them the same way ([reading the Perf
line](#reading-the-perf-line)).

```yaml
on:
  schedule: [{cron: '30 2 * * *'}]
  workflow_dispatch:
jobs:
  benchmarks:
    uses: compiler-research/ci-workflows/.github/workflows/benchmarks.yml@main
    permissions: {contents: read, pull-requests: read}
    with:
      mode: nightly
      # the pull request job's other inputs, unchanged
  publish:
    needs: benchmarks
    runs-on: ubuntu-24.04
    permissions: {contents: write}
    concurrency: {group: benchmark-results, cancel-in-progress: false}
    steps:
      - uses: actions/download-artifact@v8
        with: {name: benchmark-records, path: records}
      - uses: compiler-research/ci-workflows/actions/benchmark-publish@main
        with: {records: records, env-label: dell-bench-u24.04-r1}
```

The two sides must be the pull request job's: the same `runs-on`,
`env-label`, `llvm-version` and preset, or the nightly measures a
different machine or toolchain than the pull requests it is read
against.

**Publishing.** The `publish` job is the caller's, not the reusable
workflow's: a called workflow's jobs get no more than its caller grants,
so a write job in `benchmarks.yml` would need every pull request's call
to grant `contents: write`. It runs on a hosted runner, is the only job
with `contents: write`, and runs no consumer code. `benchmark-publish`
writes only on `schedule`, or on `workflow_dispatch` of the default
branch. It takes the artifact's `head.json` and `base.json`, regular
files and nothing else, checks both (schema 1, the run's commit and
`env-label`, at most 4 MiB and 5000 results each) and writes neither if
one is wrong. A record of no results, a side that did not build, is
left out; a later run of that day can add it. Each record goes to
`records/<env>/<YYYY-MM-DD>-<commit>[-<role>].json` on the
`benchmark-results` branch (the day of the run's first record), the
run's records in one commit by `github-actions[bot]`. The branch is
append-only: a file that is there is never changed, so publishing a run
again changes nothing, and a second run on the same day and commit
keeps the first's records, with a warning. Two writers are serialised
by the push: a push rejected for another writer's fetches the branch
again and retries, at most 5 times, never forced; any other refusal
fails the job, as does the fifth. Records are kept for good; a night of
CppInterOp is two records of about 170 kB, some 13 kB each in git.

**Before the first night**, a maintainer of the repository:

1. creates the branch, empty, from a clone:

   ```sh
   git switch --orphan benchmark-results
   git commit --allow-empty -m 'Start the benchmark results.'
   git push origin benchmark-results
   ```

   Until it exists, `publish` writes nothing and says so: the branch is
   the switch.
2. protects it with a ruleset (Settings, Rules, Rulesets, New branch
   ruleset): target `benchmark-results`, enforcement Active, with
   "Restrict deletions" and "Block force pushes". Leave "Restrict
   updates" off, or the workflow's token cannot append. Anyone with
   write access can still push a record; every reader checks the
   records it reads.
3. adds the caller workflow (above) on the default branch and runs it
   once by hand (Actions, the workflow, Run workflow) to see a night
   through before the schedule does.

## Hot rows and watched functions

A repository names its hot paths in `bench-watch.json`, which
`benchmark-compare` takes as its `watch` input (the base's, as for the
thresholds). Its cases are **hot rows** (🔥 in the summary), judged
stricter, and its functions are **watched**:

| metric | other rows | hot rows |
| --- | --- | --- |
| instructions per call | 🔴 beyond 2% | 🔴 beyond 1% |
| allocations per call | 🔴 above +0.5 | 🔴 at any increase |
| retained bytes per call | shown | ⚠ at any increase |
| time per call (when measured) | ⚠ beyond 10% | ⚠ beyond 5% |

As everywhere, the two sides' samples must not overlap, and only
instructions and allocations can gate. A repository that measures time
per call only for its hot cases (a `time` step with a command that runs
them alone) gets the time rows of those.

For each watched function and each case of its entry, `benchmark-compare`
reads from the kept callgrind dumps (`dumps`, no extra run) the
function's **self** instructions per call (its own) and its
**inclusive** ones (with what it calls). A name without parameters,
`Cpp::GetFunctionAddress`, matches every overload: self adds them up,
inclusive is the largest (the outermost, where one overload calls
another). A function that the compiler inlined has no entry of its own:
the line says "not in the head's dump" and the step warns; watch its
caller, or a helper that is not inlined. A case whose dump was not kept
is "not measured"; without the dumps (no callgrind run), there is no
Watched functions block. Allocations are not attributed to watched
functions: that would need the call stack of every allocation; a hot
case's own rows count them.

`bench-watch.json`, version 1, is the contract between a repository and
these actions; CppInterOp writes it from its `.td`
(`CppInterOpTests --bench --list-watch`; how its regions are added,
renamed and marked hot:
[benchmarks/README.md](https://github.com/compiler-research/CppInterOp/blob/main/benchmarks/README.md)),
other repositories by hand:

```json
{"version": 1,
 "watch": [{"id": "GetFunctionAddress_str",
            "symbols": ["Cpp::GetFunctionAddress"],
            "cases": ["GetFunctionAddress_str",
                      "E GetFunctionAddress_str(miss)"]}]}
```

`id` names the entry; `symbols` are functions as callgrind demangles
them, with or without parameters; `cases` are row names, each a hot row.
An optional `categories` maps up to 8 category names to their rows, each
row in at most one: `{"reflection": ["GetNamed", ...], ...}`; the Perf
line counts them in that order, and thresholds.json's `category` gives
each its thresholds; a category's `real_time` there is what its rows'
time lines say they are held to. An optional `tests` maps each test, by
the name the bench command's `BENCH_FILTER` takes (no `:`), to its rows,
for `layouts` ([layout-sensitive rows](#layout-sensitive-rows)). A
category's name is 1-40 letters, digits, spaces and `._-`, shown in a
code span as every name is; every other name is 1-200 printable ASCII
characters, at most 200 of each. A file that does not check out fails
the step.

## Annotations on the changed functions

In the pull request's *Files changed*, a function it changes gets one
annotation on its changed lines when its cost moved: a warning when it
got dearer, a notice when cheaper. The reusable workflow's step
"Annotate the changed functions" reads the callgrind dumps the job kept
(`actions/benchmark-compare/annotate.py`); there is no further run and no
need for debug info.

- **What is compared.** Git's hunk header names the function each change
  to a C or C++ source (`.c`, `.cc`, `.cpp`, `.cxx`, `.h`, `.hpp`,
  `.hxx`, `.inc`) is in, until an added line that starts a line (no
  indentation, or an attribute such as `[[nodiscard]]`) defines another
  function, as all of a new file's do; a declaration (a `;` before a
  `{`) or a closing brace there ends the function. In each row whose
  head's dump has a function of that name, its inclusive instructions per
  call of the row (with what it calls), base → head. A function the
  row's base dump has not is new in that row (new is decided row by row):
  its whole cost is the change, shown as "new". A name matches every
  overload, and the largest counts, as for
  [watched functions](#hot-rows-and-watched-functions).
- **The threshold.** A row counts when the function moved in it by at
  least 20 instructions per call the way the Perf line judged the row's
  instructions, by its own threshold: dearer in a 🔴 row, cheaper in a 🟢
  one. Of those, the row where the function got dearer most is
  annotated, a warning, else the one where it got cheaper most, a
  notice; the message says how many other rows counted, and which way.
  A function that moved in a ⚪ row (an interpreter's start-up, which
  moved 0.0%), or against its row (dearer in a 🟢 row), is not
  annotated.
- **The limits.** GitHub shows 10 warnings of a step (and, in practice,
  10 notices): the 10 of each that moved most are annotated, once per
  name. New functions are ranked by their own (self) instructions, as
  their inclusive ones count again the new functions they call, and
  take at most 3 of the warnings, so that they do not crowd out the
  changed ones. The step summary's table lists every function named, the
  row that moved most and why it is not annotated. annotate.py finds no
  function name for a change in an operator, or in a file whose name
  git quotes (one with `"` or `\`): these are in neither. For a change in
  a class body, git gives the class's line, which names no function, or
  a function above it, which is then compared in its place. The lines
  are the pull request's head's; one the merge with the base changed is
  not annotated.
- **What it cannot tell.** It names the function, not the edit: of
  several hunks in one function it cannot tell which moved the cost, and
  the annotation spans them all. A function inlined into every caller has
  no cost of its own ("not in the head's dumps"); one the base inlined
  and the head calls is "new". Code no row runs costs nothing on either
  side: an error path without its `E` row, or a trace path that is off;
  no annotation there means not measured, not unchanged. The name is
  git's guess, from the line above the hunk, so a hunk that edits an
  indented first line of a function is given the function before; and
  a function of the same name elsewhere (another class's) matches too. A
  method defined in its class's body, indented, is not named.

Annotations never fail the job: what goes wrong is a warning.

## History dashboard

The nightly records on a project's `benchmark-results` branch
(`records/<env>/*.json`) are drawn by one static page, served from this
repository's GitHub Pages for every project, and by charts a README can
embed:

```text
https://compiler-research.org/ci-workflows/benchmarks/?repo=compiler-research/CppInterOp
```

`?repo=` names the project (by default `compiler-research/CppInterOp`);
it must be a repository of `compiler-research`, or `vgvassilev/clad`,
whose raw files alone the page's content security policy lets it read.
Clad's data lives on `vgvassilev/clad`'s own `benchmark-results` branch;
a caller outside `compiler-research` cannot use the organisation's
self-hosted runners, so its nightly runs on GitHub's, and without a
`bench-watch.json` its rows all show under the class `other`. The page reads the
project's `docs/data/` (and a pull request's `pr/`) from its
`benchmark-results` branch through `raw.githubusercontent.com`, so a
night is shown as soon as it is pushed, with no Pages build. The
workflow `benchmark-dashboard.yml` deploys the page (`site/`) when it
changes on main; a maintainer sets this repository's Settings, Pages,
Source to "GitHub Actions" once. The page keeps only its colour theme in
`localStorage`.

`actions/benchmark-dashboard/dashboard.py` writes the data and the
charts. `benchmark-publish` runs it after it appended a night's
records, before it commits, so that the data and the records change in
one commit; data it cannot make is a warning, and the records are
written anyway. The nightly uploads the base's `bench-watch.json` with
its records (`watch/` of the artifact) for it. It runs no consumer code
and needs nothing but the branch:

```sh
python3 -I actions/benchmark-dashboard/dashboard.py --root <checkout of benchmark-results> \
  --watch bench-watch.json
```

It writes `docs/data/history.json`; per metric the records have
(`ir`, `allocs`, `real_time`) `docs/data/<metric>.json` and one file a
month, `docs/data/<metric>/<YYYY-MM>.json`, which stays the same once
the month is over, so the branch grows by about a night's data a night;
and the README charts `docs/summary.svg` and `docs/class-<class>.svg`,
each with a `-dark` twin. The label is `--env`, by default the newest
main record's. `--watch` is the repository's
`bench-watch.json`: its `categories` are the page's classes (a row in
none is `other`) and its cases are the hot rows. A record that does not
check out, has no real date or is dated after tomorrow is skipped with a
warning naming it: records are kept for good, and one must not break
every later night.

**What it shows.** One night is a UTC date: main's newest record of
that date, the rebuild of its commit (`role: rebuild`) and that date's
reference build (`role: reference`); a date with no record of main
between the first and the last is missed (✗). The page keeps the last
365 nights, from the first of a month. A change of `llvm-recipe` or
`cxx` starts a segment (a dashed line). Per metric, as RFC section 5.2
has it:

- a line per class, the median of its rows' delta against the reference
  window (the 20 nights of the segment ending 50 nights ago, or its
  first 20), with the rebuild noise of the class medians as a grey band.
  Deltas are percent, but allocations per call are a difference: a row
  that goes from 0 to 1 allocation is +1;
- a row's band: `max(T, 5σ)` of the segment's last 20 nights plus the
  largest rebuild noise of those nights, around their median. T is
  `benchmark-compare`'s: 2% for instructions, 0.5 allocations per call,
  10% for time. A row has no band, and no verdict, until its segment has
  20 nights; so a red in a new segment's first 20 nights is drawn at the
  first night with a band, not at the commit that moved it;
- **▲ red**: a row outside its band two nights running, slower, from the
  first of them, for as long as it stays outside; once the rolling
  baseline has taken the step in, the row is within its band again;
- **○ machine moved**: the reference build's row (the median of its
  cases' deltas, against the median of their bands) red, two nights
  running; on such a night, reds the same way are not counted. It has no
  verdict in its own first 20 nights of a segment;
- **↗ drift**: a class's (or row's) current window median against the
  reference window, beyond `T_drift`; it never gates;
- a table of every row: its sparkline, delta now, rebuild noise and
  status (✓ within band, ▲ red, △ slower one night, ▼ faster, ⚪ no
  baseline), and a row's own history with its rolling baseline and band.
  Time has no status (RFC section 5.3): it is history only until A/A
  data gives it a band.

`history.py` computes all of it; the page and the SVGs only draw it. The
data files are version 1, defined by `datafile.py`: the page serves many
projects and trusts none of their branches, so it makes those checks
again on load, and draws nothing of a file that does not hold (another
version, a date that is no date, a number that is no number). A
row renamed in `renames.json` starts a new history here.

**Links.** `#class-<class>` selects a class, `#row-<row name>` (URL-encoded)
opens a row: `…/benchmarks/?repo=compiler-research/CppInterOp#class-lookup`.

**A pull request.** `#pr-<number>` lays a pull request's head-vs-base
numbers over the history, and `#pr-<number>@<head SHA>` one push of it;
they compose with the others: `#pr-1251@<sha>&class-lookup`. The page
reads `pr/<number>/<sha>.json` from the branch through
`raw.githubusercontent.com`, and without a SHA the first
of `pr/<number>/index.json`'s `shas`, the newest. Until the file is
there it says "no results yet" over the history. Raw files are cached
for up to 5 minutes (`max-age=300`): a link with the SHA is never stale,
one without it can show the push before. A pull request's numbers come
from one job on one machine; main's history moves night to night by
each row's band. So each row's delta is read against its band on the
last night: ▲ beyond it (`×64`: 64 times what main moves on its own), ≈
within, ▼ faster beyond it, = unchanged; for allocations that is
`benchmark-compare`'s 0.5 per call at least. The chart puts the class
medians as if it merged after the last night, hollow and dashed, never
as a night and never in a baseline; a row's view shows its step inside
main's band. Time is not read against history: with time shown, the
page says so and draws no pull request. Before the first night the page
shows the pull request's banner and table only, each row's delta
against T.

The file, version 1, is defined by `prfile.py`, whose `check()` its
writer stores through; the page checks it again (numbers, 40-hex SHAs,
names on main's row list, or of 1-120 characters of
`[A-Za-z0-9_ :+<>(),.&*~=!'-]` before the first night):

```json
{"version": 1, "pr": 1251, "title": "...", "sha": "<head, the file's name>",
 "merge_sha": "<the merge commit measured>", "base_sha": "<40-hex>",
 "env_claimed": "dell-bench-u24.04-r1", "env_expected": "dell-bench-u24.04-r1",
 "date": "2026-12-29T10:00Z", "run": "https://github.com/<repo>/actions/runs/<id>",
 "rows": {"GetNamed": {"ir": [1261.2, 1270.0], "allocs": [3, 3]}},
 "accepted": ["GetNamed"], "new_rows": ["NewRow"], "text_size": [91486957, 91490000]}
```

`env_claimed` is the label the pull request's workflow file set, so a
label other than main's nightlies' is a warning, never trusted;
`new_rows` are rows main's list does not have, named but not drawn.

**README charts.** They show the last 90 nights of instructions. GitHub
picks the variant from its theme; `summary.svg` alone also follows the
reader's colour scheme. raw.githubusercontent.com serves them as
`image/svg+xml`:

```html
<a href="https://compiler-research.org/ci-workflows/benchmarks/?repo=compiler-research/CppInterOp"><picture>
<source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/compiler-research/CppInterOp/benchmark-results/docs/summary-dark.svg">
<img alt="Nightly benchmarks: instructions per call by class" src="https://raw.githubusercontent.com/compiler-research/CppInterOp/benchmark-results/docs/summary.svg">
</picture></a>
```

## Run records

`actions/benchmark-lib/run-record-v1.schema.json`, checked by
`actions/benchmark-lib/bench_record.py`:

```json
{"schema": 1, "commit": "<40-hex>", "date": "2026-12-28T10:06Z",
 "env": "z840-x86_64-u2404-r1",
 "provenance": {"cpu": "Intel Xeon E5-2690 v4", "cxx": "gcc 13.3.0",
                "llvm-recipe": "llvm23rel"},
 "load": [53.6, 53.5, 44.8],
 "results": [{"name": "GetNamed", "metric": "ir", "samples": [1261.2]},
             {"name": "libCppInterOp.so", "metric": "text_size", "value": 91486957}]}
```

- `metric` is one of `ir` (callgrind's instructions), `allocs`,
  `text_size` (these can gate), `real_time`, `alloc_bytes`, `peak_rss`,
  `retained_bytes` (never); and the RFC's `instructions` (a hardware
  counter's), `cpu_time` and `cycles`, which no action here produces
  yet: the schema has them so that their producer's records stay schema
  1, and `benchmark-compare` keeps them in its report, without a
  verdict.
- `samples` holds at least 3 numbers, `ir` at least 1 (callgrind gives
  the same count on every run of one binary). `text_size` has one
  `value`; `peak_rss` one `value` or, for its spread, samples.
- `provenance.role` is `reference` (a reference build's series) or
  `rebuild` (a second build of a commit, for the rebuild noise).
- `provenance.machine` is `exclusive` (the job had the machine to
  itself) or `shared` (it ran next to other jobs); without it, the state
  was not recorded. Time and peak RSS count only when it is `exclusive`.
- `.github/benchmarks/renames.json`, `{"old": "new"}`, one hop, joins a
  renamed benchmark's rows.

## The region API

A harness marks what it measures with two functions, declared weak so an
unpreloaded run is a plain run:

```c++
extern "C" void bench_region_begin(const char*) __attribute__((weak));
extern "C" void bench_region_end(long ops) __attribute__((weak));

if (bench_region_begin) bench_region_begin("GetNamed");
for (long i = 0; i < n; ++i) Cpp::GetNamed("B", NS);
if (bench_region_end) bench_region_end(n);
```

Python: `lib = ctypes.CDLL(None); lib.bench_region_begin(b"name")`.
Regions of one name add up, also when another region came between, so a
harness may close the region around each call and keep its set-up
outside. The number of ops comes from `BENCH_OPS` when the harness reads
it (counter `alloc` needs that).

| counter | per op | where |
| --- | --- | --- |
| `callgrind` | instructions of the region's callgrind dump | any Linux with valgrind |
| `time` | `CLOCK_MONOTONIC` ns; and per process, its peak RSS (`VmHWM`) and wall time, under its name (`process-name`, or the command's file name), also for a process that opens no region | Linux |
| `alloc` | (count(2N) − count(N)) / N from two processes, `BENCH_OPS` N and 2N; also `alloc_bytes`, and `retained_bytes` (live bytes at the region's end minus at its start; none when a call frees more than it keeps, as a destructor's case does) | Linux (`LD_PRELOAD`) |

K (`repetitions`) is at least 3, or 1 for `callgrind`. With `keep-dumps:
'true'` (callgrind), each region's dump of the last run is kept for
`benchmark-compare`'s `dumps` input. Peak RSS is read by the preloaded
library at the process's exit: `getrusage` would report the high-water
mark of the Python process that started it. A run that fails, times out
or records no region gives no sample, and the last 20 lines of its stderr
go to the log; a head that records nothing at all fails the step, and a
base that does is a warning (benchmark-compare reports the metrics the
base did not record as not measured).

The preload is set in the measured process's environment only; a child
that inherits it writes lines of another pid, which are dropped. Python
harnesses run with `PYTHONMALLOC=malloc` for `alloc`.

## Thresholds and the gate

`.github/benchmarks/thresholds.json`, all optional:

```json
{"threshold": {"ir": 2, "real_time": 10, "peak_rss": 2},
 "hot": {"ir": 1, "allocs": 0, "retained_bytes": 0, "real_time": 5},
 "category": {"reflection": {"ir": 1, "allocs": 0}},
 "gate": ["ir", "text_size"]}
```

`threshold` is in percent, per metric: `ir` (2), `real_time` (10),
`peak_rss` (2). `hot` is the hot rows' (above): percent for `ir` (1) and
`real_time` (5); allocations and retained bytes per call (0) above which
a row is 🔴, ⚠ (allocations are 🔴 above 0.5 per call by default). A
`category` gives a category's rows the same kinds of thresholds instead
of the defaults; a hot row of a category takes the stricter of each.
Only `gate` metrics (`ir`, `allocs`, `text_size`) fail the job, and only
once a repository lists them: with none, the check is report only. Time
and RSS cannot gate. A run record that does not load fails the job too.
A metric the base did not record at all is not measured, so its gate
does not judge the pull request: the Perf line says "not measured", and
a warning names the gated metric.

### What the gate is

The gate stops an honest regression: a change that costs more than it
should, which its author did not mean. It is no security boundary. The
benchmarks job runs the pull request's code (its build and its
binaries, before the compare step), with the caller's workflow, which is
the pull request's own; a pull request that means to can drop the job,
or change what the compare step reads. Reading the settings from the
base only means that a pull request's edit of thresholds.json, renames
or the watch file applies from the next pull request on. A gate that a
pull request cannot change would run the compare step in a job of its
own, which gets only the records, as an artifact, and its settings from
a trusted checkout; no caller needs that yet.

`benchmark-compare` reads the accepted rows from the pull request's status
comment with its `token` (the job's, `pull-requests: read`); it takes
only the comment the bot wrote, whose hidden block only the
[bot-commands](bot-commands.md) job writes them to. If the comment cannot
be read, no row is accepted, with a warning.

## Kill switch

`vars.BENCHMARKS_DISABLED == '1'`: the reusable workflow's job does
nothing; a repository that uses the actions in a job of its own gives it
`if: vars.BENCHMARKS_DISABLED != '1'`, and the ci-status caller leaves
`perf` out of `show`.
