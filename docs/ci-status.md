# The CI status comment

`.github/workflows/ci-status.yml` keeps one comment on a pull request about
how its CI ran, edited in place: GitHub notifies no one of an edit. It
names the commit it describes, when it was last updated, and links the pull
request's checks, where pass and fail are. Below that come what the latest
push changed and the latest note of each kind, in a fixed order; a note
from an older push says which (_since 65ec81f_), as notes are recorded only
when they change. Folded below, every push with the notes it brought:

- **Changes**: a link to what changed since the build the comment last
  recorded, which spans several pushes when a status run was missed. When
  the base did not move, GitHub's comparison of the two heads. After a rebase, that
  comparison would show everything the base gained, so the link goes to the
  status run's summary instead, which holds `git range-diff` of the two
  pushes' commits, each against its own base; the full comparison is linked
  next to it ("rebased since c72d6cb: range-diff · full diff, base changes
  included"). The fetch is anonymous, so this needs a public repository,
  and takes commits and trees only: about 1.5 MB and a second for
  CppInterOp. `range-diff` leaves out merge commits, so a merge of the base
  into the branch shows only the commits around it. Run summaries last as
  long as the repository keeps its runs, 90 days by default.
- **Coverage**: what Codecov's `codecov/patch` and `codecov/project` checks
  say, with whether each passed and a link to the report, when they finish.
  A `codecov/patch/benchmarks` check (an informational patch status named
  `benchmarks`, with `flags: [benchmarks]`, in `.codecov.yml`) adds what
  the benchmarks' uploads cover of the diff and, when Codecov gives the diff
  a percentage, a link to the pull request's files filtered to that flag
  (`?flags%5B0%5D=benchmarks`, as Codecov's own flag selector writes it).
  With `comment: false` in `.codecov.yml`, Codecov's own comment goes and
  this line is the summary; the report has the per-file detail.
- **Tests observe the change** (with `observes` in `show`, and
  `completed` among the caller's `workflow_run` types): the verdict of
  [observes-change](observes-change.md) once the CI run has finished,
  from the `observes-summary` artifact its verdict job uploads: "✅", or
  "❌ 2 blind: `S.A` (only comments or layout changed), `S.B`; move a
  comment-only edit out of the change, or label `no-baseline-check`"
  (the default `skip-label`), with a link to the run; at most 5 names.
  No artifact means no note when the run's attempt has no job named
  "Tests observe the change" (or "<caller> / Tests observe the change")
  or that job succeeded (no touched tests, or the skip label) or still
  runs; when it ended otherwise (skipped, timed out, or failed as no
  row reported) the note says "no verdict for `abc1234`", and for a
  record that does not read "no valid verdict for `abc1234`", linking
  the run, as the Perf line does. A re-run whose verdict job uploads
  nothing keeps the earlier attempt's note.
- **Perf** (with `perf` in `show`, and `completed` among the caller's
  `workflow_run` types): the counts of [benchmark-compare](benchmarks.md)'s
  `benchmark-report` artifact once the CI run has finished, or with
  `perf-workflow` once the benchmarks workflow's run has, as "🔴 1 · 🟢
  328 · ⚪ 40 · 2 n/c — instructions per call, head-to-head vs `0a8ed84`
  on `z840-x86_64-u2404-r1`; worst ` DetectResourceDir ` +25.2% ·
  allocations per call … · .text size ⚪ +912 B · [run] · [?]": at most 3
  names per metric, linking the run, whose compare job's summary holds
  the table, and [reading the Perf line](benchmarks.md#reading-the-perf-line).
  Only for the pull request whose head repository, branch and commit are
  the run's, and only if the base the compare job built is in the pull
  request's base branch. A finished run without such a report says so,
  linking the run: "no report for `abc1234`" (the benchmark job was
  skipped or failed early) or "no valid report for `abc1234`" (its
  artifact does not read, or its report is of another commit or base);
  a run held for a maintainer's approval says nothing until it really
  runs, and one whose artifacts GitHub does not answer for is left out
  with a warning. The classes are the report's: the note is
  advisory; the compare job's own check is the gate. Folded under it, at
  most 8 lines of where the red rows moved, rendered here from the
  report's checked numbers, with names as code spans; only under the
  latest Perf note, never in the history. Only a finished run, not a
  finished job, starts a workflow: to have the note when the benchmarks
  finish rather than after the CI run's slowest job, run them in a
  workflow of their own, name it in `perf-workflow` and in `workflows:`,
  and skip its requested runs in the job's `if`.
- **clang-tidy**: the counts of `actions/clang-tidy-review/post` with
  `status: true`: findings on changed lines first, the others only when
  there are any, or ✅ and no findings.
- **Built with**: the branch of the same name in the author's fork of a
  linked repository, which `cppjit.yml` builds the pull request with
  (`owner:branch`), and its open pull request, or that it has none yet;
  naming it there links the two pull requests. When the branch goes, the
  note says the default branch is used again. A push to that branch is not
  a change of note.
- **macOS**: where the push's macOS jobs went, from its runs' jobs named
  `pick`, as `pick-macos.yml`'s is (`docs/pick-macos-runner.md`): the
  self-hosted Mac, with the pick's reason, when a pick said so; GitHub's
  runners otherwise, noted when it changes back ("back on GitHub-hosted
  runners"). Until a pick has finished, the job waits up to 90 seconds for
  runs that show late, and at most 8 minutes in all.
- **Infra** (with `infra` in `show`): whether ci-workflows'
  `publish-recipe.yml` was running from a push or by hand, rebuilding its
  prebuilt caches, at the push and since when (`T-25m`: 25 minutes before
  T, when the push was noted), with links to the runs: a row that failed
  with "no prebuilt for key" may pass when re-run after that. A rebuild
  still queued, or one that was cancelled and left a cache missing, is
  not noticed.
- **Waiting** (with `waiting` in `show`): which of the push's jobs had
  waited for a self-hosted runner, per set of labels, and how long, and
  how many other jobs were queued with the same labels in the repositories
  `runner-repos` names, which share the runners ("at T+17m, 2 jobs for
  `[self-hosted, cuda]` had waited 17m; 7 other jobs were queued with the
  same labels in cppjit, clad, CppInterOp"). It
  is looked at once, after the macOS note's wait; without `macos` in
  `show`, right after the push, when the runs are usually not listed yet,
  so it usually says nothing. It stays, as a snapshot, until the next push.
  A job counts when its set of labels, lowercased, is exactly one of the
  push's; GitHub does not dispatch across repositories in order, so the
  count says what else waited, not what goes first. A count cut short by
  the bounds below or by a failed call says "at least"; a count of 0 is
  left out. It does not see private
  repositories, which the job's token cannot read, nor jobs routed by
  runner group without the `self-hosted` label. While the push's runs
  wait for a maintainer's approval, as an outside contributor's can, it
  says so instead, without listing jobs ("at T+2m, the push's runs waited
  for a maintainer's approval to start (an outside contributor's pull
  request)."); Codecov's results, which only the started runs bring,
  remove that line (without `codecov` in `show`, the next push does), as
  the approval itself triggers nothing here.

- **Settings** (with [bot commands](bot-commands.md)): on top, what
  the pull request's labels set, `baseline: full` (`full-baseline`) or
  `baseline: skip` (`no-baseline-check`, which wins); left out when
  neither. With `bot-commands: true`, each step reads it from the pull
  request's labels and records a change in the push's history as made
  by hand: "T+50m · baseline skip (label set by `login`)", from the
  pull request's events, or "(label set by hand, seen then)" when they
  cannot be read.
- **Runs** (with `runs` in `show`, and `completed` among the caller's
  `workflow_run` types): in the push's history, how each attempt of its
  CI run ended when it did not end well: "CI cancelled", with "; 2b3c4d5
  was pushed since" when the pull request's head had moved on by then,
  or the jobs no runner took, cancelled before any step ran, as
  `all-passed` tells them ("2 jobs ended with no runner: `a`, `b`", at
  most 3 names). A matrix with `fail-fast` cancels its queued jobs when
  one fails, and those count too. Who cancelled a run is not said: that
  needs a source verified to name them. It costs a call for the run's
  jobs.
- **Commands**: what the latest three comments with
  [bot commands](bot-commands.md) asked and what was done, written by
  `bot-commands.yml`, which makes the comment if there is none yet; each
  also goes into the push's history, with its time from T. With
  `bot-commands: true`, the line under the title links the commands'
  documentation, as it does once a command was noted.

The comment is made on the first push the job sees, usually before other
comments; a bot that answers the opening of a pull request at once, or a
slow start of Actions, can come first. The other notes only add to it.

A note is recorded only when it differs from the last one of its kind, and
not while a kind is still at its default (hosted macOS, no linked
branch); a clean clang-tidy run is noted, as it says the review ran.
`show` decides what is looked up; a note recorded before a kind left
`show` stays in the history. When the comment would
outgrow GitHub's limit, the oldest builds go, with any note only they held.
A note that cannot be had, because GitHub or git failed or did not answer
in time, is left out with a warning; GitHub's busy answers are asked again
once. Only a mistake in the repository's own settings (`show`, `history`,
`linked-repo`, `runner-repos`) fails the job, and a runner that cannot
say which commit of ci-workflows to run.

The history is kept in a hidden block in the comment, with a version and
the `history` style the job last set. A writer that finds a version it does
not know leaves the comment alone, so a newer `ci-status` and an older
pinned `clang-tidy-review/post` cannot undo each other; so does one that
finds the block gone, as an edit can lose it. Deleting the comment starts
it again at the next push. Several writers can edit the comment at once:
GitHub cannot edit a comment conditionally, so each reads its edit back and
makes it again until it holds, and warns when it cannot.

The block can also hold lines about now (Waiting, Infra), shown under the
notes and never in the history. They are snapshots until the next push
replaces them, and give their times relative to T, the time the comment
noted the push, which the line under the title shows. The "Updated" time covers
the builds and notes only. A writer that finds the comment's body
different from what its block renders rewrites it, news or not, so lines
that a writer from before dropped come back.

## Why `workflow_run`

A pull request from a fork runs with a token that cannot comment, and
GitHub blocks `pull_request_target` in public repositories by default
(since 2026-12-02). The job that writes the comment runs on `workflow_run`
of the repository's CI, as soon as a CI run is requested and, for the
observes note, once it has completed, or on Codecov's `check_run`: from
the base branch's workflow, with a token that can write, and it never
checks out or runs the pull request's code. The artifacts of a finished
run (observes, Perf) are the pull request's data: they are read only from
runs of `run-workflow` in this repository (`workflow_run` matches
workflows by name, which a fork's workflow can take), only an artifact
the API lists once and at most 1 MiB, downloaded through the API with the
redirect followed without the token, and only its one expected file, a
regular file of at most 1 MiB, read into memory, never extracted; the JSON
may hold no NaN or Infinity, and every field is checked before a note is
made of it. It finds the open
pull requests whose head is the run's commit, takes the build before from
its own comment, reads GitHub's answers about the pull request, and fetches
its commits into a bare repository with hooks off for `range-diff`. Branch
names, the pick's reason and anything else a pull request can set go into
the comment in code spans, and into the range-diff summary inside a fence
longer than any run of backticks in it. No note keeps an angle bracket and
none is cut, so a note can neither forge the hidden block, carry HTML nor
leave a code span open.

Every pull request's CI run triggers it, a re-run too. No CI run means no
comment: a pull request into a branch CI does not run on, a `[skip ci]`
push, or a CI renamed away from what `workflows:` names (it matches the
workflow's `name:`). A run that waits for a maintainer's approval is
noted at once, as complete, and its approval, which makes a new attempt
of it, starts no job here. GitHub runs the default
branch's `ci-status.yml`, so a pull request changing it shows the change
only once merged. A re-run of an older commit's CI cancels the current
head's status job, whose macOS note is then lost. What a pull request
can set (its branch name, its commits, its own `pick` job's notice) shapes
only its own comment and its own range-diff. Each push holds a runner for
as long as its builds' picks take, at most 16 minutes in all, the steps'
bounds; about two minutes when none of its builds has a pick, as runs can
show late. Leave `macos` out of `show` where no build calls
`pick-macos.yml`. The completed run's job waits for nothing: `gh run
download` fetches the artifact, of which at most 1 MiB is read, and only
the verdict, the count and test names in code spans reach the comment.
A push spends a few dozen of the repository's API requests, 1000 an
hour for its token, shared with every other workflow; while Actions
is slow, a poll every 40 seconds of the runs and of each run not yet
decided brings that to about a hundred. Waiting adds at most 31 calls (1
for the runs, plus 2 per repository with at most 5, one page of 30 runs
each, plus 20 job listings of one page of 100 jobs, the push's runs first),
plus the step's pull-request lookup and comment edit (about 40 in all),
before retries, within 60 seconds, as long as one slow call may take, after
which the line is left out with a warning; Infra adds 1.

The job holds a token that can write. A caller can use `ci-status.yml@main`;
one that wants to review each change before it runs pins a full SHA
instead. Either way the workflow runs `actions/ci-status` from a checkout
of ci-workflows at the commit the caller's ref resolved to, which
`job.workflow_sha` gives: a `uses:` in it would name a ref of its own,
which the caller's ref does not fix.
Where that context is missing, as on GitHub Enterprise Server, the job
fails rather than run another commit.

## Workflows

`.github/workflows/ci-status.yml` in the repository:

```yaml
name: CI status
on:
  # The repository's CI, which runs on every push to a pull request.
  # Requested: a push's notes; completed: the observes and Perf notes,
  # and Runs.
  workflow_run:
    workflows: [CI]
    types: [requested, completed]
  # Codecov's checks; drop this without codecov in show.
  check_run:
    types: [completed]

permissions: {}

jobs:
  status:
    # CI on a push to a branch, and another app's check run, start a run
    # that is skipped here.
    if: >-
      github.event.workflow_run.event == 'pull_request' ||
      github.event.check_run.app.slug == 'codecov'
    # A newer push to the branch makes the older build's notes moot.
    # Codecov's check runs are never cancelled, each in a group of its own:
    # GitHub files a run on check_run under the default branch's latest
    # commit, which a cancelled one would show as cancelled. Nor is a
    # completed run's, quick, in a group of its own: in the branch's, the
    # completion of a run a newer push cancelled would cancel that push's.
    concurrency:
      group: >-
        ci-status-${{ github.event.check_run.id ||
        (github.event.action == 'completed' &&
        format('run-{0}', github.event.workflow_run.id)) ||
        format('{0}:{1}', github.event.workflow_run.head_repository.full_name,
        github.event.workflow_run.head_branch) }}
      cancel-in-progress: ${{ github.event.action == 'requested' }}
    uses: compiler-research/ci-workflows/.github/workflows/ci-status.yml@main
    permissions:
      actions: read          # the build's runs and jobs
      checks: read           # the pick job's notice, Codecov's checks
      contents: read         # the merge bases
      pull-requests: write   # the comment
    with:
      show: ${{ vars.BENCHMARKS_DISABLED == '1' &&
        'changes,linked,macos,codecov,infra,waiting,observes,runs' ||
        'changes,linked,macos,codecov,infra,waiting,observes,runs,perf' }}
      run-workflow: .github/workflows/ci.yml
      linked-repo: compiler-research/cppjit
      runner-repos: >-
        compiler-research/cppjit,vgvassilev/clad,compiler-research/CppInterOp
```

| Input | Default | |
| --- | --- | --- |
| `show` | `changes,linked,macos,codecov` | also `infra`, `waiting`, `observes`, `runs`, `perf` |
| `run-workflow` | empty | the followed workflow's path; `observes` and `perf` read artifacts only from its runs, and nothing without it |
| `perf-workflow` | empty | a benchmarks workflow's path: `perf` reads only its runs, as each finishes, and not `run-workflow`'s |
| `linked-repo` | empty | `owner/name` of the linked repository |
| `history` | `details` | `details`: every build, folded; `none`: the top alone |
| `runner-repos` | empty | up to 5 `owner/name`, names distinct |
| `bot-commands` | `false` | `true`: link the [bot commands](bot-commands.md), keep the Settings line from the labels and record label changes made by hand |

The clang-tidy note comes from the review's post job, which keeps the
comment's style:

```yaml
      - uses: compiler-research/ci-workflows/actions/clang-tidy-review/post@main
        with:
          status: true
```

The workflow file must be on the default branch to run, so a pull request
that adds it does not get a comment.
