"""End-to-end tests for scripts/agy_wt.py, each in a throwaway git repository.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "agy_wt.py"
BIN = HERE.parent / "bin" / "agy-wt"
SESSION_ENV = "ANTIGRAVITY_CONVERSATION_ID"


def setUpModule():
    # isolate every git call (ours and the tool's) from the user's global and system git config
    os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    os.environ.pop(SESSION_ENV, None)


def load_module():
    spec = importlib.util.spec_from_file_location("agy_wt", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.T = Path(os.path.realpath(tmp.name))
        self.R = self.T / "repo"
        self.R.mkdir()
        self.git("init", "-q", "-b", "main", ".")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.write(self.R / "a.txt", "line1\nline2\nline3\n")
        self.write(self.R / "b.txt", "b\n")
        self.write(self.R / "r.txt", "rename me\n")
        self.write(self.R / "package-lock.json", '{"lock": 1}\n')
        self.write(self.R / ".gitignore", ".env\n")
        self.write(self.R / ".worktreeinclude", "# copied into new worktrees\n.env\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")

    # helpers -----------------------------------------------------------------
    @staticmethod
    def write(path: Path, text: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *args, cwd=None) -> str:
        p = subprocess.run(["git", *args], cwd=cwd or self.R, text=True, capture_output=True)
        if p.returncode:
            raise AssertionError(f"git {' '.join(args)} failed: {p.stderr}")
        return p.stdout

    def commit(self, cwd: Path, msg: str, **files):
        for name, text in files.items():
            self.write(cwd / name.replace("__", "/"), text)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-q", "-m", msg, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd).strip()

    def env(self, sid=None, extra=None) -> dict:
        e = dict(os.environ)
        e.pop(SESSION_ENV, None)
        if sid:
            e[SESSION_ENV] = sid
        if extra:
            e.update(extra)
        return e

    def run_agy(self, *args, cwd=None, sid=None, stdin=None, extra_env=None, use_bin=False):
        cmd = [str(BIN)] if use_bin else [sys.executable, str(SCRIPT)]
        return subprocess.run([*cmd, *args], cwd=cwd or self.R, text=True, capture_output=True,
                              input=stdin, env=self.env(sid, extra_env))

    def agy(self, *args, code=0, **kw) -> dict:
        p = self.run_agy(*args, **kw)
        self.assertEqual(p.returncode, code, f"agy-wt {' '.join(args)} -> {p.returncode}\n{p.stdout}\n{p.stderr}")
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            self.fail(f"stdout is not one JSON object: {p.stdout!r} {p.stderr!r}")

    def start(self, name, sid="sess-A", *extra) -> Path:
        out = self.agy("start", name, "--session", sid, *extra)
        return Path(out["worktree"])

    def track(self, sid, path, agy_format=True):
        if agy_format:
            data = {"conversationId": sid, "cwd": str(self.R), "toolCall": {"args": {"Path": str(path)}}}
        else:
            data = {"session_id": sid, "cwd": str(self.R), "tool_input": {"file_path": str(path)}}
        return self.agy("track", stdin=json.dumps(data))

    def head(self, cwd=None) -> str:
        return self.git("rev-parse", "HEAD", cwd=cwd).strip()

    def porcelain(self, cwd=None) -> str:
        return self.git("status", "--porcelain", "--untracked-files=all", cwd=cwd)

    def branch_exists(self, br) -> bool:
        return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{br}"], cwd=self.R,
                              capture_output=True).returncode == 0

    @property
    def state(self) -> Path:
        return self.R / ".git" / "agy-wt"

    def assert_cleaned(self, wt: Path, branch: str):
        self.assertFalse(wt.exists(), f"{wt} should be removed")
        self.assertFalse(self.branch_exists(branch), f"{branch} should be deleted")
        p =subprocess.run(["git", "config", "--get-regexp", f"^branch\\.{branch}\\."], cwd=self.R,
                           text=True, capture_output=True)
        self.assertEqual(p.stdout, "", "branch metadata should be removed")
        for f in (self.state / "active").glob("*.json"):
            self.assertNotEqual(os.path.realpath(json.loads(f.read_text())["worktree"]), os.path.realpath(wt))

    def config(self, cfg: dict, commit=False):
        self.write(self.R / ".agents" / "agy-wt.json", json.dumps(cfg))
        if commit:
            self.commit(self.R, "config")


# 1 -----------------------------------------------------------------------------
class TestPlanStartBinding(Base):
    def test_plan_classification_and_ttl(self):
        self.write(self.R / "a.txt", "line1\nline2 A\nline3\n")
        self.track("sess-A", self.R / "a.txt")
        self.write(self.R / "b.txt", "bb\n")
        self.track("sess-B", "b.txt", agy_format=False)
        self.write(self.R / "s.txt", "shared\n")
        self.track("sess-A", self.R / "s.txt")
        self.track("sess-B", self.R / "s.txt")
        self.write(self.R / "c.txt", "c\n")
        self.write(self.R / "d.txt", "d\n")
        self.track("sess-OLD", self.R / "d.txt")
        old = time.time() - 13 * 3600
        os.utime(self.state / "sessions" / "sess-OLD.txt", (old, old))

        plan = self.agy("plan", "--session", "sess-A")
        paths = {k: sorted(e["path"] for e in plan[k]) for k in ("ours", "theirs", "shared", "unknown")}
        self.assertEqual(paths, {"ours": ["a.txt"], "theirs": ["b.txt"], "shared": ["s.txt"],
                                 "unknown": ["c.txt", "d.txt"]})
        self.assertEqual(plan["suggested_take"], ["a.txt"])
        self.assertEqual(plan["branch"], "main")
        self.assertEqual(plan["warnings"], [])
        self.assertEqual(plan["shared"][0]["sessions"], ["sess-B"])

        # a longer sessionTtlHours turns the 13h-old session live again
        self.config({"sessionTtlHours": 24})
        plan = self.agy("plan", "--session", "sess-A")
        self.assertIn("d.txt", [e["path"] for e in plan["theirs"]])

        # the session id comes from the environment, and is required
        self.assertEqual(self.agy("plan", sid="sess-A")["session"], "sess-A")
        err = self.agy("plan", code=1)
        self.assertIn("no session id", err["error"])

        # -C targets a repository without cd
        self.assertEqual(self.agy("-C", str(self.R), "plan", "--session", "x", cwd=self.T)["root"], str(self.R))

    def test_record_session_direct_and_sanitized(self):
        mod = load_module()
        repo = mod.Repo(str(self.R))
        repo.record_session("../../evil/sid", repo.root, ["x.txt"])
        files = [p.name for p in (self.state / "sessions").iterdir()]
        self.assertEqual(len(files), 1)
        self.assertNotIn("/", files[0])
        self.assertFalse((self.T / "evil").exists())
        self.assertEqual(repo.session_files("../../evil/sid"), {"x.txt"})
        out = self.track("../x", self.R / "a.txt")
        self.assertTrue(out["recorded"])
        self.assertTrue(all(p.parent == self.state / "sessions" for p in (self.state / "sessions").iterdir()))
        # outside the repository: recorded false, still exit 0
        self.assertFalse(self.track("s", self.T / "elsewhere.txt")["recorded"])
        self.assertFalse(self.agy("track", stdin="not json")["recorded"])

    def test_start_take_include_exclude_and_binding(self):
        self.write(self.R / ".env", "SECRET=1\n")
        self.write(self.R / "a.txt", "line1\nline2 A\nline3\n")
        self.write(self.R / "b.txt", "bb\n")
        self.write(self.R / "c.txt", "c\n")
        self.git("mv", "r.txt", "r2.txt")
        out = self.agy("start", "feat", "--take", "a.txt", "c.txt", "r2.txt", "--session", "sess-A")
        wt = Path(out["worktree"])
        self.assertEqual(wt, self.R / ".agents" / "worktrees" / "feat")
        self.assertEqual(out["branch"], "agy-wt-feat")
        self.assertEqual(out["base"], "main")
        self.assertTrue(out["bound"])
        self.assertEqual(out["copied"], [".env"])
        self.assertEqual((wt / ".env").read_text(), "SECRET=1\n")
        self.assertIn("line2 A", (wt / "a.txt").read_text())
        self.assertTrue((wt / "c.txt").exists())
        self.assertTrue((wt / "r2.txt").exists())
        self.assertFalse((wt / "r.txt").exists())
        # only b.txt stays dirty in the main checkout; the rename moved as a whole
        self.assertEqual(self.porcelain(), " M b.txt\n")
        self.assertTrue((self.R / "r.txt").exists())
        exclude = (self.R / ".git" / "info" / "exclude").read_text()
        self.assertIn("# added by agy-worktree", exclude)
        self.assertIn("/.agents/worktrees/", exclude)
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtBase").strip(), "main")
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtSession").strip(), "sess-A")
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtBaseSha").strip(), self.head())
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtPath").strip(), str(wt))
        # taken paths stay ours inside the worktree
        inside = self.agy("plan", "--session", "sess-A", cwd=wt)
        self.assertIn("a.txt", inside["suggested_take"])
        self.assertTrue(any("already on agy-wt-feat" in w for w in inside["warnings"]))
        self.assertEqual(self.agy("start", "nested", "--session", "sess-A", cwd=wt, code=1)["ok"], False)

        act = self.agy("active", "--session", "sess-A")
        self.assertTrue(act["active"])
        self.assertEqual(act["worktree"], os.path.realpath(wt))
        self.assertEqual(act["branch"], "agy-wt-feat")
        self.assertEqual(self.agy("active", sid="sess-A")["worktree"], os.path.realpath(wt))
        self.assertEqual(self.agy("unbind", "--session", "sess-A"), {"ok": True, "unbound": True, "session": "sess-A"})
        self.assertFalse(self.agy("unbind", "--session", "sess-A")["unbound"])
        self.assertFalse(self.agy("active", "--session", "sess-A")["active"])
        self.assertIn("no session id", self.agy("active", code=1)["error"])

        # a binding to a vanished worktree is cleaned on read
        stale = self.state / "active" / "sess-Z.json"
        stale.write_text(json.dumps({"worktree": str(self.T / "gone"), "branch": "x", "base": "main",
                                     "bound_at": 0}))
        self.assertEqual(self.agy("active", "--session", "sess-Z"),
                         {"ok": True, "active": False, "session": "sess-Z", "stale_cleaned": True})
        self.assertFalse(stale.exists())

        # --no-bind leaves no binding; a second start of the same name is refused
        self.start("other", "sess-N", "--no-bind")
        self.assertFalse((self.state / "active" / "sess-N.json").exists())
        self.assertIn("already exists", self.agy("start", "other", "--session", "sess-N", code=1)["error"])

    def test_start_refuses_bad_take_and_detached(self):
        self.assertIn("not a modified", self.agy("start", "x", "--take", "b.txt", "--session", "s", code=1)["error"])
        self.git("checkout", "-q", "--detach")
        self.assertIn("detached", self.agy("start", "x", "--session", "s", code=1)["error"])


# 2 -----------------------------------------------------------------------------
class TestSingleStepLand(Base):
    def test_land_via_active_binding_from_main(self):
        wt = self.start("feat", "sess-A")
        sha = self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("land", sid="sess-A")
        self.assertEqual(out["state"], "landed")
        self.assertEqual(out["landed"], 1)
        self.assertEqual(self.head(), sha)
        self.assertFalse(out["rebased"])
        self.assert_cleaned(wt, "agy-wt-feat")
        self.assertFalse((self.state / "active" / "sess-A.json").exists())
        # without a binding, main checkout has nothing to land
        self.assertIn("no active worktree binding", self.agy("land", sid="sess-A", code=1)["error"])

    def test_land_from_inside_worktree_via_bin(self):
        wt = self.start("feat", "sess-B")
        sha = self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("land", cwd=wt, use_bin=True)
        self.assertEqual(out["state"], "landed")
        self.assertEqual(self.head(), sha)
        self.assertEqual(self.porcelain(), "")
        self.assert_cleaned(wt, "agy-wt-feat")
        self.assertFalse((self.state / "active" / "sess-B.json").exists())

    def test_land_by_name_with_C(self):
        wt = self.start("feat", "sess-A", "--no-bind")
        sha = self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("-C", str(self.R), "land", "--name", "feat", cwd=self.T)
        self.assertEqual(out["landed"], 1)
        self.assertEqual(self.head(), sha)
        self.assert_cleaned(wt, "agy-wt-feat")


# 3 -----------------------------------------------------------------------------
class TestAdoption(Base):
    def test_external_worktree_adopted_and_landed(self):
        ext = self.T / "ext"
        self.git("worktree", "add", "-q", "-b", "ext", str(ext))
        sha = self.commit(ext, "ext work", **{"e.txt": "e\n"})
        st = self.agy("status", cwd=ext)
        self.assertEqual(st["adopted"]["base"], "main")
        self.assertEqual(st["adopted"]["how"], "the branch checked out in the main checkout")
        self.assertEqual(st["ahead"], 1)
        self.assertEqual(self.git("config", "branch.ext.agyWtBase").strip(), "main")
        self.assertEqual(self.agy("land", cwd=ext)["state"], "landed")
        self.assertEqual(self.head(), sha)
        self.assert_cleaned(ext, "ext")

    def test_agents_dir_worktree_adopted(self):
        wt = self.R / ".agents" / "worktrees" / "native"
        self.git("worktree", "add", "-q", "-b", "native", str(wt))
        sha = self.commit(wt, "native work", **{"n.txt": "n\n"})
        out = self.agy("-C", str(wt), "land")
        self.assertEqual(out["adopted"]["base"], "main")
        self.assertEqual(self.head(), sha)
        self.assert_cleaned(wt, "native")

    def test_stacked_branch_needs_explicit_base(self):
        self.git("branch", "s1")
        s1 = self.T / "s1"
        self.git("worktree", "add", "-q", str(s1), "s1")
        self.commit(s1, "s1 work", **{"s1.txt": "1\n"})
        s2 = self.T / "s2"
        self.git("worktree", "add", "-q", "-b", "s2", str(s2), "s1")
        self.commit(s2, "s2 work", **{"s2.txt": "2\n"})
        err = self.agy("status", cwd=s2, code=1)
        self.assertEqual(err["candidates"], ["main", "s1"])
        self.assertIsNone(subprocess.run(["git", "config", "branch.s2.agyWtBase"], cwd=self.R,
                                         capture_output=True, text=True).stdout.strip() or None)
        out = self.agy("adopt", "--base", "s1", cwd=s2)
        self.assertEqual(out["base"], "s1")
        self.assertEqual(out["adopted"]["how"], "given with --base")
        st = self.agy("status", cwd=s2)
        self.assertEqual((st["base"], st["ahead"]), ("s1", 1))
        # adopt by --name from the main checkout
        out = self.agy("adopt", "--name", "s2", "--base", "main")
        self.assertEqual((out["base"], out["adopted"]["ahead"]), ("main", 2))
        self.assertIn("linked worktree", self.agy("adopt", code=1)["error"])


# 4 -----------------------------------------------------------------------------
class TestConflicts(Base):
    def test_conflict_report_continue_and_land(self):
        self.config({"migrations": ["migrations/*.sql"]}, commit=True)
        wt = self.start("feat", "sess-A")
        self.commit(wt, "wt side", **{"a.txt": "line1\nline2 A\nline3\n", "package-lock.json": '{"lock": "wt"}\n',
                                      "migrations__001.sql": "-- wt\n"})
        self.commit(self.R, "main side", **{"a.txt": "line1\nline2 MAIN\nline3\n",
                                            "package-lock.json": '{"lock": "main"}\n',
                                            "migrations__001.sql": "-- main\n"})
        st = self.agy("status", cwd=wt)
        self.assertTrue(st["base_moved"])
        self.assertEqual((st["ahead"], st["behind"]), (1, 1))

        rep = self.agy("rebase", cwd=wt, code=7)
        self.assertEqual(rep["state"], "conflict")
        files = {f["path"]: f for f in rep["files"]}
        self.assertEqual({p: f["kind"] for p, f in files.items()},
                         {"a.txt": "content", "package-lock.json": "lockfile", "migrations/001.sql": "migration"})
        self.assertIn("line2 MAIN", files["a.txt"]["base_diff"])
        self.assertIn("line2 A", files["a.txt"]["worktree_diff"])
        self.assertEqual(len(files["a.txt"]["base_commits"]), 1)
        self.assertEqual(len(files["a.txt"]["worktree_commits"]), 1)
        self.assertIn("swapped", rep["note"])
        self.assertIn("progress", rep)
        self.assertIn("never", rep["next"])
        self.assertTrue(self.agy("status", cwd=wt)["rebase_in_progress"])
        # rebase and land while mid-rebase only report the conflict again
        self.agy("rebase", cwd=wt, code=7)
        self.agy("land", cwd=wt, code=7)

        rep = self.agy("continue", cwd=wt, code=7)
        self.assertEqual(sorted(rep["unresolved_markers"]), ["a.txt", "migrations/001.sql", "package-lock.json"])

        self.write(wt / "a.txt", "line1\nline2 merged A+MAIN\nline3\n")
        self.write(wt / "package-lock.json", '{"lock": "regenerated"}\n')
        self.write(wt / "migrations" / "001.sql", "-- main\n-- wt\n")
        out = self.agy("continue", cwd=wt)
        self.assertEqual(out["state"], "rebased")
        self.assertEqual(out["base_sha"], self.head())
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtBaseSha").strip(), self.head())
        out = self.agy("land", cwd=wt)
        self.assertEqual(out["state"], "landed")
        self.assertIn("merged A+MAIN", (self.R / "a.txt").read_text())
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_continue_by_name_from_main(self):
        wt = self.start("feat", "sess-A", "--no-bind")
        self.commit(wt, "wt", **{"a.txt": "x\n"})
        self.commit(self.R, "main", **{"a.txt": "y\n"})
        self.agy("rebase", "--name", "feat", code=7)
        self.write(wt / "a.txt", "xy\n")
        self.assertEqual(self.agy("continue", "--name", "feat")["state"], "rebased")
        self.assertIn("no rebase in progress", self.agy("continue", "--name", "feat", code=1)["error"])


# 5 -----------------------------------------------------------------------------
class TestOnto(Base):
    def test_land_onto_new_base_after_base_deleted(self):
        self.git("checkout", "-q", "-b", "dev")
        self.commit(self.R, "dev only", **{"dev.txt": "dev\n"})
        wt = self.start("feat", "sess-A")
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtBase").strip(), "dev")
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "dev")

        st = self.agy("status", cwd=wt, code=1)
        self.assertFalse(st["base_exists"])
        err = self.agy("land", cwd=wt, code=1)
        self.assertIn("--onto", err["error"])
        self.assertIn("worktree branch itself", self.agy("land", "--onto", "agy-wt-feat", cwd=wt, code=1)["error"])
        self.assertIn("no such local branch", self.agy("land", "--onto", "nope", cwd=wt, code=1)["error"])

        out = self.agy("land", "--onto", "main", cwd=wt)
        self.assertEqual(out["state"], "landed")
        self.assertEqual(out["base"], "main")
        self.assertTrue((self.R / "f.txt").exists())
        self.assertTrue((self.R / "dev.txt").exists())  # the deleted base's commit is carried, not lost
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_rebase_onto_keeps_fork_when_valid(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        self.git("branch", "release")
        self.commit(self.R, "main moves", **{"m.txt": "m\n"})
        out = self.agy("rebase", "--onto", "release", cwd=wt)
        self.assertEqual(out["base"], "release")
        self.assertEqual(self.git("config", "branch.agy-wt-feat.agyWtBase").strip(), "release")
        self.assertFalse((wt / "m.txt").exists())


# 6 -----------------------------------------------------------------------------
class TestVerify(Base):
    def test_check_and_test_gate(self):
        self.config({"check": "test -f a.txt", "test": "grep -q ok result.txt"}, commit=True)
        wt = self.start("feat", "sess-A")
        self.commit(wt, "not yet", **{"result.txt": "nope\n"})
        out = self.agy("land", cwd=wt, code=8)
        self.assertEqual(out["state"], "verify-failed")
        self.assertEqual([r["step"] for r in out["results"]], ["check", "test"])
        self.assertEqual(out["results"][0]["rc"], 0)
        self.assertNotEqual(out["results"][1]["rc"], 0)
        self.assertEqual(out["results"][1]["cmd"], "grep -q ok result.txt")
        self.assertIn("output_tail", out["results"][1])
        self.assertTrue(wt.exists())
        self.assertEqual(self.agy("verify", cwd=wt, code=8)["state"], "verify-failed")

        self.config({"check": "false", "test": "true"})
        out = self.agy("verify", cwd=wt, code=8)
        self.assertEqual([r["step"] for r in out["results"]], ["check"])  # stops at the first failure
        self.git("checkout", "--", ".agents/agy-wt.json")

        self.commit(wt, "fix", **{"result.txt": "ok\n"})
        self.assertEqual(self.agy("verify", cwd=wt)["state"], "verified")
        out = self.agy("land", cwd=wt)
        self.assertEqual((out["state"], out["landed"]), ("landed", 2))
        self.assert_cleaned(wt, "agy-wt-feat")


# 7 -----------------------------------------------------------------------------
class TestLandingLock(Base):
    def prepared(self, name):
        wt = self.start(name, f"sess-{name}", "--no-bind")
        self.commit(wt, name, **{f"{name}.txt": f"{name}\n"})
        out = self.agy("land", "--prepare-only", cwd=wt)
        self.assertEqual((out["state"], out["finish"]), ("ready", name))
        self.assertTrue(wt.exists())
        return wt

    def test_lock_serializes_landings(self):
        wa, wb, wc = (self.prepared(n) for n in ("la", "lb", "lc"))
        self.config({"lockTimeoutSec": 1})
        lock = self.state / "land.lock"
        fh = lock.open("a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            err = self.agy("finish", "--name", "la", code=1)
            self.assertIn("another landing", err["error"])
            self.assertTrue(wa.exists())
            self.config({"lockTimeoutSec": 60})
            p = subprocess.Popen([sys.executable, str(SCRIPT), "finish", "--name", "la"], cwd=self.R,
                                 text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env())
            time.sleep(1.0)
            self.assertIsNone(p.poll(), "finish must wait while another process holds the lock")
        finally:
            fh.close()
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertEqual(json.loads(out)["state"], "landed")

        # two landings at once: both succeed, the base moved for each, so each re-rebases in place
        procs = [subprocess.Popen([sys.executable, str(SCRIPT), "finish", "--name", n], cwd=self.R, text=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env())
                 for n in ("lb", "lc")]
        results = []
        for q in procs:
            out, err = q.communicate(timeout=60)
            self.assertEqual(q.returncode, 0, out + err)
            results.append(json.loads(out))
        self.assertTrue(all(r.get("rebased_during_finish") for r in results))
        log = self.git("log", "--format=%s", "main")
        for n in ("la", "lb", "lc"):
            self.assertIn(n, log.split())
        for wt, n in ((wa, "la"), (wb, "lb"), (wc, "lc")):
            self.assert_cleaned(wt, f"agy-wt-{n}")

    def test_rebase_and_reverify_in_place_when_base_moves(self):
        self.config({"test": "test ! -f broken.txt"}, commit=True)
        wt = self.prepared("feat")
        self.commit(self.R, "main moves", **{"m.txt": "m\n"})
        out = self.agy("finish", "--name", "feat")
        self.assertTrue(out["rebased_during_finish"])
        self.assertEqual(out["base_moved_by"], 1)
        self.assertTrue(out["verified"])
        self.assertTrue((self.R / "feat.txt").exists())
        self.assert_cleaned(wt, "agy-wt-feat")

        wt = self.prepared("two")
        before = self.head()
        self.commit(self.R, "main breaks", **{"broken.txt": "x\n"})
        moved = self.head()
        out = self.agy("finish", "--name", "two", code=8)
        self.assertEqual((out["state"], out["landed"]), ("verify-failed", False))
        self.assertEqual(self.head(), moved)
        self.assertNotEqual(before, moved)
        self.assertTrue(wt.exists())
        self.assertTrue(self.branch_exists("agy-wt-two"))

    def test_finish_refuses_inside_its_worktree(self):
        wt = self.prepared("feat")
        self.assertIn("main checkout", self.agy("finish", "--name", "feat", cwd=wt, code=1)["error"])
        self.assertTrue(wt.exists())


# 8 -----------------------------------------------------------------------------
class TestDirtyBase(Base):
    def test_overlapping_dirty_base_refuses_ff(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat a", **{"a.txt": "feature\n"})
        self.write(self.R / "a.txt", "uncommitted main edit\n")
        before = self.head()
        err = self.agy("land", cwd=wt, code=1)
        self.assertIn("fast-forward", err["error"])
        self.assertEqual(err["checkout"], str(self.R))
        self.assertEqual(self.head(), before)
        self.assertEqual((self.R / "a.txt").read_text(), "uncommitted main edit\n")
        self.assertTrue(wt.exists())
        self.assertTrue(self.branch_exists("agy-wt-feat"))
        self.assertTrue(self.agy("active", "--session", "sess-A")["active"])


# 9 -----------------------------------------------------------------------------
class TestSquashAndEmpty(Base):
    def test_squash_cleanup(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "one", **{"x.txt": "1\n"})
        self.commit(wt, "two", **{"y.txt": "2\n"})
        before = self.head()
        out = self.agy("land", "--squash", "-m", "squashed feat", cwd=wt)
        self.assertEqual(out["landed"], 2)
        self.assertEqual(self.git("rev-list", "--count", f"{before}..main").strip(), "1")
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "squashed feat")
        self.assertTrue((self.R / "x.txt").exists() and (self.R / "y.txt").exists())
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_squash_keep(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "one", **{"x.txt": "1\n"})
        self.commit(wt, "two", **{"y.txt": "2\n"})
        before = self.head()
        out = self.agy("land", "--squash", "--keep", cwd=wt)
        self.assertTrue(out["kept"])
        self.assertEqual(self.git("rev-list", "--count", f"{before}..main").strip(), "1")
        self.assertIn("Land agy-wt-feat", self.git("log", "-1", "--format=%B"))
        self.assertTrue(wt.exists())
        self.assertTrue(self.branch_exists("agy-wt-feat"))

    def test_empty_worktree(self):
        wt = self.start("empty", "sess-A")
        before = self.head()
        out = self.agy("land", cwd=wt)
        self.assertEqual((out["state"], out["landed"]), ("landed", 0))
        self.assertEqual(self.head(), before)
        self.assert_cleaned(wt, "agy-wt-empty")

    def test_dirty_worktree_refuses(self):
        wt = self.start("feat", "sess-A")
        self.write(wt / "z.txt", "z\n")
        err = self.agy("land", cwd=wt, code=1)
        self.assertEqual(err["dirty"], ["z.txt"])


# 10 ----------------------------------------------------------------------------
class TestPreview(Base):
    def snapshot(self, wt):
        return (self.head(), self.head(wt), self.porcelain(), self.porcelain(wt),
                self.git("for-each-ref"), self.git("stash", "list"))

    def test_preview_clean_and_conflicting(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat", **{"a.txt": "feature\n", "package-lock.json": '{"lock": "wt"}\n'})
        self.commit(self.R, "main other", **{"m.txt": "m\n"})
        snap = self.snapshot(wt)
        out = self.agy("preview", cwd=wt)
        self.assertEqual((out["conflicts"], out["files"]), (False, []))
        self.assertEqual(self.snapshot(wt), snap)

        self.commit(self.R, "main conflict", **{"a.txt": "main\n", "package-lock.json": '{"lock": "main"}\n'})
        snap = self.snapshot(wt)
        out = self.agy("preview", "--name", "feat")
        self.assertTrue(out["conflicts"])
        self.assertEqual(out["files"], [{"path": "a.txt", "kind": None},
                                        {"path": "package-lock.json", "kind": "lockfile"}])
        self.assertEqual(self.snapshot(wt), snap)


# 11 ----------------------------------------------------------------------------
class TestPullRequest(Base):
    def test_pr_push_without_gh_and_no_force(self):
        remote = self.T / "remote.git"
        self.git("init", "-q", "--bare", str(remote), cwd=self.T)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")
        # a PATH holding only git and python, so `gh` is not found
        bindir = self.T / "bin"
        bindir.mkdir()
        git_bin = shutil.which("git")
        assert git_bin is not None
        os.symlink(git_bin, bindir / "git")
        os.symlink(sys.executable, bindir / "python3")
        path = f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin"
        if shutil.which("gh", path=path):
            self.skipTest("gh is installed in a system directory")
        env = {"PATH": path}

        wt = self.start("feat", "sess-A")
        self.assertIn("no commits", self.agy("pr", cwd=wt, code=1, extra_env=env)["error"])
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        self.write(wt / "dirty.txt", "d\n")
        self.assertEqual(self.agy("pr", cwd=wt, code=1, extra_env=env)["dirty"], ["dirty.txt"])
        (wt / "dirty.txt").unlink()

        out = self.agy("pr", cwd=wt, extra_env=env)
        self.assertEqual((out["pushed"], out["remote"], out["pr"]), ("agy-wt-feat", "origin", None))
        self.assertIn("gh is not installed", out["note"])
        self.assertTrue(wt.exists())
        self.assertEqual(self.git("rev-parse", "refs/heads/agy-wt-feat", cwd=remote).strip(), self.head(wt))

        # someone else pushes to the same branch; our amended branch must not overwrite it
        other = self.T / "other"
        self.git("clone", "-q", "-b", "agy-wt-feat", str(remote), str(other), cwd=self.T)
        self.git("config", "user.name", "Other", cwd=other)
        self.git("config", "user.email", "other@example.com", cwd=other)
        theirs = self.commit(other, "other", **{"o.txt": "o\n"})
        self.git("push", "-q", "origin", "agy-wt-feat", cwd=other)
        self.git("commit", "-q", "--amend", "-m", "feat amended", cwd=wt)
        err = self.agy("pr", cwd=wt, code=1, extra_env=env)
        self.assertIn("push failed", err["error"])
        self.assertEqual(self.git("rev-parse", "refs/heads/agy-wt-feat", cwd=remote).strip(), theirs)
        self.assertTrue(wt.exists())


    def test_pr_with_gh_returns_url_and_keeps_worktree(self):
        remote = self.T / "remote.git"
        self.git("init", "-q", "--bare", str(remote), cwd=self.T)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "main")
        self.git("fetch", "-q", "origin")
        bindir = self.T / "bin"
        bindir.mkdir()
        calls = self.T / "gh-calls.txt"
        gh = bindir / "gh"
        gh.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{calls}"\n'
                      'echo "Creating pull request..."\necho "https://github.com/example/repo/pull/7"\n')
        gh.chmod(0o755)
        env = {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}

        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("pr", "--title", "Add f", "--body", "Adds f.", "--draft", cwd=wt, extra_env=env)
        self.assertEqual(out["pr"], "https://github.com/example/repo/pull/7")
        self.assertEqual((out["pushed"], out["remote"], out["base"]), ("agy-wt-feat", "origin", "main"))
        self.assertEqual(calls.read_text().splitlines(),
                         ["pr", "create", "--base", "main", "--head", "agy-wt-feat", "--title", "Add f",
                          "--body", "Adds f.", "--draft"])
        self.assertTrue(wt.exists())
        self.assertTrue(self.branch_exists("agy-wt-feat"))
        self.assertEqual(self.git("rev-parse", "refs/heads/agy-wt-feat", cwd=remote).strip(), self.head(wt))


class TestPushOnLand(Base):
    def setUp(self):
        super().setUp()
        self.remote = self.T / "remote.git"
        self.git("init", "-q", "--bare", str(self.remote), cwd=self.T)
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")
        self.config({"push": True})

    def remote_main(self) -> str:
        return self.git("rev-parse", "refs/heads/main", cwd=self.remote).strip()

    def test_clean_push_updates_remote(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("land", cwd=wt)
        self.assertTrue(out["push"]["ok"])
        self.assertEqual((out["push"]["remote"], out["push"]["ref"]), ("origin", "main"))
        self.assertEqual(self.remote_main(), self.head())
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_rejected_push_exits_9_after_landing_and_never_forces(self):
        other = self.T / "other"
        self.git("clone", "-q", "-b", "main", str(self.remote), str(other), cwd=self.T)
        self.git("config", "user.name", "Other", cwd=other)
        self.git("config", "user.email", "other@example.com", cwd=other)
        theirs = self.commit(other, "other", **{"o.txt": "o\n"})
        self.git("push", "-q", "origin", "main", cwd=other)

        wt = self.start("feat", "sess-A")
        self.commit(wt, "feat", **{"f.txt": "f\n"})
        out = self.agy("land", cwd=wt, code=9)
        self.assertEqual(out["state"], "landed")
        self.assertFalse(out["push"]["ok"])
        self.assertIn("rejected", out["push"]["error"])
        self.assertEqual(self.remote_main(), theirs)
        self.assertEqual((self.R / "f.txt").read_text(), "f\n")
        self.assert_cleaned(wt, "agy-wt-feat")


# 12 ----------------------------------------------------------------------------
class TestAbandon(Base):
    def test_abandon_restores_changes_unstaged(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "wt work", **{"n.txt": "new\n", "a.txt": "changed in wt\n"})
        self.write(wt / "b.txt", "uncommitted b\n")
        self.write(wt / "u.txt", "untracked\n")
        self.assertIn("main checkout", self.agy("abandon", "feat", cwd=wt, code=1)["error"])
        out = self.agy("abandon", "feat")
        patch = Path(out["patch"])
        self.assertEqual(patch, self.state / "abandon-feat.patch")
        self.assertTrue(patch.exists())
        self.assertEqual(sorted(self.porcelain().splitlines()), [" M a.txt", " M b.txt", "?? n.txt", "?? u.txt"])
        self.assertEqual((self.R / "a.txt").read_text(), "changed in wt\n")
        self.assertEqual((self.R / "b.txt").read_text(), "uncommitted b\n")
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_abandon_keeps_unrelated_staged_files_staged(self):
        wt = self.start("feat", "sess-A")
        self.git("mv", "r.txt", "renamed.txt", cwd=wt)
        self.commit(wt, "wt work", **{"n.txt": "new\n", "a.txt": "changed in wt\n"})
        self.write(self.R / "other.txt", "staged in main\n")
        self.write(self.R / "b.txt", "b staged in main\n")
        self.git("add", "other.txt", "b.txt")
        self.agy("abandon", "feat")
        self.assertEqual(sorted(self.porcelain().splitlines()),
                         [" D r.txt", " M a.txt", "?? n.txt", "?? renamed.txt", "A  other.txt", "M  b.txt"])
        self.assertEqual(self.git("diff", "--cached", "--name-only").split(), ["b.txt", "other.txt"])
        self.assert_cleaned(wt, "agy-wt-feat")

    def test_abandon_discard(self):
        wt = self.start("feat", "sess-A")
        self.commit(wt, "wt work", **{"n.txt": "new\n"})
        self.write(wt / "b.txt", "uncommitted b\n")
        out = self.agy("abandon", "feat", "--discard")
        self.assertIsNone(out["patch"])
        self.assertEqual(self.porcelain(), "")
        self.assert_cleaned(wt, "agy-wt-feat")


# 13 ----------------------------------------------------------------------------
class TestListAndGc(Base):
    def test_list_all_and_gc(self):
        ext = self.T / "extg"
        self.git("worktree", "add", "-q", "-b", "extg", str(ext))
        dirty = self.start("dirty", "sess-D", "--no-bind")
        self.write(dirty / "wip.txt", "wip\n")
        unm = self.start("unm", "sess-U", "--no-bind")
        self.commit(unm, "unmerged", **{"u.txt": "u\n"})
        live = self.start("live", "sess-L", "--no-bind")
        self.track("sess-L", live / "z.txt")
        idle = self.start("idle", "sess-I")
        foreign = self.R / ".agents" / "worktrees" / "foreign"
        self.git("worktree", "add", "-q", "-b", "foreign", str(foreign))

        lst = self.agy("list")
        self.assertEqual(sorted(w["branch"] for w in lst["worktrees"]),
                         ["agy-wt-dirty", "agy-wt-idle", "agy-wt-live", "agy-wt-unm"])
        self.assertEqual(next(w for w in lst["worktrees"] if w["branch"] == "agy-wt-unm")["ahead"], 1)

        full = {w["branch"]: w for w in self.agy("list", "--all", "--min-age-hours", "0")["worktrees"]}
        self.assertEqual({b: w["origin"] for b, w in full.items()},
                         {"extg": "external", "agy-wt-dirty": "agy-wt", "agy-wt-unm": "agy-wt",
                          "agy-wt-live": "agy-wt", "agy-wt-idle": "agy-wt", "foreign": "agents"})
        self.assertEqual(full["agy-wt-dirty"]["dirty"], 1)
        self.assertFalse(full["agy-wt-unm"]["merged"])
        self.assertEqual(full["agy-wt-live"]["live_sessions"], ["sess-L"])
        self.assertTrue(full["agy-wt-idle"]["gc_candidate"])
        self.assertIn("idle_hours", full["agy-wt-idle"])
        self.assertTrue(full["foreign"]["gc_candidate"])

        # default minimum age: everything was active just now
        out = self.agy("gc")
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["candidates"], [])
        kept = {k["branch"]: k["why"] for k in out["kept"]}
        self.assertTrue(any("active" in w for w in kept["agy-wt-idle"]))

        out = self.agy("gc", "--min-age-hours", "0")
        self.assertEqual(sorted(c["branch"] for c in out["candidates"]), ["agy-wt-idle", "foreign"])
        self.assertEqual(out["removed"], [])
        self.assertTrue(idle.exists() and foreign.exists())

        out = self.agy("gc", "--apply", "--min-age-hours", "0")
        self.assertFalse(out["dry_run"])
        self.assertEqual(sorted(r["branch"] for r in out["removed"] if "steps" in r), ["agy-wt-idle", "foreign"])
        self.assert_cleaned(idle, "agy-wt-idle")
        self.assert_cleaned(foreign, "foreign")
        self.assertFalse((self.state / "active" / "sess-I.json").exists())
        kept = {k["branch"]: " | ".join(k["why"]) for k in out["kept"]}
        self.assertIn("outside", kept["extg"])
        self.assertIn("uncommitted", kept["agy-wt-dirty"])
        self.assertIn("not on main", kept["agy-wt-unm"])
        self.assertIn("session sess-L", kept["agy-wt-live"])
        for p in (ext, dirty, unm, live):
            self.assertTrue(p.exists(), p)


if __name__ == "__main__":
    unittest.main()
