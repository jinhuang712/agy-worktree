#!/usr/bin/env python3
"""agy-worktree: deterministic git state machine behind agy-wt worktrees and single-step landing.

Stdlib only. Every subcommand prints one JSON object on stdout, except `hook`, which prints one AGY hook
result and always exits 0, and `open`, which execs agy unless --dry-run is given.
Exit codes: 0 ok, 1 error or failed precondition, 7 merge conflicts pending, 8 verify failed,
9 landed but push failed.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

try:
    import fcntl
except ImportError:  # no flock (Windows): landings are then not serialized
    fcntl = None

EXIT_OK, EXIT_ERR, EXIT_CONFLICT, EXIT_VERIFY, EXIT_PUSH = 0, 1, 7, 8, 9
BRANCH_PREFIX = "agy-wt-"
WT_DIR = ".agents/worktrees"
STASH_TAG = "agy-wt:"
CONFIG_FILE = ".agents/agy-wt.json"
STATE_DIR_NAME = "agy-wt"  # under the git common dir: .git/agy-wt/
SESSION_ENV = "ANTIGRAVITY_CONVERSATION_ID"
DEFAULT_LOCKFILES = ["package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock",
                     "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock"]
DIFF_LIMIT = 6000  # chars of diff context per conflicted file
LOCK_TIMEOUT = 300  # seconds a landing waits for another one; "lockTimeoutSec"
MAX_STACK_CHECK = 200  # local branches examined when deciding whether a foreign worktree is stacked
SESSION_TTL_HOURS = 12  # another session counts as live this long after its last edit; "sessionTtlHours"
SESSION_PRUNE_DAYS = 7  # `start` deletes session files untouched for this long
GC_MIN_AGE_HOURS = 24  # `gc` leaves worktrees alone that saw activity this recently; "gcMinAgeHours"
PUSH_TIMEOUT = 120  # seconds `git push` may take; below LOCK_TIMEOUT so a hung remote frees the lock
SESSION_START_LIMIT = 8  # worktrees the SessionStart notice lists
ANNOUNCED_SUFFIX = ".announced.json"  # in .git/agy-wt/active/: the binding the model was last told about
CONFLICT_MARKER = re.compile(r"^(<{7}|={7}|>{7})( |$)", re.M)


class WtError(Exception):
    def __init__(self, msg: str, code: int = EXIT_ERR, **extra):
        super().__init__(msg)
        self.code, self.extra = code, extra


# --- git helpers -------------------------------------------------------------

def git_env(extra: dict | None = None) -> dict:
    e = dict(os.environ, GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    if extra:
        e.update(extra)
    return e


def git(*args: str, cwd: str | Path | None = None, check: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, env=git_env())
    if check and p.returncode != 0:
        raise WtError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def git_rc(*args: str, cwd: str | Path | None = None) -> tuple[int, str, str]:
    p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, env=git_env())
    return p.returncode, p.stdout, p.stderr


def is_ancestor(a: str, b: str, cwd: str | Path) -> bool:
    return git_rc("merge-base", "--is-ancestor", a, b, cwd=cwd)[0] == 0


def same_path(a: str | Path | None, b: str | Path | None) -> bool:
    return bool(a) and bool(b) and os.path.realpath(str(a)) == os.path.realpath(str(b))


class Repo:
    def __init__(self, cwd: str | None = None):
        self.cwd = Path(cwd or os.getcwd()).resolve()
        rc, out, _ = git_rc("rev-parse", "--show-toplevel", cwd=self.cwd)
        if rc:
            raise WtError(f"not inside a git repository: {self.cwd}")
        self.root = Path(out.strip())
        self.common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.root).strip())
        self.gitdir = Path(git("rev-parse", "--path-format=absolute", "--git-dir", cwd=self.root).strip())
        self.main_root = self._main_root()

    def _main_root(self) -> Path:
        for wt in self.worktrees():
            return Path(wt["path"])  # the first entry is always the main worktree
        return self.root

    @property
    def is_main(self) -> bool:
        return same_path(self.root, self.main_root)

    def worktrees(self) -> list[dict]:
        out = git("worktree", "list", "--porcelain", cwd=self.root)
        res, cur = [], {}
        for line in out.splitlines():
            if not line.strip():
                if cur:
                    res.append(cur)
                cur = {}
                continue
            k, _, v = line.partition(" ")
            if k == "worktree":
                cur["path"] = v
            elif k == "branch":
                cur["branch"] = v.removeprefix("refs/heads/")
            elif k in ("detached", "bare", "locked", "prunable"):
                cur[k] = True
        if cur:
            res.append(cur)
        return res

    def branch(self) -> str | None:
        rc, out, _ = git_rc("symbolic-ref", "--quiet", "--short", "HEAD", cwd=self.root)
        return out.strip() if rc == 0 else None

    def sha(self, ref: str) -> str:
        return git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=self.root).strip()

    def ref_exists(self, ref: str) -> bool:
        return git_rc("rev-parse", "--verify", "--quiet", ref, cwd=self.root)[0] == 0

    def cfg(self, key: str) -> str | None:
        rc, out, _ = git_rc("config", "--get", key, cwd=self.root)
        return out.strip() if rc == 0 else None

    def set_cfg(self, key: str, val: str):
        git("config", key, val, cwd=self.root)

    def status(self, cwd: Path | None = None) -> list[dict]:
        """Porcelain v1 -z with all untracked files. Paths are relative to the worktree root."""
        out = git("status", "--porcelain=v1", "-z", "--untracked-files=all", cwd=cwd or self.root)
        items, parts, i = [], out.split("\0"), 0
        while i < len(parts):
            rec = parts[i]
            if not rec:
                i += 1
                continue
            xy, path = rec[:2], rec[3:]
            entry = {"xy": xy, "path": path}
            if xy[0] in "RC" or xy[1] in "RC":
                i += 1
                entry["orig"] = parts[i]
            items.append(entry)
            i += 1
        return items

    def rebase_in_progress(self) -> bool:
        return (self.gitdir / "rebase-merge").exists() or (self.gitdir / "rebase-apply").exists()

    def find_stash(self, tag: str) -> str | None:
        out = git("stash", "list", "--format=%gd%x00%gs", cwd=self.root)
        for line in out.splitlines():
            ref, _, msg = line.partition("\0")
            if msg.endswith(f": {tag}") or msg == tag:
                return ref
        return None

    # state ---------------------------------------------------------------
    @property
    def state_dir(self) -> Path:
        d = self.common / STATE_DIR_NAME
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def sessions_dir(self) -> Path:
        d = self.state_dir / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def active_dir(self) -> Path:
        d = self.state_dir / "active"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # sessions ------------------------------------------------------------
    def session_file(self, sid: str) -> Path:
        return self.sessions_dir / f"{safe_sid(sid)}.txt"

    @staticmethod
    def session_lines(f: Path) -> list[tuple[str | None, str]]:
        """(worktree root, path) per line; root is None on lines without a root column."""
        out = []
        for ln in f.read_text().splitlines():
            if ln:
                root, sep, p = ln.partition("\t")
                out.append((root, p) if sep else (None, ln))
        return out

    def session_files(self, sid: str) -> set[str]:
        """Paths this session edited in this checkout."""
        f = self.session_file(sid)
        if not f.exists():
            return set()
        return {p for root, p in self.session_lines(f) if root is None or same_path(root, self.root)}

    def session_ttl(self) -> float:
        """Seconds another session counts as live after its last edit."""
        try:
            return float(self.config().get("sessionTtlHours", SESSION_TTL_HOURS)) * 3600
        except (WtError, ValueError, TypeError):
            return SESSION_TTL_HOURS * 3600

    def other_session_files(self, sid: str) -> dict[str, list[str]]:
        """path -> [session ids] for every recently active session other than sid, in this checkout."""
        res: dict[str, list[str]] = {}
        cutoff = time.time() - self.session_ttl()
        mine = safe_sid(sid)
        for f in self.sessions_dir.glob("*.txt"):
            try:
                if f.stem == mine or f.stat().st_mtime < cutoff:
                    continue
                lines = self.session_lines(f)
            except OSError:
                continue
            for root, p in lines:
                if root is None or same_path(root, self.root):
                    res.setdefault(p, []).append(f.stem)
        return res

    def live_sessions(self, ttl: float) -> dict[str, list[tuple[str, float]]]:
        """realpath of a checkout -> [(session id, last edit time)] for sessions active within ttl."""
        res: dict[str, list[tuple[str, float]]] = {}
        cutoff = time.time() - ttl
        for f in self.sessions_dir.glob("*.txt"):
            try:
                mtime = f.stat().st_mtime
                if mtime < cutoff:
                    continue
                roots = {r for r, _ in self.session_lines(f) if r}
            except OSError:
                continue
            for root in roots:
                res.setdefault(os.path.realpath(root), []).append((f.stem, mtime))
        return res

    def record_session(self, sid: str, root: Path | str, paths: list[str]):
        """Append `root<TAB>path` lines. A repeat edit only refreshes the mtime, the liveness signal."""
        f = self.session_file(sid)
        have = set(f.read_text().splitlines()) if f.exists() else set()
        new = [f"{root}\t{p}" for p in paths if f"{root}\t{p}" not in have]
        if new:
            with f.open("a") as fh:
                fh.write("\n".join(new) + "\n")
        elif f.exists():
            os.utime(f, None)

    def prune_sessions(self, days: float = SESSION_PRUNE_DAYS) -> int:
        cutoff, n = time.time() - days * 86400, 0
        for f in self.sessions_dir.glob("*.txt"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except OSError:
                pass
        return n

    # config --------------------------------------------------------------
    def config(self) -> dict:
        for base in (self.main_root, self.root):
            f = base / CONFIG_FILE
            if f.exists():
                try:
                    data = json.loads(f.read_text())
                except json.JSONDecodeError as e:
                    raise WtError(f"invalid {f}: {e}")
                if not isinstance(data, dict):
                    raise WtError(f"invalid {f}: top level must be a JSON object")
                return data
        return {}

    def lock_timeout(self) -> float:
        try:
            return float(self.config().get("lockTimeoutSec", LOCK_TIMEOUT))
        except (ValueError, TypeError):
            return float(LOCK_TIMEOUT)


def safe_sid(sid: str) -> str:
    """A session id usable as a file name: no path separators, so no path traversal."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(sid)).strip(".")
    if not s:
        raise WtError(f"session id {sid!r} is empty after sanitizing")
    return s


