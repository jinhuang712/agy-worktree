---
name: status
description: Show every Git worktree of this repository with its branch, base, unlanded and uncommitted work, and what is ready to land or safe to clean up, read-only. Use for /agy-wt:status [--gc], or when the user asks which worktrees exist, what is unlanded, or what can be cleaned up.
---

# /agy-wt:status [--gc]

Inspect only: change nothing. `agy-wt` is on `PATH` inside Antigravity sessions; if it is missing, run
`bin/agy-wt` from this plugin's directory.

## 1. Collect

```sh
agy-wt list --all
```

## 2. Render

Show one table row per entry in `worktrees`:

| worktree | branch -> base | unlanded | behind | uncommitted | state |
|---|---|---|---|---|---|
| `path` relative to `main` | `branch` -> `base` | `ahead` | `behind` | `dirty` | see below |

For `state`, use `blockers` (why gc keeps it) and these flags:

- **merged leftover**: `merged` is true, so every commit is already on the base; offer cleanup with `--gc`.
- **external**: `origin` is `external`, outside `.agents/worktrees`; agy-wt never removes it.
- **ambiguous base**: `base` is null or `base_note` explains why; landing needs `agy-wt adopt --base <branch>`.

When a worktree is both ahead and behind, offer `agy-wt preview --name <name>` to predict landing conflicts.

## 3. With `--gc`

```sh
agy-wt gc
```

This is a dry run. Report `candidates` and, from `kept`, why each other worktree stays. Run
`agy-wt gc --apply` only when the user explicitly asks for it.
