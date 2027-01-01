# Reviewing pull requests with clang-tidy

`actions/clang-tidy-review` runs clang-tidy on the lines a pull request
changes; `actions/clang-tidy-review/post` posts what it found as a review
with inline comments.

## What it does

1. Diffs the pull request's head against its merge base with the base
   branch and keeps the added lines of C, C++ and CUDA files not matching
   `exclude`.
2. Runs the clang-tidy `setup-clang-tidy` installed once per changed
   file, in parallel, with the `.clang-tidy` nearest each file. Each run's
   `--line-filter` names the file's changed lines and those of every
   changed header, so a finding in a changed header is reported once, from
   whichever unit includes it. A nested `.clang-tidy` that lists only
   negations needs `InheritParentConfig: true`, or it enables nothing.
3. Writes `review.json` and the `--export-fixes` files to the artifact
   `clang-tidy-review`, and every finding to the job's summary: of the
   files git tracks in the repository itself, not a submodule's or one
   installed in the checkout (an LLVM's headers, say). The job
   fails instead when clang-tidy crashed, a changed file could not be
   parsed, or the `.clang-tidy` that applies to it could not be read.
4. In a separate `workflow_run` job, `post` checks that the triggering run
   was a pull request's and that the pull request the artifact names comes
   from the repository, branch and commit that run built, and posts one
   review: an inline comment per check and file, on its first finding and
   saying where the others are, up to `max-comments`, in the form
   ZedThree/clang-tidy-review gave them: the message with the check linked
   to its documentation, the line with a caret under the column, the notes,
   folded, and the fix `clang-tidy --fix --fix-notes` would apply in place
   of the line: as a suggestion when it rewrites only changed lines near the
   finding, else as a diff to read. Comments it posted before are not
   repeated; one whose fix, notes or repeats changed is edited in place.
   One whose check the review no longer reports in its file, and that no
   one has replied to, has its thread resolved and its first line struck
   out, with the same `pull-requests: write`; a finding that comes back
   gets a comment of its own. Not on a file with no checks enabled, and
   none when `post` left out a finding whose paths it will not show.
   Findings outside the changed lines, the lines of repeats folded into a
   comment posted before and files with no checks enabled are listed in the
   review's summary, which links the review run, whose summary lists every
   finding; it is posted on its own when there is no new comment and it
   differs from the last one but for that link. If GitHub refuses the
   review, `post` logs why and posts the summary alone.

The split makes a fork's pull request reviewable: the job that runs its code
holds a read-only token, and the one that writes runs only this repository's
code. The post job's status is not reported on the pull request, so the
review is advisory; a failure to analyse fails the review job, which is.

## Workflows

Pin every action to a full commit SHA; `<sha>` below stands for one.

`.github/workflows/clang-tidy-review.yml`:

```yaml
name: clang-tidy-review
on:
  pull_request:
    paths: ['**.c', '**.cc', '**.cpp', '**.cxx', '**.h', '**.hh', '**.hpp',
            '**.hxx', '**.cu', '**.cuh', '**/.clang-tidy']

concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  review:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@<sha>  # v6
        with:
          # The head, not the merge commit: comments go on its lines.
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0     # the merge base with the base branch
      - uses: compiler-research/ci-workflows/actions/setup-clang-tidy@<sha>
        with:
          version: '22'
          os: ubuntu-24.04
          cmake-args: -DCMAKE_BUILD_TYPE=Release
      - uses: compiler-research/ci-workflows/actions/clang-tidy-review@<sha>
        with:
          exclude: 'third_party/*'
```

`.github/workflows/clang-tidy-review-post.yml`:

```yaml
name: Post clang-tidy review comments
on:
  workflow_run:
    workflows: ["clang-tidy-review"]
    types: [completed]

permissions:
  actions: read          # the artifact
  pull-requests: write   # the review

jobs:
  post:
    if: >-
      github.event.workflow_run.event == 'pull_request' &&
      github.event.workflow_run.conclusion == 'success'
    runs-on: ubuntu-24.04
    steps:
      - uses: compiler-research/ci-workflows/actions/clang-tidy-review/post@<sha>
        with:
          max-comments: 10
```

With `status: true` (exactly that), `post` also notes the result in the
status comment that `ci-status.yml` keeps on the pull request, if there is
one, when it differs from the last one there (`docs/ci-status.md`).

## Running it locally

```bash
python3 -m venv /tmp/tidy && /tmp/tidy/bin/pip install 'clang-tidy==22.*' pyyaml
cd <checkout>
/tmp/tidy/bin/python <ci-workflows>/actions/clang-tidy-review/review.py \
  --build-dir build --base origin/main --out /tmp/review
```

`/tmp/review/review.json` holds the findings and `/tmp/review/fixes/` the
fixes, which `clang-apply-replacements /tmp/review/fixes` applies.