def session_id(explicit: str | None) -> str:
    sid = explicit or os.environ.get(SESSION_ENV)
    if not sid:
        raise WtError(f"no session id: pass --session or run inside Antigravity ({SESSION_ENV})")
    return sid


def sanitize(name: str) -> str:
    name = name.strip().removeprefix(BRANCH_PREFIX)
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    if not name:
        raise WtError("worktree name is empty after sanitizing")
    return name


def emit(obj: dict, code: int = EXIT_OK) -> NoReturn:
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    sys.exit(code)


def kind_of(path: str, cfg: dict) -> str | None:
    for pat in cfg.get("lockfiles", DEFAULT_LOCKFILES):
        if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(os.path.basename(path), pat):
            return "lockfile"
    for pat in cfg.get("migrations", []):
        if fnmatch.fnmatch(path, pat):
            return "migration"
    return None


# --- active bindings ----------------------------------------------------------

def binding_file(repo: Repo, sid: str) -> Path:
    return repo.active_dir / f"{safe_sid(sid)}.json"


def write_binding(repo: Repo, sid: str, wt_path: Path, branch: str, base: str) -> Path:
    f = binding_file(repo, sid)
    data = {"worktree": os.path.realpath(wt_path), "branch": branch, "base": base, "bound_at": time.time()}
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, f)
    return f


def read_binding(repo: Repo, sid: str) -> tuple[dict | None, bool]:
    """(binding, stale_cleaned). A binding whose worktree is gone or no longer registered is deleted."""
    f = binding_file(repo, sid)
    if not f.exists():
        return None, False
    try:
        data = json.loads(f.read_text())
        wt = data.get("worktree") if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        wt = None
    registered = {os.path.realpath(w["path"]) for w in repo.worktrees()}
    if not wt or not Path(wt).is_dir() or os.path.realpath(wt) not in registered:
        f.unlink(missing_ok=True)
        return None, True
    return data, False


def purge_bindings_for_worktree(repo: Repo, wt_path: str | Path) -> list[str]:
    """Delete every active binding that points at wt_path. Returns the session ids unbound."""
    target, gone = os.path.realpath(str(wt_path)), []
    for f in repo.active_dir.glob("*.json"):
        if f.name.endswith(ANNOUNCED_SUFFIX):
            continue  # what the PreInvocation hook told the model; it clears itself on the next turn
        try:
            wt = json.loads(f.read_text()).get("worktree")
        except (OSError, json.JSONDecodeError, AttributeError):
            continue
        if wt and os.path.realpath(wt) == target:
            f.unlink(missing_ok=True)
            gone.append(f.stem)
    return gone


def cmd_active(args):
    repo = Repo()
    sid = session_id(args.session)
    data, stale = read_binding(repo, sid)
    if stale or data is None:
        emit({"ok": True, "active": False, "session": sid, **({"stale_cleaned": True} if stale else {})})
    emit({"ok": True, "active": True, "session": sid, **data})


def cmd_unbind(args):
    repo = Repo()
    sid = session_id(args.session)
    f = binding_file(repo, sid)
    existed = f.exists()
    f.unlink(missing_ok=True)
    emit({"ok": True, "unbound": existed, "session": sid})


# --- track (hook) -------------------------------------------------------------

def track_fields(data: dict) -> tuple[str | None, str | None, str | None]:
    """(path, session id, cwd) from an AGY hook payload, or from the generic fallback fields."""
    call = data.get("toolCall") or {}
    cargs = call.get("args") if isinstance(call, dict) else None
    cargs = cargs if isinstance(cargs, dict) else {}
    ti = data.get("tool_input") or {}
    ti = ti if isinstance(ti, dict) else {}
    path = cargs.get("Path") or ti.get("file_path") or ti.get("notebook_path")
    sid = data.get("conversationId") or data.get("session_id")
    return path, sid, data.get("cwd")


def cmd_track(_args):
    """Hook: record a file this session edited. Fails open: never errors, always exits 0."""
    try:
        data = json.load(sys.stdin)
        path, sid, cwd = track_fields(data if isinstance(data, dict) else {})
        if not path or not sid or not isinstance(path, str):
            emit({"ok": True, "recorded": False, "reason": "no path or session id"})
        p = Path(path)
        if not p.is_absolute():
            p = Path(cwd or os.getcwd()) / p
        repo = Repo(str(p.parent if p.parent.exists() else cwd or os.getcwd()))
        rel = os.path.relpath(os.path.realpath(p), os.path.realpath(repo.root))
        if rel.startswith(".."):
            emit({"ok": True, "recorded": False, "reason": "path is outside the repository"})
        repo.record_session(sid, repo.root, [rel])
        emit({"ok": True, "recorded": True, "path": rel, "root": str(repo.root)})
    except SystemExit:
        raise
    except Exception as e:  # fail open: a hook must never block the editor
        emit({"ok": True, "recorded": False, "reason": f"{type(e).__name__}: {e}"})


# --- plan ---------------------------------------------------------------------

def classify(repo: Repo, sid: str) -> dict:
    ours, theirs = repo.session_files(sid), repo.other_session_files(sid)
    groups = {"ours": [], "theirs": [], "shared": [], "unknown": []}
    for it in repo.status():
        p = it["path"]
        entry = {"path": p, "xy": it["xy"]}
        if "orig" in it:
            entry["orig"] = it["orig"]
        mine, other = p in ours, p in theirs
        if mine and other:
            entry["sessions"] = theirs[p]
            groups["shared"].append(entry)
        elif mine:
            groups["ours"].append(entry)
        elif other:
            entry["sessions"] = theirs[p]
            groups["theirs"].append(entry)
        else:
            groups["unknown"].append(entry)
    return groups


def cmd_plan(args):
    repo = Repo()
    sid = session_id(args.session)
    br = repo.branch()
    groups = classify(repo, sid)
    warnings = []
    if br is None:
        warnings.append("HEAD is detached; a worktree needs a branch to land back to")
    if br and br.startswith(BRANCH_PREFIX):
        warnings.append(f"already on {br}; stacking worktrees is not supported")
    if repo.rebase_in_progress():
        warnings.append("a rebase is in progress in this checkout")
    emit({
        "ok": True, "branch": br, "head": repo.sha("HEAD") if repo.ref_exists("HEAD") else None,
        "root": str(repo.root), "session": sid,
        "suggested_take": [e["path"] for e in groups["ours"]],
        **groups, "warnings": warnings,
        "existing": [w for w in repo.worktrees() if w.get("branch", "").startswith(BRANCH_PREFIX)],
    })


# --- start --------------------------------------------------------------------

def ensure_excluded(repo: Repo):
    if git_rc("check-ignore", "-q", f"{WT_DIR}/x", cwd=repo.main_root)[0] == 0:
        return
    exclude = repo.common / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    line = f"/{WT_DIR}/"
    if not exclude.exists() or line not in exclude.read_text().splitlines():
        with exclude.open("a") as fh:
            fh.write(f"\n# added by agy-worktree\n{line}\n")


def copy_worktreeinclude(repo: Repo, dest: Path) -> list[str]:
    inc = repo.main_root / ".worktreeinclude"
    if not inc.exists():
        return []
    patterns = [ln.strip() for ln in inc.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    ignored = git("ls-files", "--others", "--ignored", "--exclude-standard", "-z", cwd=repo.main_root).split("\0")
    copied = []
    for rel in ignored:
        if not rel or rel == WT_DIR or rel.startswith(WT_DIR + "/"):
            continue
        if any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.rstrip("/") + "/*") for p in patterns):
            src, dst = repo.main_root / rel, dest / rel
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(rel)
    return copied


def fork_preflight(repo: Repo, raw_name: str, takes: list[str], allow_nested: bool) -> dict:
    """Everything `start` and `open` check before they change anything. Raises WtError."""
    name = sanitize(raw_name)
    branch = BRANCH_PREFIX + name
    base = repo.branch()
    if base is None:
        raise WtError("HEAD is detached; check out a branch first")
    if base.startswith(BRANCH_PREFIX):
        raise WtError(f"already on {base}; stacking worktrees is not supported")
    if repo.rebase_in_progress():
        raise WtError("a rebase is in progress; finish or abort it first")
    if not repo.is_main and not allow_nested:
        raise WtError(f"run this from the main checkout ({repo.main_root}), not from another worktree")
    wt_path = repo.main_root / WT_DIR / name
    tag = STASH_TAG + name
    stash = repo.find_stash(tag)
    if repo.ref_exists(f"refs/heads/{branch}") and not stash:
        raise WtError(f"branch {branch} already exists (use a different name or `agy-wt abandon {name}`)")
    if wt_path.exists() and any(wt_path.iterdir()):
        raise WtError(f"{wt_path} already exists")
    dirty = {it["path"]: it for it in repo.status()}
    take: list[str] = []
    for p in takes or []:
        p = os.path.relpath((repo.root / p).resolve(strict=False), repo.root.resolve())
        if p not in dirty:
            raise WtError(f"--take {p}: not a modified or untracked path")
        take.append(p)
        if "orig" in dirty[p]:
            take.append(dirty[p]["orig"])
    return {"name": name, "branch": branch, "base": base, "wt_path": wt_path, "tag": tag, "stash": stash,
            "take": take}


