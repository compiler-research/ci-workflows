# Bot commands

`.github/workflows/bot-commands.yml` lets the users a repository lists
act on a pull request's CI from a comment: re-run what failed, change
how observes-change measures the change against its baseline, or accept
a benchmark row that got slower. Each
comment GitHub posts mails everyone watching the pull request, so the bot
replies only to `/ci help` and to a `/ci` line it cannot read;
everything else it reacts to, and records in the pull request's status
comment ([ci-status](ci-status.md)), which is edited in place and
notifies no one.

## Grammar

```
/ci <verb> [<option>]
```

A command is a line of a pull-request comment that is `/ci` or starts
with `/ci `, from its first character. A comment may hold several, one
per line, and other text around them. Any other line is prose and is
ignored without a word, so is a line inside a code fence: `please /ci
rerun`, ` /ci rerun` (indented), `/CI rerun`, `/cirerun`, `/rerun`.
Verbs and options are lowercase and have one spelling each. `/ci` alone
is `/ci help`. `/ci perf accept` and `unaccept` take a row's name: the
rest of the line, spaces inside it kept. Only new comments are read, not
edits: to correct one, post another.

| Kind | Command | Who | What it does |
| --- | --- | --- | --- |
| Action | `/ci rerun [failed\|all]` | listed | `failed`, the default: re-runs the failed, cancelled and timed-out jobs of the head commit's CI (GitHub's "Re-run failed jobs"), e.g. a macOS job no runner took. `all`: re-runs every job. |
| Setting | `/ci baseline full\|skip\|auto` | listed | How [observes-change](observes-change.md) measures the change from the next run on. `full`: every platform re-checks the touched tests against the baseline (the `full-baseline` label). `skip`: the change has no baseline to measure against (the `no-baseline-check` label). `auto`: neither label, as usual. Each removes the other's label; set by hand together, `skip` wins. Re-runs nothing. |
| Setting | `/ci perf accept <row>\|all`, `/ci perf unaccept <row>\|all` | listed | Accepts a red row of the [Perf note](benchmarks.md#reading-the-perf-line) of the head commit, by its name as the note shows it (the rest of the line; backticks around it optional), or `all` of them: from the next benchmark run, the row counts as accepted, not new, and does not fail the benchmarks' check, while it rises no further than it had on that commit plus one threshold. `unaccept` takes a row, or all, back. The note suggests the command for its worst new row, ready to copy. Re-runs nothing. |
| Info | `/ci help [verb]` | anyone | Replies with the commands, or one verb's, and a link to this page. Other words after it are ignored. |

A setting changes what the next run does, and nothing else; to apply it
now, follow it with a re-run, in the same comment:

```
The baseline pass of the Windows row skipped this test.
/ci baseline full
/ci rerun all
```

and, once that is settled:

```
/ci baseline auto
```

An accepted row stays accepted on later pushes, until unaccepted, as
long as it rises no further than it had when it was accepted plus one
threshold (2% more instructions, half an allocation per call, 4096 B of
`.text`): a later push that makes it worse makes it new again, and
accepting it again holds it to its new rise.

```
GetFunctionAddress builds its error message now; expected.
/ci perf accept E GetFunctionAddress(null)
```

The accepted rows are the bot's own state, kept in the hidden block of
the status comment, which only the bot's token can edit;
[benchmark-compare](benchmarks.md) reads them from there, through the
API, taking only the comment the bot wrote. A row can be accepted only
if the head commit's Perf note has it red, or it was unaccepted since,
so a typo fails (😕) and changes nothing; one accepted already is
counted apart ("0 rows, 1 accepted already"). An unaccepted row goes
back to the red rows the bot keeps, at the rise it was accepted at
unless the note has it red at a new rise, so that it can be accepted
again at once (once the head commit's Perf note is there); the next
Perf note replaces them. An unaccept that would not fit fails. To apply
an acceptance now, re-run the benchmark job. The bot also keeps who
accepted each row, and in which comment, in the block's own
"accepted_by" list (the newest that fit); ci-status says it beside
the row in the Perf note, the name in a code span: it mentions no one.

The head commit's CI is its runs from `pull_request` events, one page
of 100, made before the command's comment: a push after the comment
brings runs its writer has not seen, and they are left alone. `/ci
rerun` re-runs a run that ended in failure, was cancelled or timed out;
`/ci rerun all` also one that succeeded. A run that waits for a
maintainer's approval (a first-time contributor's from a fork) or was
skipped is never re-run. A run still in progress is not re-run, and the
status comment says so: comment again when it has finished. The bot
re-runs the CI itself: a CI on `pull_request` does not run on a label
change, and a label set with the job's own token starts no workflow
anyway.

## Who may use them

**Listed** users, the repository's CI users, may use every command;
anyone may use `/ci help`. The caller names them in one of two ways.

Inline, in the caller workflow's `ci-users` input: logins separated by
spaces, commas or lines, `#` starting a comment, case not mattering.

```yaml
    uses: compiler-research/ci-workflows/.github/workflows/bot-commands.yml@main
    with:
      ci-users: |
        vgvassilev   # maintainer
        alice, bob
```

Or in a file, `.github/ci-users` by default, another with the
`ci-users-file` input (a path relative to the repository, without `.`
or `..` parts; any other fails the job), in the same format:

```yaml
    with:
      ci-users-file: .github/ci/users
```

```
# Who may run CI commands; see
# https://github.com/compiler-research/ci-workflows/blob/main/docs/bot-commands.md
vgvassilev   # maintainer
```

When `ci-users` names anyone, the file is not read; a `ci-users` of
comments alone counts as empty. The bot reads the file from the
repository's default branch through the API, never from the pull
request or its base, which can be any branch, one its author pushed
included. Neither form can be changed by a pull request: an
`issue_comment` run uses the caller workflow of the default branch,
so the inline list, too, is the one merged there. Change either through
a reviewed pull request. CODEOWNERS lines on the file and on the
workflows name who reviews:

```
/.github/ci-users @owner
/.github/workflows/ @owner
```

They make that review required only where branch protection (or a
ruleset) of the default branch requires a code owner's review.

With neither an inline list nor the file, no one is listed.

## What the bot says

- A user who is not listed, for a comment with any command but
  `/ci help`: 😕 on the comment, and nothing else: no command is
  carried out, nothing is written, no reply.
- `/ci help`, from anyone: 👀, the reply, 👍. A comment gets one reply
  at most, however many commands it holds, and the same help is not
  posted again while a bot's copy of it is less than ten minutes old on
  the pull request (👍 alone then).
- A listed user: 👀 when it starts, then 👍 when every command was
  done, or 😕 when one failed or was not understood.
  - A `/ci` line whose verb or option the bot does not know
    (`/ci rerunn`, `/ci baseline ful`, a bare `/ci baseline`) gets a
    reply with the valid verbs, or that verb's options, and a link to
    this page; the comment's other commands are carried out.
  - Everything else goes into the status comment, which the bot makes
    if there is none yet.

After `/ci baseline full` and `/ci rerun all` from `vgvassilev`, the
status comment reads:

```
### CI for 1a2b3c4
Updated 2026-12-26 15:10 UTC · all checks · bot commands ·
  edited in place as results come in

- Settings: baseline: full
- Commands: `vgvassilev` at 1a2b3c4: `/ci baseline full` set
  (was auto); `/ci rerun all` re-ran 51920124879 → attempt 2,
  51920124880 → attempt 2 · comment
- Coverage: …

▸ History (1 push)
  - 1a2b3c4 · 12-26 14:28
    - Coverage: …
    - T+42m · `vgvassilev`: `/ci baseline full` set (was auto);
      `/ci rerun all` re-ran 51920124879 → attempt 2,
      51920124880 → attempt 2 · comment
```

Run ids link to the runs, and "comment" to the command's comment. A
run GitHub would not re-run is named with why ("not 51920124881 (GitHub
answered 403)"), and one still running as such; the others are re-run
regardless. A comment that changes a setting but re-runs nothing ends
with "applies from the next run: `/ci rerun all`".

- **Settings**: what the pull request's labels set, `baseline: full`
  or `baseline: skip`; left out when `auto`. The bot writes it whenever
  it handles a command, and so does ci-status with `bot-commands: true`
  at each of its steps, so a label set or removed by hand shows too.
- **Commands**: the latest three comments' records, newest first,
  each with the head commit it acted on: "; " between commands, " · "
  between fields and between comments.
- **History**: under each push, every comment's record, and each
  setting changed by hand, timed from T, when the push was noted. For a
  hand change ci-status reads the pull request's events for who changed
  the label and when ("T+50m · baseline skip (label set by `x`)"); when
  it cannot, it says "set by hand, seen then", at the time it saw it.
  The history is bounded like the rest: at most 30 such lines per push,
  the oldest go first, and the oldest pushes go when the comment would
  outgrow GitHub's limit. A label changed by hand in the seconds between
  a command's label change and its record can be taken for the
  command's.
- The header links this page once the repository's `ci-status.yml`
  passes `bot-commands: true`, or once a command was noted.

Of the comment's text, only the names of known verbs and options go
into the status comment or a reply: a typo is never repeated.

Several comments are taken one at a time per pull request; while one is
handled, GitHub keeps at most one more waiting and cancels an older
waiting one, so a command posted in a burst of three can go unanswered:
no 👀 means post it again. A record the bot could not write to the
status comment turns its reaction to 😕, though the commands were
carried out. A call GitHub answers busy, rate-limited (with a short
Retry-After) or not at all is made once more; re-runs, labels and
reactions are safe to make twice.

`/ci baseline` acts through observes-change's `full-label` and
`skip-label` inputs: `full` has an effect only where the repository's
observes-change has the `full-label` input (with skipping observed
tests), `skip` wherever it has `skip-label`.

## Workflows

`.github/workflows/ci-bot.yml` in the repository:

```yaml
name: CI bot
on:
  issue_comment:
    types: [created]

permissions: {}

jobs:
  commands:
    uses: compiler-research/ci-workflows/.github/workflows/bot-commands.yml@main
    permissions:
      actions: write         # re-runs
      contents: read         # the ci-users file on the default branch
      issues: write          # reactions, labels
      pull-requests: write   # the status comment, replies
    secrets:
      app-client-id: ${{ secrets.CR_BOT_CLIENT_ID }}
      app-private-key: ${{ secrets.CR_BOT_PRIVATE_KEY }}
```

and `bot-commands: true` in the `with:` of its `ci-status.yml`. Every
new comment on a pull request that is not by a bot and has a line
starting with `/ci`, in any case, starts a short job; only exact
lowercase `/ci` lines are commands. It checks out ci-workflows at the
commit the caller's ref resolved to, as ci-status does, never the pull
request.

GitHub runs the default branch's workflow for every comment, so a pull
request that adds or changes it cannot try it: the first test is on a
throwaway pull request after merge.

## Acting as a GitHub App

Without the secrets the bot acts with the job's own token: everything
works, the reactions come from `github-actions`, and its label changes
start no workflow, which the explicit re-runs make up for. With a
GitHub App, the reactions, replies, labels and re-runs come from the
App. The status comment is always written with the job's own token, as
ci-status writes it, so both find the same comment.

To set it up, once per organization:

1. Create a GitHub App (organization settings → Developer settings →
   GitHub Apps → New), e.g. `compiler-research-bot`, with no webhook and
   these repository permissions: Actions read and write, Issues read and
   write, Pull requests read and write, Contents read-only, Metadata
   read-only.
2. Install it on the repositories that take commands.
3. Generate a private key, and add the App's client ID and the key as
   organization secrets, e.g. `CR_BOT_CLIENT_ID` and
   `CR_BOT_PRIVATE_KEY`, available to those repositories.
4. Pass them as above. The job mints a token for the calling
   repository alone, limited to those permissions, with
   `actions/create-github-app-token`.

## Operating it

- **Turn it off**: `gh workflow disable ci-bot.yml -R <owner/repo>`
  (and `enable` to turn it back on), or empty the CI users list: every
  command but `/ci help` is then refused with 😕.
- **Roll back**: the caller can pin `bot-commands.yml@<full sha>` of a
  commit before the change, instead of `@main`. As for ci-status, a job
  that holds a write token runs whatever `@main` is: pin a SHA to review
  each change before it runs.
- **After merging, or a change**: on a throwaway pull request, as a
  listed user, comment `/ci help` (one reply), `/ci rerun` (re-runs, a
  Commands line), `/ci baseline full` then `/ci baseline auto` (the
  label comes and goes, the Settings line follows, nothing re-runs),
  `/ci baseline ful` (😕 and a reply naming the options); and as a user
  who is not listed, `/ci rerun` (😕, nothing else).

## Planned

The [design](https://github.com/compiler-research/CppInterOp/issues/1228)
adds, in later pull requests, under the same `/ci` prefix:

- a CI gate, so that pull requests by authors who are not listed run
  only the cheap rows until a listed user says otherwise;
- `/ci approve`: the full matrix for the current head commit;
- `/ci cancel`: cancel the head commit's running CI;
- `/ci trust @user [N]`: the full matrix for the author's next N pushes
  (default 3, at most 20); `/ci untrust @user`;
- `/ci with <PR>[,<PR>...]`: test with other repositories' pull
  requests checked out; `/ci without [<PR>...]` drops them;
- `/ci status`: the status comment's settings, as a reply.
