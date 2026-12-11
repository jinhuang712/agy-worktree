# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] - 2026-12-11

First release: an Antigravity plugin and a stdlib-only CLI that isolate parallel sessions into per-task
Git worktrees and land them back safely.

### Added

- `agy-wt` CLI (Python 3.10+, standard library only): every subcommand prints one JSON object and uses
  explicit exit codes (0 ok, 1 refused, 7 conflicts, 8 check/test failed, 9 landed but push failed).
- Per-session selective fork: `plan` sorts dirty files into `ours`, `theirs`, `shared` and `unknown` by
  which conversation edited them; `start` moves only the chosen files into `.agents/worktrees/<name>` on
  branch `agy-wt-<name>` and copies `.worktreeinclude` files.
- Model-driven isolation: a conversation is bound to its worktree; a `PreInvocation` hook tells the model
  once when the binding starts and once when it ends, and a `PreToolUse` hook asks for confirmation
  before a bound conversation writes into the shared main checkout. Tool arguments are never rewritten.
- Single-step landing: `land` adopts foreign worktrees, rebases onto the base, reports conflicts with
  per-file diffs of both sides, runs the configured `check` and `test`, fast-forwards under a
  repository-wide lock, verifies ancestry and removes the worktree, branch, metadata and binding.
- `land --squash`, `--keep`, `--onto`, `--prepare-only`; `pr` pushes without force and opens a pull
  request with `gh`; optional push of the landed base (`"push"` in `.agents/agy-wt.json`).
- `open`: create or reopen a worktree and start the `agy` CLI inside it in one command.
- Housekeeping: `list --all`, read-only `preview`, `gc` (dry run unless `--apply`), and a
  `SessionStart` reminder that lists worktrees with unlanded or uncommitted work.
- Plugin: `plugin.json`, `hooks.json`, `rules/AGENTS.md`, and the skills `/agy-wt:worktree`,
  `/agy-wt:land` and `/agy-wt:status`.
- End-to-end test suite in throwaway repositories, covering the state machine, the AGY hook contracts,
  `open`, and `agy plugin validate --strict`.