def create_worktree(repo: Repo, raw_name: str, sid: str, takes: list[str], allow_nested: bool,
                    bind: bool) -> dict:
    """Create agy-wt-<name> at .agents/worktrees/<name> from the current branch, moving `takes` into it.
    An empty sid records no session: no edit log and no binding."""
    pf = fork_preflight(repo, raw_name, takes, allow_nested)
    name, branch, base, wt_path, tag, take = pf["name"], pf["branch"], pf["base"], pf["wt_path"], pf["tag"], pf["take"]
    resumed_stash = pf["stash"]
    base_sha = repo.sha("HEAD")
    steps = []

    if take and not resumed_stash:
        # a staged deletion or the source of a staged rename is gone from the index, so its pathspec
        # would match nothing; unstage it first (same content, the deletion just becomes unstaged)
        for p in take:
            if git_rc("ls-files", "--error-unmatch", "--", p, cwd=repo.root)[0] \
                    and git_rc("cat-file", "-e", f"HEAD:{p}", cwd=repo.root)[0] == 0:
                git("reset", "-q", "--", p, cwd=repo.root)
        git("stash", "push", "--include-untracked", "-m", tag, "--", *take, cwd=repo.root)
        resumed_stash = repo.find_stash(tag)
        steps.append(f"stashed {len(take)} path(s) as {tag}")
    elif resumed_stash:
        steps.append(f"resuming from leftover stash {resumed_stash} ({tag})")

    ensure_excluded(repo)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    if repo.ref_exists(f"refs/heads/{branch}"):
        git("worktree", "add", str(wt_path), branch, cwd=repo.main_root)
    else:
        git("worktree", "add", str(wt_path), "-b", branch, base_sha, cwd=repo.main_root)
    steps.append(f"created worktree {wt_path} on {branch}")

    repo.set_cfg(f"branch.{branch}.agyWtBase", base)
    repo.set_cfg(f"branch.{branch}.agyWtBaseSha", base_sha)
    repo.set_cfg(f"branch.{branch}.agyWtSession", sid)
    repo.set_cfg(f"branch.{branch}.agyWtPath", str(wt_path))

    applied: list[str] = []
    if resumed_stash:
        rc, _, err = git_rc("stash", "apply", resumed_stash, cwd=wt_path)
        if rc:
            raise WtError(f"stash apply failed in worktree; stash {resumed_stash} kept: {err.strip()}",
                          worktree=str(wt_path), stash=resumed_stash)
        applied = [it["path"] for it in repo.status(cwd=wt_path)]
        git("stash", "drop", resumed_stash, cwd=repo.root)
        steps.append(f"applied {len(applied)} path(s) into worktree and dropped stash")

    copied = copy_worktreeinclude(repo, wt_path)
    if copied:
        steps.append(f"copied {len(copied)} .worktreeinclude file(s)")

    # the moved files are now edited in the worktree: keep them ours there, so `plan` inside it still works
    if applied and sid:
        repo.record_session(sid, os.path.realpath(wt_path), applied)
    pruned = repo.prune_sessions()
    if pruned:
        steps.append(f"pruned {pruned} stale session file(s)")
    bound = bool(bind and sid)
    if bound:
        write_binding(repo, sid, wt_path, branch, base)
        steps.append(f"bound session {sid} to {wt_path}")
    return {
        "ok": True, "name": name, "branch": branch, "base": base, "base_sha": base_sha,
        "worktree": str(wt_path), "taken": applied, "copied": copied, "bound": bound, "steps": steps,
    }


def cmd_start(args):
    repo = Repo()
    sid = session_id(args.session)
    emit(create_worktree(repo, args.name, sid, args.take, args.allow_nested, not args.no_bind))


# --- open (CLI launcher) --------------------------------------------------------

OPEN_FLAGS = {"--dry-run": "dry_run", "--allow-nested": "allow_nested"}


def split_open_args(args):
    """Move agy-wt's own `open` flags that follow the name out of the agy arguments. Scanning stops at
    `--` (dropped) or at the first other token: everything from there on is passed to agy unchanged."""
    rest = list(args.agy_args or [])
    while rest:
        tok = rest[0]
        if tok == "--":
            rest.pop(0)
            break
        if tok in OPEN_FLAGS:
            setattr(args, OPEN_FLAGS[tok], True)
            rest.pop(0)
        elif tok == "--session" and len(rest) > 1:
            args.session = rest[1]
            del rest[:2]
        elif tok.startswith("--session="):
            args.session = tok.partition("=")[2]
            rest.pop(0)
        elif tok == "--take":
            rest.pop(0)
            while rest and not rest[0].startswith("-"):
                args.take.append(rest.pop(0))
        else:
            break
    args.agy_args = rest


def cmd_open(args):
    """Create (or reopen) a worktree and exec agy inside it. --dry-run changes nothing and execs nothing."""
    split_open_args(args)
    repo = Repo()
    sid = args.session or os.environ.get(SESSION_ENV) or ""
    name = sanitize(args.name)
    branch = BRANCH_PREFIX + name
    wt_path = repo.main_root / WT_DIR / name
    reg = next((w for w in repo.worktrees() if same_path(w["path"], wt_path)), None)
    reopened = not args.take and wt_path.is_dir() and reg is not None and reg.get("branch") == branch
    agy_bin = os.environ.get("AGY_BIN") or shutil.which("agy")
    if not agy_bin and not args.dry_run:
        raise WtError("agy binary not found on PATH; set AGY_BIN or install Antigravity CLI")
    info: dict = {"ok": True, "name": name, "branch": branch, "worktree": str(wt_path), "reopened": reopened}
    if reopened:
        info["base"] = repo.cfg(f"branch.{branch}.agyWtBase")
    elif args.dry_run:
        pf = fork_preflight(repo, name, args.take, args.allow_nested)
        info.update(base=pf["base"], take=pf["take"])
    else:
        info.update(create_worktree(repo, name, sid, args.take, args.allow_nested, bind=False))
    cmd = [agy_bin or "agy", *args.agy_args]
    if args.dry_run:
        emit({**info, "dry_run": True, "cmd": cmd, "cwd": str(wt_path)})
    print(f"agy-wt: {'reopening' if reopened else 'opened'} {wt_path} on {branch}; starting agy there",
          file=sys.stderr, flush=True)
    os.chdir(str(wt_path))
    os.execvp(agy_bin, cmd)


# --- metadata, adoption and targeting ------------------------------------------

def wt_meta(repo: Repo, branch: str) -> dict:
    base = repo.cfg(f"branch.{branch}.agyWtBase")
    if not base:
        raise WtError(f"{branch} has no agyWtBase metadata; run `agy-wt adopt` first")
    return {
        "branch": branch, "base": base,
        "base_sha": repo.cfg(f"branch.{branch}.agyWtBaseSha"),
        "session": repo.cfg(f"branch.{branch}.agyWtSession"),
        "path": repo.cfg(f"branch.{branch}.agyWtPath"),
    }


def default_base(repo: Repo, branch: str) -> tuple[str | None, str]:
    """Best guess at the branch a foreign worktree should land on, and why."""
    rc, out, _ = git_rc("symbolic-ref", "--quiet", "--short", "HEAD", cwd=repo.main_root)
    cur = out.strip() if rc == 0 else None
    if cur and cur != branch:
        return cur, "the branch checked out in the main checkout"
    rc, out, _ = git_rc("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=repo.root)
    head = out.strip().removeprefix("origin/") if rc == 0 else None
    if head and head != branch and repo.ref_exists(f"refs/heads/{head}"):
        return head, "origin's default branch"
    for b in ("main", "master"):
        if b != branch and repo.ref_exists(f"refs/heads/{b}"):
            return b, f"the branch named {b}"
    return None, ""


def stacked_on(repo: Repo, branch: str, base: str, fork: str) -> list[str]:
    """Other local branches whose commits `branch` also contains beyond the fork point. Landing on
    `base` would drag those commits along, so the real base is probably one of them."""
    alts = []
    refs = git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=repo.root).split()
    for other in refs[:MAX_STACK_CHECK]:
        if other in (branch, base):
            continue
        rc, mb, _ = git_rc("merge-base", other, branch, cwd=repo.root)
        mb = mb.strip()
        if rc or not mb or mb == fork:
            continue
        if is_ancestor(branch, other, repo.root):
            continue  # `other` was built on top of `branch`, so it cannot be its base
        if is_ancestor(fork, mb, repo.root):
            alts.append(other)
    return alts


def infer_base(repo: Repo, branch: str, base: str | None = None) -> tuple[str, str, str]:
    """(base, why, fork point) for a worktree branch, read-only. Raises WtError when it cannot be told
    unambiguously; the error carries `candidates` when the branch looks stacked on another."""
    how = "given with --base"
    if base is None:
        base, how = default_base(repo, branch)
        if not base:
            raise WtError(f"cannot infer which branch {branch} should land on; run `agy-wt adopt --base <branch>`")
    if base == branch or not repo.ref_exists(f"refs/heads/{base}"):
        raise WtError(f"base branch {base} is not usable for {branch}; run `agy-wt adopt --base <branch>`")
    rc, out, _ = git_rc("merge-base", "--all", base, branch, cwd=repo.root)
    forks = out.split()
    if rc or not forks:
        raise WtError(f"{branch} and {base} share no history")
    if len(forks) > 1:
        raise WtError(f"{branch} and {base} have more than one merge base (criss-cross history), which "
                      "agy-wt cannot rebase safely; land it by hand")
    fork = forks[0]
    if how != "given with --base":
        alts = stacked_on(repo, branch, base, fork)
        if alts:
            raise WtError(f"{branch} also contains commits of {', '.join(alts)}, so it may be stacked on one "
                          f"of them rather than on {base}; choose with `agy-wt adopt --base <branch>`",
                          candidates=[base, *alts])
    return base, how, fork


