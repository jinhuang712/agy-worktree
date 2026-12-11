---
name: worktree
description: Move this conversation's work into its own Git worktree mid-conversation, taking only the files this conversation changed and leaving other conversations' files behind. Use for /agy-wt:worktree [name], or when the user asks to isolate, fork or branch off the current work into a worktree.
---

# /agy-wt:worktree [name]

Fork the current task into `.agents/worktrees/<name>` on branch `agy-wt-<name>` and keep working there.
`agy-wt` is on `PATH` inside Antigravity sessions; if it is missing, run `bin/agy-wt` from this plugin's
directory. Every `agy-wt` command prints one JSON object.

## 1. Plan

```sh
agy-wt plan
```

Stop and report to the user if `warnings` is non-empty (detached HEAD, already inside an `agy-wt-*`
worktree, rebase in progress): starting from that state would build on a broken base.

## 2. Decide which dirty files move

`plan` sorts every dirty file of the main checkout into four groups by which conversation edited it:

| Group | Meaning | Action |
|---|---|---|
| `ours` | only this conversation edited it | take it |
| `theirs` | only another live conversation edited it | never take it: it is someone else's work |
| `shared` | this and another conversation edited it | ask the user with `ask_question`: take the whole file, leave it, or stop |
| `unknown` | no conversation recorded an edit | take only the files this conversation created or changed; leave unrelated files behind |

## 3. Start

Use the user's name, or choose a 2-4 word kebab-case slug that names the task.

```sh
agy-wt start <name> --take <paths...>
```

Omit `--take` when no file moves. Report to the user: `branch`, `base`, the `worktree` path, the
files in `taken`, the `.worktreeinclude` files in `copied`, and which dirty files stayed behind.

## 4. Continue inside the worktree

`start` binds this conversation to the worktree, and a system message repeats the binding. From now on:

- Read, write and edit files at `<worktree>/...` (`read_file`, `write_file`, `edit_file` with the worktree path).
- Run every command with the worktree as its working directory (`run_command` in `<worktree>`).
- Commit in small steps inside the worktree.

A write into the main checkout asks the user for confirmation, because other conversations share it.
When the task is done, remind the user to run `/agy-wt:land`.
