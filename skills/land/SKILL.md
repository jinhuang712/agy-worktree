---
name: land
description: Land the current agy-wt worktree back onto its base branch in one step (rebase, conflict resolution, check and test, locked fast-forward, cleanup), or open a pull request instead. Use for /agy-wt:land [--squash] [--keep] [--pr] [--onto <branch>], or when the user asks to land, merge back or finish a worktree.
---

# /agy-wt:land [--squash] [--keep] [--pr] [--onto <branch>]

`agy-wt land` rebases the worktree onto its base, runs the configured `check` and `test`, fast-forwards
the base under a repository-wide lock and removes the worktree. It works on the worktree this conversation
is bound to, or on the worktree it runs in; `--name <name>` selects another one.
`agy-wt` is on `PATH` inside Antigravity sessions; if it is missing, run `bin/agy-wt` from this plugin's directory.

## 1. Commit first

Inspect the worktree with `agy-wt status` and `git status` / `git diff` inside it. Commit every
uncommitted change that belongs to the task, because landing refuses a dirty worktree.

## 2. With `--pr`: open a pull request instead

1. Run `agy-wt land --prepare-only` to rebase and verify without landing. On exit `7` or `8`, handle it as in step 3, then run it again.
2. Run `agy-wt pr` (add `--title "..." --body "..."` and `--draft` when the user asked for them).
3. Report the PR URL in `pr`, or the pushed branch when `gh` is not installed. The worktree stays for review feedback.

## 3. Land

```sh
agy-wt land [--squash -m "<message>"] [--keep] [--onto <branch>]
```

Act on the exit code:

| Exit | State | Action |
|---|---|---|
| `0` | landed | Report `landed` commits, `base`, `base_now`, any conflicts you resolved, the verify result and the cleanup in `steps`. |
| `1` | refused | Read `error`. Dirty worktree: commit, run again. Missing base: ask the user with `ask_question`, then `--onto <branch>`. `candidates` present: the branch looks stacked; ask which base, then `agy-wt adopt --base <branch>`. Fast-forward refused at `checkout`: dirty files there overlap the landing; report the path and the files and never stash or reset that checkout, because it holds someone else's work. |
| `7` | conflict | Resolve, as below. |
| `8` | check or test failed | Read `results`, fix the cause in the worktree, commit, run `agy-wt land` again. |
| `9` | landed, push failed | The local landing and cleanup are done. Report `push.error`. Never force-push. |

### Resolving conflicts (exit 7)

During a rebase the roles are swapped: in conflict markers `ours`/`HEAD` is the **base** branch and
`theirs` is the **worktree** commit being replayed. For each entry in `files`:

1. Read `base_diff` and `worktree_diff` to learn what each side intended, and keep both intents.
2. `kind == "lockfile"`: do not merge by hand; regenerate it with the project's package manager.
3. `kind == "migration"`: stop and ask the user, because migration order is a product decision.
4. `deleted-by-*`: decide whether the deletion or the edit should survive from the two diffs; ask when unclear.
5. Remove every conflict marker.

Then run the configured `check` (in `check`) if there is one, and run `agy-wt continue`. Repeat while it
exits `7`. When it exits `0`, run `agy-wt land` again. Never run `git rebase --abort` or `git rebase --skip`:
both throw away resolved work.