def adopt_branch(repo: Repo, branch: str, wt_path: Path | None = None, base: str | None = None) -> dict:
    """Record base and fork-point metadata for a worktree branch `start` did not create. Refuses when
    the base is ambiguous instead of guessing."""
    base, how, fork = infer_base(repo, branch, base)
    if wt_path is None:
        wt_path = next((Path(w["path"]) for w in repo.worktrees() if w.get("branch") == branch), None)
    repo.set_cfg(f"branch.{branch}.agyWtBase", base)
    repo.set_cfg(f"branch.{branch}.agyWtBaseSha", fork)
    repo.set_cfg(f"branch.{branch}.agyWtSession", os.environ.get(SESSION_ENV, ""))
    repo.set_cfg(f"branch.{branch}.agyWtPath", str(wt_path or ""))
    m = wt_meta(repo, branch)
    m["adopted"] = {"base": base, "how": how, "fork": fork,
                    "ahead": int(git("rev-list", "--count", f"{fork}..{branch}", cwd=repo.root).strip())}
    return m


def meta_or_adopt(repo: Repo, branch: str) -> dict:
    if repo.cfg(f"branch.{branch}.agyWtBase"):
        return wt_meta(repo, branch)
    return adopt_branch(repo, branch)


def resolve_branch(repo: Repo, name: str) -> str:
    """`agy-wt-<name>` first (what `start` makes), then the branch named exactly `name`, then
    `worktree-<name>`."""
    raw, tried = name.strip(), []
    try:
        first = BRANCH_PREFIX + sanitize(raw)
    except WtError:
        first = None
    for cand in (first, raw, "worktree-" + raw.removeprefix("worktree-")):
        if cand and cand not in tried:
            tried.append(cand)
            if repo.ref_exists(f"refs/heads/{cand}"):
                return cand
    raise WtError(f"no branch found for {name!r} (tried {', '.join(tried)})")


def current_wt(repo: Repo) -> dict:
    br = repo.branch()
    if br is None:  # detached during an in-progress rebase: recover the branch being rebased
        for d in ("rebase-merge", "rebase-apply"):
            hn = repo.gitdir / d / "head-name"
            if hn.exists():
                br = hn.read_text().strip().removeprefix("refs/heads/")
    if not br:
        raise WtError("HEAD is detached; run this inside a worktree that is on a branch")
    if repo.cfg(f"branch.{br}.agyWtBase"):
        return wt_meta(repo, br)
    if repo.is_main:
        raise WtError(f"not inside a linked worktree (on {br}); run this inside the worktree or pass --name")
    return adopt_branch(repo, br, repo.root)


def worktree_of(repo: Repo, m: dict) -> Path | None:
    """The worktree holding m['branch']. Mid-rebase its HEAD is detached and git lists no branch for
    it, so fall back to the recorded path."""
    wts = repo.worktrees()
    for w in wts:
        if w.get("branch") == m["branch"]:
            return Path(w["path"])
    rec = m.get("path")
    if rec:
        for w in wts:
            if same_path(w["path"], rec):
                return Path(w["path"])
    return None


def target_any(repo: Repo, name: str | None, session_explicit: str | None,
               need_worktree: bool = False) -> tuple[Repo | None, dict]:
    """(worktree repo, metadata) for the worktree a command acts on: --name, else the linked worktree
    we run in, else the active binding of this session. The repo is None only when need_worktree is
    False and the branch has no worktree."""
    if name:
        branch = resolve_branch(repo, name)
        m = meta_or_adopt(repo, branch)
        wt = worktree_of(repo, m)
        if wt is None:
            if need_worktree:
                raise WtError(f"{branch} is not checked out in any worktree; check it out in one first")
            return None, m
        return (repo if same_path(wt, repo.root) else Repo(str(wt))), m
    if not repo.is_main:
        return repo, current_wt(repo)
    sid = session_explicit or os.environ.get(SESSION_ENV)
    if sid:
        data, _ = read_binding(repo, sid)
        if data:
            wrepo = Repo(data["worktree"])
            return wrepo, current_wt(wrepo)
    raise WtError("no active worktree binding for this session; run inside a worktree, pass --name, "
                  "or `agy-wt start` one")


def target_wt(repo: Repo, name: str | None, session_explicit: str | None) -> tuple[Repo, dict]:
    """Like target_any, for commands that must run inside the worktree."""
    wrepo, m = target_any(repo, name, session_explicit, need_worktree=True)
    assert wrepo is not None
    return wrepo, m


def cmd_adopt(args):
    repo = Repo()
    if args.name:
        branch = resolve_branch(repo, args.name)
        wt = next((Path(w["path"]) for w in repo.worktrees() if w.get("branch") == branch), None)
    else:
        branch, wt = repo.branch(), repo.root
        if not branch or repo.is_main:
            raise WtError("run `adopt` inside a linked worktree that is on a branch, or pass --name")
    emit({"ok": True, **adopt_branch(repo, branch, wt, args.base)})


def base_checkout(repo: Repo, base: str) -> str | None:
    for w in repo.worktrees():
        if w.get("branch") == base:
            return w["path"]
    return None


def cmd_status(args):
    repo = Repo()
    wrepo, m = target_any(repo, args.name, args.session)
    base, branch = m["base"], m["branch"]
    where = wrepo or repo
    head = "HEAD" if wrepo else branch
    if not where.ref_exists(f"refs/heads/{base}"):
        emit({"ok": False, **m, "base_exists": False, "error": f"base branch {base} no longer exists",
              "worktree": str(wrepo.root) if wrepo else None}, EXIT_ERR)
    base_now = where.sha(base)
    emit({
        "ok": True, **m, "base_exists": True, "base_now": base_now, "base_moved": base_now != m["base_sha"],
        "ahead": int(git("rev-list", "--count", f"{base}..{head}", cwd=where.root).strip()),
        "behind": int(git("rev-list", "--count", f"{head}..{base}", cwd=where.root).strip()),
        "rebased_onto_base": is_ancestor(base, head, where.root),
        "dirty": [it["path"] for it in wrepo.status()] if wrepo else [],
        "rebase_in_progress": wrepo.rebase_in_progress() if wrepo else False,
        "base_checked_out_at": base_checkout(where, base),
        "commits": git("log", "--oneline", f"{base}..{head}", cwd=where.root).splitlines(),
        "worktree": str(wrepo.root) if wrepo else None,
    })


# --- rebase / continue --------------------------------------------------------

def conflict_report(repo: Repo, m: dict) -> dict:
    cfg = repo.config()
    base, branch, fork = m["base"], m["branch"], m["base_sha"]
    files = []
    for it in repo.status():
        xy = it["xy"]
        if "U" not in xy and xy not in ("AA", "DD"):
            continue
        p = it["path"]
        kind = kind_of(p, cfg) or {
            "UU": "content", "AA": "both-added", "DD": "both-deleted",
            "DU": "deleted-by-us(base)", "UD": "deleted-by-them(worktree)",
            "AU": "added-by-us(base)", "UA": "added-by-them(worktree)",
        }.get(xy, "content")
        base_log = git("log", "--oneline", f"{fork}..{base}", "--", p, cwd=repo.root).splitlines()
        base_diff = git("diff", fork, base, "--", p, cwd=repo.root)
        ours_log = git("log", "--oneline", f"{fork}..{branch}", "--", p, cwd=repo.root).splitlines()
        ours_diff = git("diff", fork, branch, "--", p, cwd=repo.root)
        files.append({
            "path": p, "xy": xy, "kind": kind,
            "base_commits": base_log, "base_diff": base_diff[:DIFF_LIMIT],
            "worktree_commits": ours_log, "worktree_diff": ours_diff[:DIFF_LIMIT],
        })
    prog = {}
    rm = repo.gitdir / "rebase-merge"
    if rm.exists():
        for k in ("msgnum", "end"):
            f = rm / k
            if f.exists():
                prog[k] = int(f.read_text().strip() or 0)
    return {
        "ok": False, "state": "conflict", **m, "worktree": str(repo.root), "files": files, "progress": prog,
        "note": ("During rebase the roles are swapped: in conflict markers, `ours`/HEAD is the BASE "
                 "branch and `theirs` is the WORKTREE commit being replayed. Keep the intent of both."),
        "check": cfg.get("check"),
        "next": ("resolve every file, run the check, then `agy-wt continue`; never run "
                 "`git rebase --abort` or `--skip` on your own"),
    }


def finish_rebase_ok(repo: Repo, m: dict) -> dict:
    base_now = repo.sha(m["base"])
    repo.set_cfg(f"branch.{m['branch']}.agyWtBaseSha", base_now)
    m["base_sha"] = base_now
    return {"ok": True, "state": "rebased", **m,
            "commits": git("log", "--oneline", f"{m['base']}..HEAD", cwd=repo.root).splitlines(),
            "next": "`agy-wt verify` (if check/test are configured), then `agy-wt land`"}


