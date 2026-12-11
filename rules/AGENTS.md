# agy-wt worktree rules

These rules keep parallel conversations in one repository from overwriting each other's work.

- **One flat worktree per task**: Create it under `.agents/worktrees/<name>` on branch `agy-wt-<name>` with `/agy-wt:worktree` (or `agy-wt start`). Never stack a worktree on another worktree and never copy the repository elsewhere, because a copy outside `.git` drifts and its changes get lost.
- **Work where you are bound**: When this conversation is bound to a worktree, perform every edit, build, test and small-step commit explicitly inside that worktree path. The main checkout is shared with other conversations; reading reference files there is fine, writing there is not.
- **Never destroy history or someone else's work**: Never force-push. Never run `git rebase --abort` or `git rebase --skip` on your own initiative, because both discard resolved work. Never stash, reset or overwrite dirty files in the main checkout that overlap with a landing; report them instead.
- **Land through agy-wt**: Land with `/agy-wt:land` (or `agy-wt land`) onto the recorded base branch, and let it remove the worktree right after landing unless the user asked for `--pr` or `--keep`. The landing lock, the ancestry check and the cleanup only hold when landing goes through agy-wt.
