<p align="center">
  <img src="assets/logo.png" width="96" height="96" alt="Agy Worktree logo" />
</p>

# Agy Worktree

Isolate parallel [Antigravity](https://antigravity.google/) sessions into per-task Git worktrees in the
middle of a conversation, and land them back in one step: rebase, conflict context, check and test,
a locked fast-forward and cleanup.

The plugin is named `agy-wt`. It ships three skills (`/agy-wt:worktree`, `/agy-wt:land`,
`/agy-wt:status`), four hooks, always-on rules, and the `agy-wt` CLI: one Python 3 script with no
third-party dependencies.

## The problem

Several agents often work in the same checkout at once: two App conversations, a CLI session, a
subagent. Nobody created worktrees up front, because the parallel work started as one task. In a
shared checkout:

- one agent's edits tangle with another agent's uncommitted edits in the same files;
- one agent's staging, tests and commits pick up another agent's half-done work;
- moving one agent's work out afterwards takes manual stashes, rebases and cleanup, where one wrong
  command loses work.

`agy-wt` lets any conversation move **only its own edits** into a fresh worktree without losing its
context, and later land them on the base branch with one command.

## Quick start

Requirements: Git 2.38 or newer, Python 3.10 or newer, the Antigravity App or the `agy` CLI. `gh` is
optional, for pull requests.

```sh
git clone https://github.com/jinhuang712/agy-worktree
agy plugin install ./agy-worktree
```

Then, in a conversation that has started editing files in a repository:

```text
/agy-wt:worktree fix-login     move this conversation's edits into .agents/worktrees/fix-login
... keep working; the agent edits, tests and commits inside the worktree ...
/agy-wt:land                   rebase, check, test, fast-forward main, remove the worktree
/agy-wt:status                 every worktree of the repository, and what is ready to land or clean up
```

From a terminal, start an isolated CLI session directly:

```sh
agy-wt open fix-login                    # create .agents/worktrees/fix-login and run agy inside it
agy-wt open fix-login -- --model flash   # arguments after -- go to agy
```

Inside Antigravity sessions the plugin's `bin/` directory is on `PATH`; in a plain terminal, run
`bin/agy-wt` from the clone or put that directory on `PATH`.

## How it works

```text
  main checkout (shared)                          .agents/worktrees/<name>  (branch agy-wt-<name>)
  ----------------------                          ------------------------------------------------
  PostToolUse hook logs which                     start: only the chosen dirty files move here
  conversation edited which file   --start-->     PreInvocation hook: "you are bound to <path>"
  plan: ours / theirs / shared /                  agent edits, tests, commits here
        unknown                                          |
       ^                                                 | land
       |                                                 v
       +---- fast-forward under the landing lock <-- rebase -> check/test -> verify ancestry
             then remove worktree, branch, binding
```

### Per-session selective fork

The `PostToolUse` hook records every `write_file` and `edit_file` call per conversation
(`conversationId`) in `.git/agy-wt/sessions/`. `agy-wt plan` sorts the dirty files of the checkout into
four groups:

| Group | Meaning | The skill |
|---|---|---|
| `ours` | only this conversation edited it | takes it |
| `theirs` | only another live conversation edited it | never takes it |
| `shared` | both edited it | asks the user |
| `unknown` | no conversation recorded an edit | takes only what this conversation created or changed |

`agy-wt start <name> --take <paths...>` stashes exactly those paths, creates the worktree from the
current branch, applies them there, and copies the gitignored files listed in `.worktreeinclude`.

### Model-driven isolation

Antigravity has no tool that moves a conversation into another directory. Instead of rewriting tool
arguments or wrapping shell commands, `agy-wt` tells the model where to work and lets it act:

- `start` binds the conversation to the worktree in `.git/agy-wt/active/`.
- The `PreInvocation` hook injects one system message when the binding starts and one when it ends
  (after `land`, `unbind`, `abandon` or `gc`). It stays silent on every other model call.
- The `PreToolUse` hook answers `ask` when a bound conversation writes into the shared main checkout,
  so the user confirms a stray write. Writes inside the worktree, under `.git`, or outside the
  repository (artifacts, `/tmp`) pass. The hook never returns `overwrite`.

### Single-step landing

`agy-wt land` runs the whole landing in one command:

1. adopt the worktree if `agy-wt` did not create it (see below);
2. rebase onto the recorded base branch; on conflict, stop with exit `7` and a per-file report;
3. run the configured `check` and `test` in the worktree; on failure, stop with exit `8`;
4. take the repository-wide landing lock; if the base moved meanwhile, rebase and verify again;
5. fast-forward the base and verify that the worktree head is now an ancestor of it (with `--squash`:
   commit one squashed commit and verify that its tree equals the worktree's);
6. optionally push the base, never with force;
7. remove the worktree, branch, metadata, leftover stash and every binding to it.

The conflict report gives each file's `kind` (`content`, `lockfile`, `migration`, `deleted-by-*`, ...),
the base's and the worktree's commits and diffs since the fork point, and a reminder that the rebase
swaps `ours` and `theirs`. The land skill resolves conflicts from that report, regenerates lockfiles,
stops for migrations, and runs `agy-wt continue`. It never runs `git rebase --abort` or `--skip`.

`land --pr` prepares the branch the same way and then runs `agy-wt pr`: push without force and
`gh pr create`. The worktree stays for review feedback.

### CLI launcher

`agy-wt open <name>` creates the worktree (moving `--take` paths as `start` does) and replaces itself
with `agy`, running in the worktree. Run it again without `--take` to reopen the same worktree. The
CLI session needs no binding, because its working directory already is the worktree.

### Foreign worktree adoption

Worktrees created by the Antigravity App, by `git worktree add`, or by other tools land the same way.
On first contact `agy-wt` infers the base from the main checkout's branch, `origin/HEAD`, or
`main`/`master`, and records it. When the branch also contains commits of another local branch, it may be
stacked: `agy-wt` refuses to guess and returns the `candidates`, and `agy-wt adopt --base <branch>`
settles it.

### Housekeeping

- The `SessionStart` hook lists, once per new conversation, worktrees with unlanded commits or
  uncommitted files, and stays silent when there are none.
- `agy-wt list --all` reports every linked worktree with its base, ahead/behind counts, dirty files,
  live sessions, idle time and gc verdict.
- `agy-wt preview` predicts landing conflicts with `git merge-tree`, without touching anything.
- `agy-wt gc` is a dry run unless `--apply` is given. It removes only worktrees under
  `.agents/worktrees` that are clean, fully merged into their base, idle for `gcMinAgeHours`, and
  without a live session.

### Safety invariants

- Never force-push.
- Never run `git rebase --abort` or `--skip` automatically.
- Refuse the fast-forward when the base checkout has dirty files that overlap the landing; the
  worktree stays intact.
- Remove a branch or worktree only after verifying that its commits are on the base.
- Serialize landings across conversations with a lock in `.git/agy-wt/land.lock`.
- `abandon` brings the worktree's changes back as unstaged changes and leaves staged work in the main
  checkout staged.
- Hooks fail open: outside Git, on malformed input or on any error they print a neutral result and
  exit `0`.

## Reference

### Skills

| Skill | Does |
|---|---|
| `/agy-wt:worktree [name]` | plan, choose the files to take, `start`, continue inside the worktree |
| `/agy-wt:land [--squash] [--keep] [--pr] [--onto <branch>]` | commit, land or open a PR, resolve conflicts and failures |
| `/agy-wt:status [--gc]` | table of every worktree; `--gc` adds the gc dry run |

### `agy-wt` subcommands

Commands that act on a worktree take `--name <name>`; without it they use the worktree they run in,
then the worktree this conversation is bound to (`--session`, default `$ANTIGRAVITY_CONVERSATION_ID`).
`-C <dir>` runs as if started in `<dir>`.

| Command | Does |
|---|---|
| `plan` | classify dirty files into `ours`, `theirs`, `shared`, `unknown` |
| `start <name> [--take <paths...>] [--no-bind]` | create the worktree from the current branch and bind the conversation |
| `open <name> [--take <paths...>] [--dry-run] [-- <agy args>]` | create or reopen a worktree and exec `agy` in it |
| `active` / `unbind` | show / remove this conversation's binding |
| `adopt [--name <branch>] [--base <branch>]` | record base metadata for a foreign worktree |
| `status` | base, drift, dirty files and commits of a worktree |
| `preview` | predict landing conflicts, read-only |
| `rebase [--onto <branch>]` / `continue` | rebase onto the base / continue after resolving conflicts |
| `verify` | run the configured `check` and `test` |
| `land [--squash [-m <msg>]] [--keep] [--onto <branch>] [--no-push] [--prepare-only]` | single-step landing |
| `finish --name <name>` | land a prepared worktree from the main checkout |
| `pr [--title <t> --body <b>] [--draft]` | push without force and open a PR with `gh` |
| `abandon <name> [--discard]` | bring the changes back unstaged (or discard them) and remove the worktree |
| `list [--all]` | managed branches; `--all`: every linked worktree with its state |
| `gc [--apply] [--min-age-hours <h>]` | remove idle, clean, merged worktrees (dry run by default) |
| `hook <event>` | hook entry points: `session-start`, `post-edit`, `pre-invocation`, `pre-edit` |
| `track` | record an edit from a generic hook payload on stdin |

### Exit codes

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | error or failed precondition; read `error` |
| `7` | rebase conflicts pending; read `files` |
| `8` | `check` or `test` failed; read `results` |
| `9` | landed and cleaned up locally, but the push failed; read `push.error` |

### `.agents/agy-wt.json`

Optional, in the repository root (committed or not).

| Key | Default | Meaning |
|---|---|---|
| `check` | none | shell command run in the worktree before landing, e.g. `"ruff check ."` |
| `test` | none | shell command run after `check`, e.g. `"pytest -q"` |
| `push` | `false` | `true` pushes the landed base to `origin`; a string names the remote |
| `lockfiles` | common lockfiles | glob patterns reported as `kind: "lockfile"` in conflicts |
| `migrations` | `[]` | glob patterns reported as `kind: "migration"` in conflicts |
| `lockTimeoutSec` | `300` | how long a landing waits for another landing's lock |
| `sessionTtlHours` | `12` | how long after its last edit another conversation counts as live |
| `gcMinAgeHours` | `24` | how long a worktree must be idle before gc may remove it |

```json
{
  "check": "ruff check .",
  "test": "python3 -m pytest -q",
  "push": true,
  "migrations": ["db/migrations/*"]
}
```

### `.worktreeinclude`

Gitignored files that a new worktree needs, such as `.env`, one pattern per line in the repository
root. `start` and `open` copy the matching ignored files into the new worktree. Lines starting with
`#` are comments.

```text
.env
config/local.json
```

### Where state lives

| Path | Holds |
|---|---|
| `.agents/worktrees/<name>` | the worktrees, excluded through `.git/info/exclude` |
| `.git/agy-wt/sessions/` | per-conversation edit logs |
| `.git/agy-wt/active/` | conversation-to-worktree bindings |
| `.git/agy-wt/land.lock` | the landing lock |
| `branch.<branch>.agyWt*` in git config | base branch, fork point, session and path of each worktree |

## Non-goals

- No stacked worktrees: one flat worktree per task, removed on landing.
- No Git host reimplementation: pull requests go through `gh`.
- No UI in `v0.1.0`: the JSON CLI, hooks and skills come first.
- No state shared with other worktree tools: directories, config, locks and branch names all use the
  `agy-wt` namespace.

## Development and testing

```sh
python3 -m unittest discover -s tests -v   # end-to-end tests in throwaway repositories
agy plugin validate . --strict             # the manifest, hooks, rules and skills as Antigravity loads them
```

`tests/test_core.py` covers the state machine: planning, start, landing, adoption, conflicts, the
landing lock, squash, PR, push, abandon and gc. `tests/test_agy_native.py` feeds the hook wrappers
real AGY hook payloads, runs `agy-wt open` against a stub `agy`, and validates the plugin layout.

## License

[MIT](LICENSE)