def switch_base(repo: Repo, m: dict, onto: str):
    """Point the worktree at a new base branch. Keeps the recorded fork point when it is still an
    ancestor of both the new base and the branch; otherwise forks from their merge base."""
    branch = m["branch"]
    if onto == branch:
        raise WtError(f"--onto {onto} is the worktree branch itself")
    if not repo.ref_exists(f"refs/heads/{onto}"):
        raise WtError(f"--onto {onto}: no such local branch")
    old = m.get("base_sha")
    if old and repo.ref_exists(f"{old}^{{commit}}") and is_ancestor(old, onto, repo.root) \
            and is_ancestor(old, "HEAD", repo.root):
        fork = old
    else:
        rc, out, _ = git_rc("merge-base", onto, "HEAD", cwd=repo.root)
        fork = out.strip()
        if rc or not fork:
            raise WtError(f"{branch} and {onto} share no history")
    m["base"], m["base_sha"] = onto, fork
    repo.set_cfg(f"branch.{branch}.agyWtBase", onto)
    repo.set_cfg(f"branch.{branch}.agyWtBaseSha", fork)


def do_rebase(repo: Repo, m: dict, onto: str | None = None) -> tuple[dict, int]:
    """Rebase the worktree's branch onto its base, inside the worktree `repo`. Returns (report, exit
    code); raises WtError. Never aborts or skips."""
    if repo.rebase_in_progress():
        return conflict_report(repo, m), EXIT_CONFLICT
    dirty = repo.status()
    if dirty:
        raise WtError("worktree is dirty; commit (or stash) before rebasing", dirty=[it["path"] for it in dirty])
    if onto:
        switch_base(repo, m, onto)
    if not repo.ref_exists(f"refs/heads/{m['base']}"):
        raise WtError(f"base branch {m['base']} no longer exists; pass --onto <branch>", base_exists=False)
    base_now = repo.sha(m["base"])
    if is_ancestor(base_now, "HEAD", repo.root):
        return {**finish_rebase_ok(repo, m), "noop": True}, EXIT_OK
    rc, _, err = git_rc("rebase", "--onto", m["base"], m["base_sha"], m["branch"], cwd=repo.root)
    if rc == 0:
        return finish_rebase_ok(repo, m), EXIT_OK
    if repo.rebase_in_progress():
        return conflict_report(repo, m), EXIT_CONFLICT
    raise WtError(f"rebase failed: {err.strip()}")


def cmd_rebase(args):
    wrepo, m = target_wt(Repo(), args.name, args.session)
    emit(*do_rebase(wrepo, m, args.onto))


def unresolved_markers(repo: Repo) -> list[str]:
    out = []
    for it in repo.status():
        if "U" in it["xy"] or it["xy"] in ("AA", "DD"):
            p = repo.root / it["path"]
            if p.is_file():
                try:
                    txt = p.read_text(errors="replace")
                except OSError:
                    txt = ""
                if CONFLICT_MARKER.search(txt):
                    out.append(it["path"])
    return out


def cmd_continue(args):
    wrepo, m = target_wt(Repo(), args.name, args.session)
    if not wrepo.rebase_in_progress():
        raise WtError("no rebase in progress; run `agy-wt rebase`")
    left = unresolved_markers(wrepo)
    if left:
        emit({**conflict_report(wrepo, m), "unresolved_markers": left,
              "next": "conflict markers are still present in the files listed in unresolved_markers"},
             EXIT_CONFLICT)
    git("add", "-A", "--", ".", cwd=wrepo.root)
    rc, _, err = git_rc("rebase", "--continue", cwd=wrepo.root)
    if rc == 0 and not wrepo.rebase_in_progress():
        emit(finish_rebase_ok(wrepo, m))
    if wrepo.rebase_in_progress():
        emit(conflict_report(wrepo, m), EXIT_CONFLICT)
    raise WtError(f"rebase --continue failed: {err.strip()}")


# --- verify -------------------------------------------------------------------

def run_shell(cmd: str, cwd: Path) -> dict:
    p = subprocess.run(cmd, shell=True, cwd=cwd, text=True, capture_output=True)
    return {"cmd": cmd, "rc": p.returncode, "output_tail": (p.stdout + p.stderr)[-4000:]}


def do_verify(repo: Repo, m: dict) -> tuple[dict, int]:
    """Run the configured check, then test, in the worktree. Returns (report, exit code)."""
    cfg = repo.config()
    results, failed = [], False
    for key in ("check", "test"):
        if cfg.get(key):
            r = run_shell(cfg[key], repo.root)
            r["step"] = key
            results.append(r)
            if r["rc"]:
                failed = True
                break
    return ({"ok": not failed, "state": "verify-failed" if failed else "verified", **m, "results": results,
             "configured": bool(results)}, EXIT_VERIFY if failed else EXIT_OK)


def cmd_verify(args):
    wrepo, m = target_wt(Repo(), args.name, args.session)
    emit(*do_verify(wrepo, m))


# --- landing ------------------------------------------------------------------

def cleanup(repo: Repo, m: dict, force_branch: bool) -> list[str]:
    """Remove the worktree, its branch, metadata, leftover stash and any active binding to it."""
    steps = []
    name = m["branch"].removeprefix(BRANCH_PREFIX)
    path = m.get("path") or None
    for w in repo.worktrees():
        if w.get("branch") == m["branch"]:
            path = w["path"]
    if path and Path(path).exists():
        git("worktree", "remove", "--force", path, cwd=repo.main_root)
        steps.append(f"removed worktree {path}")
    git("worktree", "prune", cwd=repo.main_root)
    if repo.ref_exists(f"refs/heads/{m['branch']}"):
        git("branch", "-D" if force_branch else "-d", m["branch"], cwd=repo.main_root)
        steps.append(f"deleted branch {m['branch']}")
    git_rc("config", "--remove-section", f"branch.{m['branch']}", cwd=repo.main_root)
    st = repo.find_stash(STASH_TAG + name)
    if st:
        git("stash", "drop", st, cwd=repo.main_root)
        steps.append(f"dropped leftover stash {st}")
    if path:
        unbound = purge_bindings_for_worktree(repo, path)
        if unbound:
            steps.append(f"removed active binding(s) of session(s) {', '.join(unbound)}")
    return steps


