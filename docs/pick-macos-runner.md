# Falling back to the self-hosted Mac

When GitHub has no hosted macOS arm64 runner to give, it cancels the
waiting macOS jobs after 15 to 42 minutes ("not acquired by Runner of type
hosted"). `actions/pick-macos-runner` then sends a run's macOS jobs to the
organization's self-hosted Mac (one runner: `self-hosted`, `macOS`,
`ARM64`), if it is free; otherwise they go to `macos-26`.

## Use

```yaml
jobs:
  pick-macos:
    uses: compiler-research/ci-workflows/.github/workflows/pick-macos.yml@main
    permissions:
      actions: read

  build-macos:                           # Linux rows stay in another job
    needs: pick-macos
    runs-on: ${{ fromJSON(needs.pick-macos.outputs.runner) }}
    timeout-minutes: 60                  # bounds the run, not the wait
    # os: macos-26 in the matrix: setup-llvm and cache keys go by it.
```

For the reusable `cppjit.yml`, pass the output as `runs-on:`. Without
`actions: read` the whole run fails at startup. `with: force: true` sends
the jobs to the Mac whenever the guards in the first two rows allow it, for
a smoke run.

## Decision

First match wins; the reason is in the job's log.

| Condition | Runner |
|---|---|
| The repository is not in compiler-research (e.g. CI in a fork) | `macos-26` |
| A pull request whose author is not `OWNER`, `MEMBER` or `COLLABORATOR` | `macos-26` |
| No hosted arm64 job queued > 150 s, nor cancelled unplaced after > 150 s in the last 45 min | `macos-26` |
| A job queued for the Mac > 30 s, such as the heartbeat of a Mac that is off | `macos-26` |
| No `mac-heartbeat.yml` success on the Mac in 24 h | `macos-26` |
| Any API call fails, or all take over 60 s (`::warning::`) | `macos-26` |
| Otherwise | the self-hosted Mac |

## Limits

- A job waiting for a runner cannot be moved, and `timeout-minutes` does
  not count the wait. Until a Mac that just went off has a heartbeat
  queued, picks can send jobs to it; they wait until cancelled.
- "Re-run failed jobs" reuses the old pick; after an outage use "Re-run
  all jobs".
- A running Mac job does not count as busy, and picks made at the same
  moment cannot see each other: a burst can queue an hour of serial work
  on the Mac.
- GitHub pauses the heartbeat's schedule after 60 days without activity in
  ci-workflows; then picks stay on `macos-26` after 24 hours.
- Only CppInterOp, cppjit, xeus-cpp and ci-workflows are counted.
- Wheels and other shipped builds should stay on GitHub's runners.
