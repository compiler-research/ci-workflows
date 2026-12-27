# Checking that tests observe the change

`actions/observes-change` answers one question about a pull request:
can the tests it adds or edits fail without it? A test that still
passes with the change's functional hunks reverted is not evidence
about that change, however much code it executes. Coverage cannot
tell the two apart; running the test against the tree without the
change can.

It started in clad, where a sample batch showed seven of eight new
tests executing a one-line patch that only two of them could
observe. This is that action, shared, with gtest and pytest next to
clad's lit.

## What it does

On a pull request, each participating CI row:

1. **Reverts** everything the change does outside its tests and
   `.github/` -- with a reverse patch against the base GitHub merged
   the pull request into (the merge commit's first parent), so files
   the change adds or deletes go too -- before configuring. A touched
   test another row of the same run has already seen fail is left
   out (see [Measuring a test once](#measuring-a-test-once)); a row
   left with nothing to measure does not revert at all.
2. **Builds and runs** only the touched tests against that tree,
   and records, per test, whether it ran and whether it still
   passes.
3. **Restores** the change and rebuilds incrementally: the build
   directory is the same, so only what the change touches is
   rebuilt.
4. Asks the **mirror question** of each test that passed at
   baseline but existed before the change: does its pre-change form
   fail against the change? If it does, the edit is one the change
   forced, which belongs with it.
5. Uploads a verdict as an artifact.

A job that needs the rows then combines the verdicts. A test counts
as observing the change if it failed at baseline on **any** row: a
defect can be invisible everywhere but under valgrind or a
sanitizer. The check fails only for a touched test that ran
somewhere, failed nowhere, and whose pre-change form, if it has one,
passes with the change too.

Nothing is measured unless the change touches both tests and
functional code: tests that pin existing behavior are expected to
pass.

## What a test is

| runner   | a test is                                              | it is run with |
| -------- | ------------------------------------------------------ | -------------- |
| `lit`    | a test file the change touches                         | `lit -v --show-unsupported <obj-root>/<file>` |
| `gtest`  | a `TEST`, `TEST_F`, `TEST_P`, `TYPED_TEST` or `TYPED_TEST_P` whose body (from the macro to its closing brace) the change adds or edits | the binary that lists it, `--gtest_filter=<every instance>` |
| `pytest` | a `test*` function, or `test*` method of a `Test*` class, whose body or decorators the change adds or edits | `<pytest-command> <node id>`, one process per test |

A gtest test or suite named `DISABLED_...` is not counted: gtest
never runs it unless asked to, so no row could report on it.
A gtest test whose code the change leaves as it was, editing only its
comments or layout, still counts. If it is then blind, the verdict says
so, at the line of that edit: move the edit out of the change, or label
the pull request `no-baseline-check`. String literals count as code,
since test sources embed C++ in them.

Each test runs in a process of its own, so one that crashes does not
take the others with it. What each outcome means:

| outcome at baseline | lit | gtest | pytest | counts as |
| ------------------- | --- | ----- | ------ | --------- |
| fails | FileCheck mismatch (`CHECK`), compile error (`COMPILE`), other (`FAIL`) | assertion (`ASSERT`), crash or abort (`CRASH`), sanitizer report (`SANITIZER`), hang (`TIMEOUT`) | assertion (`ASSERT`), setup error (`ERROR`), crash (`CRASH`), hang (`TIMEOUT`) | observes the change |
| passes | | | | does not, on this row |
| not run | `UNSUPPORTED` | `GTEST_SKIP`, or in no binary built here | skip, xfail | no evidence either way |
| does not build | -- | its source does not compile at baseline | its module, or a conftest, does not import at baseline | no evidence, reported apart |

A gtest binary is all or nothing: one source that does not compile
-- typically a new test calling an API the change adds -- would
leave every other test in it unrun. So the baseline build sets such
a source aside (its pre-change form, or an empty file for a new one)
and builds again; its tests are reported as `UNBUILT`, the rest are
measured. That is why `rebuild-command` should keep going past a
failing source (`-- -k 0` with ninja).

gtest and pytest run a test outside the project's own harness. A
failure there can come from the environment rather than from the
missing change, so after the rebuild each test that failed at
baseline is run once more, with the change: one that fails then too
is not counted. (lit runs a whole file through the project's own lit
configuration, and keeps clad's behavior.)

For gtest the binaries come from ctest by default, each run in the
directory and with the environment ctest would give it, because a
test can depend on both. `gtest-binaries` names them instead.

## Wiring it

Three modes, at three points:

```yaml
jobs:
  build:
    permissions:
      contents: read
      actions: read           # the other rows' verdicts
      pull-requests: read     # the labels, as they are now
    steps:
      - uses: actions/checkout@v6
        with:
          # The merge commit and its parents: the base is one of them.
          fetch-depth: ${{ github.event_name == 'pull_request' && 2 || 1 }}

      # Before configuring, so that the build system sees the baseline.
      - uses: compiler-research/ci-workflows/actions/observes-change@<sha>
        if: github.event_name == 'pull_request'
        with:
          mode: revert
          runner: gtest
          test-dirs: unittests
          functional-dirs: lib include
          # The row's artifact is observes-change-<platform>: with it, the
          # row can tell its own verdict from the other rows'.
          platform: ${{ matrix.name }}

      - ...configure build/ ...

      # Builds the tests at baseline (gtest), runs the touched ones,
      # restores the change, rebuilds, asks the mirror question.
      - uses: compiler-research/ci-workflows/actions/observes-change@<sha>
        if: ${{ !cancelled() && env.observes_check == '1' }}
        with:
          mode: check
          platform: ${{ matrix.name }}
          build-dir: build
          rebuild-command: cmake --build build --target UnitTests -- -k 0

      - uses: actions/upload-artifact@v4
        if: ${{ !cancelled() && env.observes_check == '1' }}
        with:
          name: observes-change-${{ matrix.name }}
          path: observes/
          overwrite: true       # a re-run of the job uploads it again

      - ...build and test as usual, in the same build/...

  observes-change:
    name: Tests observe the change
    if: ${{ !cancelled() && github.event_name == 'pull_request' }}
    needs: [build]
    runs-on: ubuntu-latest
    permissions:
      contents: read
      actions: read           # the jobs that sent no verdict
      pull-requests: read     # the labels, as they are now
    steps:
      # To find the touched tests itself, so that no verdict at all
      # fails when there were some.
      - uses: actions/checkout@v6
        with:
          fetch-depth: 2
      - uses: actions/download-artifact@v4
        with:
          pattern: observes-change-*
          path: verdicts
        continue-on-error: true
      - uses: compiler-research/ci-workflows/actions/observes-change@<sha>
        with:
          mode: verdict
          verdict-dir: verdicts
          # The same selection as in revert mode.
          runner: gtest
          test-dirs: unittests
          functional-dirs: lib include
```

`revert` sets `observes_check=1` in the environment when there is
something to measure, so every later step can be gated on it. The
selection inputs (`runner`, `test-dirs`, `test-suffixes`,
`functional-dirs`, `functional-suffixes`) are read in revert mode and
kept for check mode, and read again in verdict mode, which has no
row's to read; the run inputs (`build-dir`, `rebuild-command`,
`lit-*`, `gtest-binaries`, `pytest-*`, `timeout`) are read in check
mode. `action.yml` lists them all, with each runner's defaults.

For lit, the build step itself builds the baseline and `check` runs
lit against it, as in clad; `lit-obj-root-key: clad_obj_root` points
it at the tree clad's lit site config names. For pytest there is
nothing to build for the tests themselves: build the project after
`revert`, and give `pytest-command` and `pytest-cwd`.

Without a checkout of the merge commit with its parents the verdict
job still decides, but a run in which no row reported is then
indistinguishable from one with nothing to measure, and passes. A run in which the rows legitimately do not run
-- clad's runs on a `labeled` event -- should leave the checkout out
(`if: github.event.action != 'labeled'`).

The restore step runs whenever the job was not cancelled, including
after a failed baseline pass: a tree left reverted would make every
later step test the baseline and report it as the change.

## Measuring a test once

One row that sees a test fail at baseline is enough for the verdict.
So before it reverts, a row lists the verdict artifacts
(`observes-change-*`) the other rows of the same run have uploaded,
and leaves out every touched test one of them ran and saw fail
against the same base. It still measures every test no row has seen
fail yet, and records each one it left out as not rechecked, with the
row it relied on. Rows that get there together find nothing and
measure everything, as without this; a row that gets there after
another has can skip its baseline build altogether.

Reading the artifacts takes `actions: read` and is bounded: at most
three pages of the listing and 50 downloads, none started after 90
seconds. Any error -- a token without the permission, an API
failure, an artifact that is not a verdict -- measures everything,
with a warning. Only a test a row ran
and saw fail counts; one that row itself left to another does not,
and neither does the row's own verdict from an earlier attempt.

`skip-observed: false` turns this off for every pull request; the
`full-baseline` label (`full-label` renames it) for one, so that
every row measures every touched test from then on: add it and re-run
all jobs. Without `platform` in revert mode it is off too.

## Opting out

Some changes have no baseline to measure against. One that moves the
supported LLVM window is the clearest: reverting it leaves the row
built against a version without a supported clang, and cmake stops
before a test can run. Such a pull request carries the
`no-baseline-check` label (`skip-label` renames it).

Labels are read from the pull request as it is now, not from the
event that started the run, which a re-run keeps; so adding a label,
or removing it, and re-running is enough. Only when they cannot be
read is the event used, with a warning.

## Pull requests already open

A `pull_request` run uses the workflow files of the merge commit --
the pull request merged into its base as the base is now -- so once
the wiring lands on the base branch, an open pull request picks it up
at its next push, or when it is closed and reopened, with no rebase.
Re-running an earlier run does not: a re-run keeps the commit of the
run it repeats.

## Reading the verdict

The job summary has a table of every touched test and how many rows
saw it fail -- `observes the change on 1/1 (+6 not rechecked)` when
six rows relied on the one -- followed by what needs a reviewer's
eye. Above the table it says when rows left checks to another --
"6 check(s) skipped as already observed elsewhere; add the
`full-baseline` label and re-run all jobs to re-check on every
platform." -- and which rows ended without succeeding and sent no
verdict. Re-running only the failed jobs would leave the rows that
skipped as they were.

No verdict at all, when the verdict job finds touched tests in the
change, fails the check: every row stopped before its baseline pass.
Fix the rows and re-run them, or label a change that has no baseline
`no-baseline-check`.

The sections:

- **Evidence from a single platform.** One row and no other is what a
  defect confined to that row's configuration looks like -- and what
  a flake looks like.
- **Gating edited.** A lit test whose `REQUIRES:` / `UNSUPPORTED:` /
  `XFAIL:` the change edits passes at baseline as expected; that is
  not evidence either way.
- **Adaptations the change forced.**
- **Do not build without the change.** A test of a new API.
- **Fail with the change as well.** Broken on those rows, or run in an
  environment its harness does not give it.
- **Not run by any platform reporting here.**
- **No platform saw these fail with the change reverted.** These fail
  the check: either the shape they use does not reach the changed
  code, or they pin behavior the change does not affect, in which
  case they belong in a commit of their own.

`observes-change-summary.json` records the per-platform matrix.
Accumulated across pull requests, a test that is never the only one
to fail is a candidate for merging into another -- a claim about
defects caught rather than lines executed.

## Limits

- A test is matched to the change by its body. An edit to a helper
  the tests share, outside any test, selects no test.
- A gtest body is read through the first branch of each conditional
  in it: where each branch opens the test under its own head, both
  heads get the one body.
- For gtest, a source the baseline cannot compile is set aside
  whole, so every touched test in it is `UNBUILT`, including ones
  that would have compiled.
- The mirror question for gtest rebuilds the binary twice: once with
  the pre-change sources, once back.
- Linux and macOS only: the steps are bash.
- A test the other rows left to one row rests on that row alone. If
  that row is re-run and no longer sees it fail, the others have not
  measured it; re-run them, with the `full-baseline` label to be
  sure.
- Which rows sent no verdict is matched by name -- a row's job name is
  taken to be its `platform` -- and a row is a job with every step the
  rows that reported have in common. When no row reported, the failure
  names every job that did not succeed instead.

## Testing it

```bash
cd actions/observes-change
python3 -m unittest discover -p 'test_*.py' -v
```

The end-to-end tests build small git repositories, revert their
change the way `revert` does, and run each runner against a fake
lit, gtest binary and pytest, so they need nothing but git and bash.
The bash helpers are run the same way, the base on a clone of depth
2 of a merge commit.