@contextlib.contextmanager
def landing_lock(repo: Repo, timeout: float):
    """Serialize landings across every session sharing this repository (flock on .git/agy-wt/land.lock)."""
    if fcntl is None:
        yield
        return
    path = repo.state_dir / "land.lock"
    fh = path.open("a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise WtError(f"another landing has held {path} for {timeout:g}s; retry in a moment")
                time.sleep(0.2)
        yield
    finally:
        fh.close()  # closing the descriptor releases the lock


def conflict_stop(wt_path: Path, report: dict, why: str) -> NoReturn:
    """Exit 7 during landing: the worktree is mid-rebase and needs its conflicts resolved."""
    emit({**report, "landed": False, "worktree": str(wt_path),
          "next": f"{why}; resolve the files above in {wt_path}, run `agy-wt continue`, then `agy-wt land` again"},
         EXIT_CONFLICT)


def rebase_before_landing(m: dict, wt_path: Path) -> dict:
    """The base moved after the worktree's own rebase. Redo the rebase and the check/test in place under
    the landing lock. Conflicts stop with exit 7, a failing check/test with exit 8; nothing lands."""
    wrepo = Repo(str(wt_path))
    behind = int(git("rev-list", "--count", f"{m['branch']}..{m['base']}", cwd=wrepo.root).strip())
    report, code = do_rebase(wrepo, dict(m))
    if code == EXIT_CONFLICT:
        conflict_stop(wt_path, report, f"{m['base']} moved while landing and the rebase conflicts")
    verdict, vcode = do_verify(wrepo, dict(m))
    if vcode:
        emit({**verdict, "landed": False, "rebased_during_finish": True, "worktree": str(wt_path),
              "next": f"{m['base']} moved while landing and check/test fail on the rebased tree; fix it in "
                      "the worktree, commit, then `agy-wt land` again"}, vcode)
    return {"rebased_during_finish": True, "base_moved_by": behind, "verified": verdict["configured"]}


def push_remote(repo: Repo) -> str | None:
    """`"push": true` means origin; a string names the remote; anything else means no push."""
    v = repo.config().get("push")
    if v is True:
        return "origin"
    return v if isinstance(v, str) and v else None


def push_base(repo: Repo, base: str, remote: str, where: str | None) -> dict:
    """Push the landed base branch. Never forces: a rejected push is reported, and the landing stands."""
    cwd = where or str(repo.root)
    if git_rc("remote", "get-url", remote, cwd=cwd)[0]:
        return {"ok": False, "remote": remote, "error": f"no remote named {remote}"}
    ref = f"refs/heads/{base}"
    try:
        p = subprocess.run(["git", "push", remote, f"{ref}:{ref}"], cwd=cwd, text=True, capture_output=True,
                           timeout=PUSH_TIMEOUT, env=git_env())
    except subprocess.TimeoutExpired:
        return {"ok": False, "remote": remote, "error": f"git push did not finish within {PUSH_TIMEOUT}s"}
    if p.returncode:
        return {"ok": False, "remote": remote, "error": (p.stderr or p.stdout).strip()[-1500:]}
    return {"ok": True, "remote": remote, "ref": base, "sha": repo.sha(base)}


def finish_locked(repo: Repo, args, m: dict, branch: str, extra: dict | None = None):
    """Land `branch` onto its base and clean up. Runs under the landing lock; always emits."""
    extra = extra or {}
    base = m["base"]
    if not repo.ref_exists(f"refs/heads/{base}"):
        raise WtError(f"base branch {base} no longer exists; run `agy-wt land --onto <branch>`", base_exists=False)
    wt_path = worktree_of(repo, m)
    if wt_path:
        wrepo = Repo(str(wt_path))
        if wrepo.rebase_in_progress():
            conflict_stop(wt_path, conflict_report(wrepo, m), "a rebase is still in progress in the worktree")
        dirty = wrepo.status()
        if dirty:
            raise WtError("worktree has uncommitted changes; commit them first", dirty=[it["path"] for it in dirty])
    rebased = None
    if not is_ancestor(base, branch, repo.root):
        if not wt_path:
            raise WtError(f"{branch} is not rebased onto {base} and has no worktree to rebase in; "
                          "check it out in a worktree and run `agy-wt rebase` there first")
        rebased = rebase_before_landing(m, wt_path)

    commits = git("log", "--oneline", f"{base}..{branch}", cwd=repo.root).splitlines()
    if not commits:
        steps = ["nothing to land: worktree has no commits beyond base"]
        if not args.keep:
            steps += cleanup(repo, m, force_branch=True)
        emit({"ok": True, "state": "landed", "landed": 0, "base": base, "base_now": repo.sha(base),
              "commits": [], "steps": steps, "kept": bool(args.keep), **extra})

    where = base_checkout(repo, base)
    steps = []
    if rebased:
        steps.append(f"rebased {branch} onto {base} in place ({rebased['base_moved_by']} new commit(s) "
                     "since its own rebase)")
    target_sha = repo.sha(branch)

    if args.squash:
        if not where:
            raise WtError(f"--squash needs {base} checked out somewhere (it is not); check it out or land "
                          "without --squash")
        msg = args.message or ("Land " + branch + "\n\n" + "\n".join(commits))
        rc, _, err = git_rc("merge", "--squash", branch, cwd=where)
        if rc:
            raise WtError(f"squash merge refused: {err.strip()}", checkout=where)
        git("commit", "-q", "-m", msg, cwd=where)
        if git("diff", "--stat", base, branch, cwd=where).strip():
            raise WtError("squash result differs from the worktree tree; nothing cleaned up")
        steps.append(f"squash-merged {len(commits)} commit(s) into {base} at {where}")
        force_branch = True
    else:
        if where:
            rc, _, err = git_rc("merge", "--ff-only", branch, cwd=where)
            if rc:
                raise WtError(f"fast-forward of {base} at {where} refused (usually uncommitted changes there "
                              f"overlapping with this landing): {err.strip()}", checkout=where)
            steps.append(f"fast-forwarded {base} at {where}")
        else:
            git("branch", "-f", base, branch, cwd=repo.root)
            steps.append(f"moved ref {base} (not checked out anywhere)")
        force_branch = False
        if not is_ancestor(target_sha, base, repo.root):
            raise WtError("verification failed: worktree head is not an ancestor of base after landing; "
                          "nothing cleaned up")

    remote = None if args.no_push else push_remote(repo)
    push = push_base(repo, base, remote, where) if remote else None
    if not args.keep:
        steps += cleanup(repo, m, force_branch=force_branch)
    out = {"ok": True, "state": "landed", "landed": len(commits), "base": base, "base_now": repo.sha(base),
           "commits": commits, "steps": steps, "kept": bool(args.keep), **extra, **(rebased or {}),
           **({"adopted": m["adopted"]} if "adopted" in m else {})}
    if push:
        out["push"] = push
    emit(out, EXIT_OK if not push or push["ok"] else EXIT_PUSH)


def cmd_land(args):
    """Single-step landing: adopt if needed, rebase onto the base, verify, then (unless --prepare-only)
    fast-forward under the landing lock and clean up. Dirty exits 1, conflicts 7, red check/test 8."""
    wrepo, m = target_wt(Repo(), args.name, args.session)
    report, code = do_rebase(wrepo, m, args.onto)
    if code:
        emit(report, code)
    rebased = not report.get("noop", False)
    verdict, vcode = do_verify(wrepo, dict(m))
    if vcode:
        emit({**verdict, "rebased": rebased}, vcode)
    adopted = {"adopted": m["adopted"]} if "adopted" in m else {}
    if args.prepare_only:
        emit({"ok": True, "state": "ready", **m, "rebased": rebased, "commits": report["commits"],
              "worktree": str(wrepo.root),
              "verify": {"configured": verdict["configured"], "results": verdict["results"]},
              "finish": m["branch"].removeprefix(BRANCH_PREFIX), **adopted,
              "next": "`agy-wt finish --name <finish>` from the main checkout"})
    repo_main = Repo(str(wrepo.main_root))
    os.chdir(str(repo_main.main_root))  # the worktree we may run in is about to be removed
    m = {k: v for k, v in m.items() if k != "adopted"}
    with landing_lock(repo_main, repo_main.lock_timeout()):
        finish_locked(repo_main, args, m, m["branch"], {"rebased": rebased, **adopted})


def cmd_finish(args):
    repo = Repo()
    branch = resolve_branch(repo, args.name)
    m = meta_or_adopt(repo, branch)
    wt_path = worktree_of(repo, m)
    if repo.branch() == branch or (wt_path and same_path(repo.root, wt_path)):
        raise WtError("run `finish` from the main checkout (or `agy-wt -C <main checkout> finish`), "
                      "not inside the worktree it removes")
    repo_main = Repo(str(repo.main_root))
    with landing_lock(repo_main, repo_main.lock_timeout()):
        finish_locked(repo_main, args, m, branch)


# --- abandon / list / gc ------------------------------------------------------

def applied_paths(main: Path, before: str) -> list[str]:
    """Paths whose index entry differs from the tree `before`, renames split into both sides."""
    out = git("diff-index", "--cached", "--name-only", "-z", "--no-renames", before, cwd=main)
    return [p for p in out.split("\0") if p]


def cmd_abandon(args):
    repo = Repo()
    branch = resolve_branch(repo, args.name)
    m = meta_or_adopt(repo, branch)
    wt_path = worktree_of(repo, m)
    if repo.branch() == branch or (wt_path and same_path(repo.root, wt_path)):
        raise WtError("run `abandon` from the main checkout, not inside the worktree it removes")
    main = repo.main_root
    steps, patch_file = [], None
    if not args.discard:
        fork = m["base_sha"]
        if wt_path and wt_path.exists():
            git("add", "-A", cwd=wt_path)
            patch = git("diff", "--binary", fork, "--cached", cwd=wt_path)
        else:
            patch = git("diff", "--binary", fork, branch, cwd=main)
        if patch.strip():
            patch_file = repo.state_dir / f"abandon-{sanitize(branch)}.patch"
            patch_file.write_text(patch)
            index_before = git("write-tree", cwd=main).strip()  # fails on unmerged entries: nothing applied
            rc, _, err = git_rc("apply", "--3way", str(patch_file), cwd=main)
            if rc:
                emit({"ok": False, "error": "could not apply changes back cleanly; worktree left intact",
                      "patch": str(patch_file), "stderr": err.strip()[-2000:]}, EXIT_ERR)
            touched = applied_paths(main, index_before)
            if touched:  # the restored changes stay unstaged; staged work in main keeps its staged state
                git("reset", "-q", index_before, "--", *touched, cwd=main)
            steps.append(f"applied worktree changes back into {main} (patch kept at {patch_file})")
    steps += cleanup(repo, m, force_branch=True)
    emit({"ok": True, "steps": steps, "patch": str(patch_file) if patch_file else None})


def assess_worktree(repo: Repo, w: dict, live: dict, now: float, ttl: float, min_age: float) -> dict:
    """What `gc` needs to know about one linked worktree, and every reason it must not be removed."""
    path, branch = w["path"], w.get("branch")
    real = os.path.realpath(path)
    inside = real.startswith(os.path.realpath(repo.main_root / WT_DIR) + os.sep)
    managed = bool(branch and repo.cfg(f"branch.{branch}.agyWtBase"))
    info: dict = {"path": path, "branch": branch,
                  "origin": "agy-wt" if managed else "agents" if inside else "external"}
    why: list[str] = []
    if not inside:
        why.append(f"outside {WT_DIR}; not ours to remove")
    if not branch:
        why.append("detached HEAD")
    if real == os.path.realpath(repo.root):
        why.append("this is the current worktree")
    gitdir = None
    try:
        wrepo = Repo(path)
        gitdir, dirty = wrepo.gitdir, wrepo.status()
        info["dirty"] = len(dirty)
        if dirty:
            why.append(f"{len(dirty)} uncommitted file(s)")
        if wrepo.rebase_in_progress():
            why.append("rebase in progress")
    except WtError as e:
        info["error"] = str(e)
        why.append("cannot inspect the worktree")
    base = None
    if branch:
        try:
            if managed:
                base = repo.cfg(f"branch.{branch}.agyWtBase")
            else:
                base, info["base_note"], _ = infer_base(repo, branch)
        except WtError as e:
            info["base_note"] = str(e)
    info["base"] = base
    if branch and base and repo.ref_exists(f"refs/heads/{base}"):
        info["ahead"] = int(git("rev-list", "--count", f"{base}..{branch}", cwd=repo.root).strip())
        info["behind"] = int(git("rev-list", "--count", f"{branch}..{base}", cwd=repo.root).strip())
        # `git cherry` marks a commit `-` when the base has a patch-equivalent one (cherry-picked, rebased)
        unmerged = [ln for ln in git("cherry", base, branch, cwd=repo.root).splitlines() if ln.startswith("+")]
        info["merged"] = not unmerged
        if unmerged:
            why.append(f"{len(unmerged)} commit(s) not on {base}")
    elif branch:
        why.append("base unknown or ambiguous")
    sessions = live.get(real, [])
    info["live_sessions"] = [sid for sid, _ in sessions]
    if sessions:
        why.append(f"session {sessions[0][0][:8]} edited here within {ttl / 3600:g}h")
    stamps = [t for _, t in sessions]
    if branch:
        stamps.append(float(git("log", "-1", "--format=%ct", branch, cwd=repo.root).strip() or 0))
    if gitdir:  # not the index: even a read-only `git status` can rewrite it, which would look like activity
        for name in ("HEAD", "logs/HEAD"):
            try:
                stamps.append((gitdir / name).stat().st_mtime)
            except OSError:
                pass
    idle = max(0.0, now - max(stamps)) if stamps else 0.0
    info["idle_hours"] = round(idle / 3600, 1)
    if idle < min_age:
        why.append(f"active {idle / 3600:.1f}h ago (min age {min_age / 3600:g}h)")
    info["blockers"], info["gc_candidate"] = why, not why
    return info


def gc_min_age(repo: Repo, override: float | None) -> float:
    if override is not None:
        return override
    try:
        return float(repo.config().get("gcMinAgeHours", GC_MIN_AGE_HOURS))
    except (ValueError, TypeError):
        return float(GC_MIN_AGE_HOURS)


def assess_all(repo: Repo, min_age_hours: float) -> list[dict]:
    ttl, now = repo.session_ttl(), time.time()
    live = repo.live_sessions(ttl)
    return [assess_worktree(repo, w, live, now, ttl, min_age_hours * 3600) for w in repo.worktrees()[1:]]


def gc_remove(repo: Repo, info: dict, min_age_hours: float) -> dict:
    """Remove one candidate. Re-checks it first (the lock is held, but sessions are not), never forces."""
    w = next((x for x in repo.worktrees() if x["path"] == info["path"]), None)
    if not w:
        return {"path": info["path"], "skipped": ["worktree no longer exists"]}
    ttl = repo.session_ttl()
    fresh = assess_worktree(repo, w, repo.live_sessions(ttl), time.time(), ttl, min_age_hours * 3600)
    if not fresh["gc_candidate"]:
        return {"path": info["path"], "branch": info["branch"], "skipped": fresh["blockers"]}
    rc, _, err = git_rc("worktree", "remove", info["path"], cwd=repo.main_root)
    if rc:
        return {"path": info["path"], "branch": info["branch"], "skipped": [f"git refused to remove it: {err.strip()}"]}
    steps = [f"removed worktree {info['path']}"]
    git("worktree", "prune", cwd=repo.main_root)
    branch = info["branch"]
    if repo.ref_exists(f"refs/heads/{branch}"):
        git("branch", "-D", branch, cwd=repo.main_root)  # its commits are on the base: checked just above
        steps.append(f"deleted branch {branch}")
    git_rc("config", "--remove-section", f"branch.{branch}", cwd=repo.main_root)
    unbound = purge_bindings_for_worktree(repo, info["path"])
    if unbound:
        steps.append(f"removed active binding(s) of session(s) {', '.join(unbound)}")
    return {"path": info["path"], "branch": branch, "steps": steps}


def cmd_gc(args):
    """Dry run unless --apply. A candidate is under .agents/worktrees, clean, fully merged into its base
    (patch-equivalent counts), without a live session, and idle for at least the minimum age."""
    repo = Repo()
    hours = gc_min_age(repo, args.min_age_hours)
    items = assess_all(repo, hours)
    cands = [i for i in items if i["gc_candidate"]]
    removed = []
    if args.apply and cands:
        with landing_lock(repo, repo.lock_timeout()):
            removed = [gc_remove(repo, i, hours) for i in cands]
    keys = ("path", "branch", "base", "ahead", "behind", "idle_hours")
    emit({"ok": True, "dry_run": not args.apply, "min_age_hours": hours,
          "candidates": [{k: i.get(k) for k in keys} for i in cands], "removed": removed,
          "kept": [{"path": i["path"], "branch": i["branch"], "why": i["blockers"]}
                   for i in items if not i["gc_candidate"]]})


def cmd_list(args):
    repo = Repo()
    if args.all:
        hours = gc_min_age(repo, args.min_age_hours)
        emit({"ok": True, "worktrees": assess_all(repo, hours), "main": str(repo.main_root),
              "min_age_hours": hours})
    out = git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{BRANCH_PREFIX}*", cwd=repo.root)
    wts = {w.get("branch"): w["path"] for w in repo.worktrees()}
    items = []
    for br in out.splitlines():
        try:
            m = wt_meta(repo, br)
        except WtError:
            m = {"branch": br, "base": None}
        m["worktree"] = wts.get(br)
        if m.get("base") and repo.ref_exists(f"refs/heads/{m['base']}"):
            m["ahead"] = int(git("rev-list", "--count", f"{m['base']}..{br}", cwd=repo.root).strip())
            m["behind"] = int(git("rev-list", "--count", f"{br}..{m['base']}", cwd=repo.root).strip())
        items.append(m)
    emit({"ok": True, "worktrees": items, "main": str(repo.main_root)})


# --- AGY hooks -------------------------------------------------------------------
# Each reads one AGY hook payload on stdin, prints one AGY hook result on stdout and exits 0. Any error
# fails open: the hook prints its neutral result, so a broken hook never blocks the conversation.

def inject(text: str) -> dict:
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def hook_repo(data: dict) -> Repo | None:
    """The repository of the agent's cwd, or of the first workspace path when cwd is empty."""
    cwd = data.get("cwd")
    if not cwd:
        paths = data.get("workspacePaths")
        cwd = next((p for p in paths if isinstance(p, str) and p), None) if isinstance(paths, list) else None
    if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
        return None
    try:
        return Repo(cwd)
    except WtError:
        return None


def hook_path(data: dict) -> tuple[Path | None, str | None]:
    """(absolute target path, conversation id) of a write_file / edit_file call."""
    call = data.get("toolCall")
    cargs = call.get("args") if isinstance(call, dict) else None
    cargs = cargs if isinstance(cargs, dict) else {}
    path = cargs.get("Path") or cargs.get("path") or cargs.get("file_path")
    sid = data.get("conversationId")
    if not isinstance(path, str) or not path or not isinstance(sid, str) or not sid:
        return None, None
    p = Path(path).expanduser()
    if not p.is_absolute():
        cwd = data.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            return None, None
        p = Path(cwd) / p
    return p, sid


def hook_session_start(data: dict) -> dict:
    """Name the worktrees that still hold unlanded commits or uncommitted files; silent when none do."""
    repo = hook_repo(data)
    if repo is None:
        return {}
    here = os.path.realpath(repo.root)
    pending = [w for w in assess_all(repo, gc_min_age(repo, None))
               if os.path.realpath(w["path"]) != here and w.get("branch")
               and ((w.get("ahead", 0) > 0 and not w.get("merged")) or w.get("dirty", 0) > 0)]
    if not pending:
        return {}
    lines = ["agy-wt: worktrees with unlanded work in this repository:"]
    for w in pending[:SESSION_START_LIMIT]:
        rel = os.path.relpath(os.path.realpath(w["path"]), os.path.realpath(repo.main_root))
        work = []
        if w.get("ahead", 0) > 0 and not w.get("merged"):
            work.append(f"{w['ahead']} unlanded commit(s) on {w.get('base')}")
        if w.get("dirty", 0) > 0:
            work.append(f"{w['dirty']} uncommitted file(s)")
        lines.append(f"- {w['branch']} at {rel}: {', '.join(work)}, idle {w.get('idle_hours', 0):g}h")
    if len(pending) > SESSION_START_LIMIT:
        lines.append(f"- ... and {len(pending) - SESSION_START_LIMIT} more")
    lines.append("Land one with /agy-wt:land (inside its worktree, or `agy-wt land --name <name>`); "
                 "run /agy-wt:status for the full picture.")
    return inject("\n".join(lines))


def hook_post_edit(data: dict) -> dict:
    """Record a file this conversation edited, relative to the checkout it lives in."""
    if data.get("error"):
        return {}  # a failed edit changed nothing
    p, sid = hook_path(data)
    if p is None or sid is None:
        return {}
    start = p.parent if p.parent.is_dir() else Path(data.get("cwd") or os.getcwd())
    try:
        repo = Repo(str(start))
    except WtError:
        return {}
    rel = os.path.relpath(os.path.realpath(p), os.path.realpath(repo.root))
    if rel == ".." or rel.startswith(".." + os.sep) or rel == ".git" or rel.startswith(".git" + os.sep):
        return {}
    repo.record_session(sid, repo.root, [rel])
    return {}


def write_json_atomic(f: Path, data: dict):
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, f)


def hook_pre_invocation(data: dict) -> dict:
    """Tell the model once when this conversation gets bound to a worktree and once when the binding
    ends. PreInvocation runs before every model call, so an unchanged state stays silent."""
    repo, sid = hook_repo(data), data.get("conversationId")
    if repo is None or not isinstance(sid, str) or not sid:
        return {}
    f = repo.active_dir / f"{safe_sid(sid)}{ANNOUNCED_SUFFIX}"
    binding, _ = read_binding(repo, sid)
    if binding is None:
        if not f.exists():
            return {}
        f.unlink(missing_ok=True)
        return inject(f"agy-wt: worktree binding cleared; this conversation is back on the main checkout "
                      f"({repo.main_root}).")
    cur = {k: binding.get(k) for k in ("worktree", "branch", "base")}
    try:
        prev = json.loads(f.read_text()) if f.exists() else None
    except (OSError, json.JSONDecodeError):
        prev = None
    if isinstance(prev, dict) and prev.get("worktree") == cur["worktree"] and prev.get("branch") == cur["branch"]:
        return {}
    write_json_atomic(f, cur)
    wt = cur["worktree"]
    return inject(f"agy-wt: this conversation is bound to worktree {wt} (branch {cur['branch']}, base "
                  f"{cur['base']}). Perform edits, builds, tests, and commits inside {wt}. Reading reference "
                  f"files in the main checkout ({repo.main_root}) is fine. Run /agy-wt:land when ready to land.")


def inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root + os.sep)


def hook_pre_edit(data: dict) -> dict:
    """Ask before a bound conversation writes into the shared main checkout. Never rewrites the call."""
    allow = {"decision": "allow"}
    p, sid = hook_path(data)
    repo = hook_repo(data)
    if p is None or sid is None or repo is None:
        return allow
    binding, _ = read_binding(repo, sid)
    if binding is None:
        return allow
    target = os.path.realpath(p)
    main = os.path.realpath(repo.main_root)
    if (inside(target, os.path.realpath(binding["worktree"]))
            or inside(target, os.path.realpath(repo.main_root / WT_DIR))
            or inside(target, os.path.realpath(repo.common))
            or not inside(target, main)):
        return allow
    rel = os.path.relpath(target, main)
    return {"decision": "ask",
            "reason": f"agy-wt: this conversation is bound to worktree {binding['worktree']} (branch "
                      f"{binding.get('branch')}). Confirm if you intentionally want to modify {rel} in the "
                      f"shared main checkout ({repo.main_root}) instead of the worktree."}


HOOKS = {
    "session-start": (hook_session_start, {}),
    "post-edit": (hook_post_edit, {}),
    "pre-invocation": (hook_pre_invocation, {}),
    "pre-edit": (hook_pre_edit, {"decision": "allow"}),
}


def cmd_hook(args):
    handler, neutral = HOOKS[args.event]
    try:
        data = json.loads(sys.stdin.read() or "{}")
        out = handler(data if isinstance(data, dict) else {})
    except Exception:  # fail open: a hook must never block the conversation
        out = neutral
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(EXIT_OK)


# --- preview / pr -------------------------------------------------------------

def cmd_preview(args):
    """Predict whether landing would conflict, without touching the worktree, the index or any ref."""
    repo = Repo()
    wrepo, m = target_any(repo, args.name, args.session)
    where = wrepo or repo
    base, branch = m["base"], m["branch"]
    if not where.ref_exists(f"refs/heads/{base}"):
        raise WtError(f"base branch {base} no longer exists", base_exists=False)
    rc, out, err = git_rc("merge-tree", "--write-tree", "--name-only", "--no-messages", base, branch,
                          cwd=where.root)
    if rc not in (0, 1):
        raise WtError(f"git merge-tree failed (needs git >= 2.38): {err.strip()}")
    files = []
    for ln in out.splitlines()[1:]:
        if not ln:
            break
        files.append(ln)
    cfg = where.config()
    emit({"ok": True, "base": base, "branch": branch, "conflicts": rc == 1,
          "files": [{"path": f, "kind": kind_of(f, cfg)} for f in sorted(set(files))],
          "note": "a one-shot merge of both tips; the real rebase replays commit by commit and can differ"})


def cmd_pr(args):
    """Push the branch and open a pull request instead of landing locally. Never forces the push."""
    repo = Repo()
    wrepo, m = target_any(repo, args.name, args.session)
    where = wrepo or repo
    base, branch = m["base"], m["branch"]
    if wrepo:
        dirty = wrepo.status()
        if dirty:
            raise WtError("worktree has uncommitted changes; commit them first", dirty=[it["path"] for it in dirty])
    if not git("log", "--oneline", f"{base}..{branch}", cwd=where.root).strip():
        raise WtError(f"{branch} has no commits beyond {base}; nothing to open a PR for")
    remote = push_remote(where) or "origin"
    if git_rc("remote", "get-url", remote, cwd=where.root)[0]:
        raise WtError(f"no remote named {remote}")
    try:
        p = subprocess.run(["git", "push", "-u", remote, f"refs/heads/{branch}:refs/heads/{branch}"],
                           cwd=where.root, text=True, capture_output=True, timeout=PUSH_TIMEOUT, env=git_env())
    except subprocess.TimeoutExpired:
        raise WtError(f"git push did not finish within {PUSH_TIMEOUT}s")
    if p.returncode:
        raise WtError(f"push failed (nothing is forced): {(p.stderr or p.stdout).strip()[-1500:]}")
    out = {"ok": True, "pushed": branch, "remote": remote, "base": base,
           "worktree": str(wrepo.root) if wrepo else None}
    if not where.ref_exists(f"refs/remotes/{remote}/{base}"):
        out["warning"] = f"{remote}/{base} does not exist; the PR base must exist on the remote"
    if not shutil.which("gh"):
        out["pr"] = None
        out["note"] = "gh is not installed: open the PR from the pushed branch in your git host"
        emit(out)
    cmd = ["gh", "pr", "create", "--base", base, "--head", branch]
    cmd += ["--title", args.title, "--body", args.body or ""] if args.title else ["--fill"]
    if args.draft:
        cmd.append("--draft")
    out["pr"] = None
    try:
        g = subprocess.run(cmd, cwd=where.root, text=True, capture_output=True, timeout=PUSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        out["ok"], out["error"] = False, f"gh pr create did not finish within {PUSH_TIMEOUT}s"
        emit(out, EXIT_ERR)
    if g.returncode:
        out["ok"], out["error"] = False, "gh pr create failed: " + (g.stderr or g.stdout).strip()[-800:]
        emit(out, EXIT_ERR)
    lines = g.stdout.strip().splitlines()
    out["pr"] = lines[-1] if lines else None
    out["note"] = ("the worktree is kept so review feedback can be pushed; once the PR is merged, "
                   "`agy-wt gc --apply` removes it (a squash merge is not recognized: use `abandon --discard`)")
    emit(out)


# --- main ---------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="agy-wt", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-C", "--cwd", metavar="DIR", help="run as if started in DIR (a repository or worktree)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_: str, *, session=False, target=False):
        p = sub.add_parser(name, help=help_)
        if session or target:
            p.add_argument("--session", help=f"session id (default: ${SESSION_ENV})")
        if target:
            p.add_argument("--name", help="worktree or branch name (default: current worktree or active binding)")
        return p

    add("track", "record a file this session edited (stdin JSON, generic hook payload)")
    p = add("hook", "AGY hook entry points: read the hook payload on stdin, print the hook result")
    p.add_argument("event", choices=sorted(HOOKS))
    add("plan", "classify dirty files: ours / theirs / shared / unknown", session=True)
    p = add("start", "create an agy-wt-<name> worktree from the current branch, taking listed paths", session=True)
    p.add_argument("name")
    p.add_argument("--take", nargs="*", default=[])
    p.add_argument("--allow-nested", action="store_true")
    p.add_argument("--no-bind", action="store_true", help="do not bind this session to the new worktree")
    add("active", "show the worktree this session is bound to", session=True)
    add("unbind", "remove this session's active worktree binding", session=True)
    p = add("adopt", "record base and fork metadata for a worktree branch `start` did not create")
    p.add_argument("--base", help="branch it should land on (default: inferred; refuses when ambiguous)")
    p.add_argument("--name", help="branch name, to adopt from the main checkout")
    add("status", "base, drift and dirty files of a worktree", target=True)
    p = add("rebase", "rebase a worktree onto its base (exit 7 on conflict)", target=True)
    p.add_argument("--onto", help="switch to another base branch (e.g. when the original was deleted)")
    add("continue", "continue the rebase after resolving conflicts", target=True)
    add("verify", "run the configured check and test in a worktree", target=True)
    p = add("land", "rebase, verify, fast-forward the base under the landing lock, and clean up", target=True)
    p.add_argument("--onto", help="switch to another base branch (e.g. when the original was deleted)")
    p.add_argument("--squash", action="store_true")
    p.add_argument("--message", "-m")
    p.add_argument("--keep", action="store_true")
    p.add_argument("--no-push", action="store_true", help="skip the push configured in .agents/agy-wt.json")
    p.add_argument("--prepare-only", action="store_true", help="stop after rebase and verify (state ready)")
    p = add("finish", "from the main checkout: land a prepared worktree branch and clean up")
    p.add_argument("--name", required=True)
    p.add_argument("--squash", action="store_true")
    p.add_argument("--message", "-m")
    p.add_argument("--keep", action="store_true")
    p.add_argument("--no-push", action="store_true", help="skip the push configured in .agents/agy-wt.json")
    add("preview", "predict landing conflicts without touching anything (git >= 2.38)", target=True)
    p = add("pr", "push the branch and open a pull request instead of landing locally", target=True)
    p.add_argument("--title")
    p.add_argument("--body")
    p.add_argument("--draft", action="store_true")
    p = add("open", "create (or reopen) an agy-wt-<name> worktree and start agy inside it", session=True)
    p.add_argument("name")
    p.add_argument("--take", nargs="*", default=[], help="dirty paths to move into the new worktree")
    p.add_argument("--allow-nested", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="report what would happen; change nothing")
    p.add_argument("agy_args", nargs=argparse.REMAINDER, help="arguments for agy (after the name, or after --)")
    p = add("abandon", "from the main checkout: bring changes back (or discard them) and remove the worktree")
    p.add_argument("name")
    p.add_argument("--discard", action="store_true")
    p = add("list", "list agy-wt-* branches; --all: every linked worktree with its state and gc verdict")
    p.add_argument("--all", action="store_true")
    p.add_argument("--min-age-hours", type=float)
    p = add("gc", "remove idle, clean, merged worktrees under .agents/worktrees (dry run unless --apply)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--min-age-hours", type=float)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cwd:
            if not os.path.isdir(args.cwd):
                raise WtError(f"-C {args.cwd}: not a directory")
            os.chdir(args.cwd)
        globals()["cmd_" + args.cmd.replace("-", "_")](args)
    except WtError as e:
        emit({"ok": False, "error": str(e), **e.extra}, e.code)


if __name__ == "__main__":
    main()
