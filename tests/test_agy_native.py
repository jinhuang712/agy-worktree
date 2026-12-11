"""AGY-native contracts: the hook wrappers fed with AGY hook payloads, `agy-wt open`, and the plugin layout.

Each test runs in a throwaway git repository. Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from test_core import BIN, SCRIPT, Base, setUpModule  # noqa: F401  (setUpModule isolates git config)

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "hooks"
# CJK punctuation, kana, ideographs, Hangul and full-width forms, as code points so this file holds none
CJK_RANGES = [(0x3000, 0x30FF), (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xAC00, 0xD7AF), (0xFF00, 0xFFEF)]
CJK = re.compile("[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in CJK_RANGES) + "]")
# names of another host's tooling that must never leak into this plugin, split so this file holds none
LEGACY = ["." + "claude/", "claude" + "-wt", "CLAUDE_CODE" + "_SESSION_ID", "wt" + "Base",
          "Enter" + "Worktree", "Exit" + "Worktree"]


class HookBase(Base):
    def hook(self, name: str, payload, raw: str | None = None) -> dict:
        """Run hooks/<name>.sh with an AGY payload on stdin; it must exit 0 and print one JSON object."""
        stdin = raw if raw is not None else json.dumps(payload)
        p = subprocess.run([str(HOOKS / f"{name}.sh")], input=stdin, text=True, capture_output=True,
                           cwd=self.T, env=self.env())
        self.assertEqual(p.returncode, 0, f"{name}: {p.stdout}\n{p.stderr}")
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            self.fail(f"{name} printed no JSON object: {p.stdout!r} {p.stderr!r}")

    def payload(self, sid: str, event: str, cwd: Path | None = None, **extra) -> dict:
        cwd = self.R if cwd is None else cwd
        return {"conversationId": sid, "workspacePaths": [str(cwd)], "cwd": str(cwd), "hookEventName": event,
                "transcriptPath": str(self.T / "transcript.jsonl"),
                "artifactDirectoryPath": str(self.T / "artifacts"), "modelName": "auto", **extra}

    def edit(self, sid: str, path, *, tool="edit_file", error=None, event="PostToolUse", cwd=None) -> dict:
        data = self.payload(sid, event, cwd, stepIdx=3,
                            toolCall={"id": "toolu_01", "name": tool, "args": {"Path": str(path)}})
        if error:
            data["error"] = error
        return self.hook("post_edit" if event == "PostToolUse" else "pre_edit", data)

    def message(self, out: dict) -> str:
        """The text of a single injected system message, after checking the strict AGY shape."""
        self.assertEqual(list(out), ["injectSteps"])
        self.assertEqual(len(out["injectSteps"]), 1)
        step = out["injectSteps"][0]
        self.assertEqual(list(step), ["systemMessage"])
        self.assertEqual(list(step["systemMessage"]), ["systemMessage"])
        return step["systemMessage"]["systemMessage"]


# 1 -----------------------------------------------------------------------------
class TestPostEdit(HookBase):
    def test_edits_feed_plan_groups(self):
        self.write(self.R / "a.txt", "mine\n")
        self.write(self.R / "b.txt", "theirs\n")
        self.write(self.R / "u.txt", "nobody\n")
        self.write(self.R / "r.txt", "failed edit\n")
        self.assertEqual(self.edit("sess-A", self.R / "a.txt"), {})
        self.assertEqual(self.edit("sess-B", "b.txt", tool="write_file"), {})  # relative to cwd
        self.assertEqual(self.edit("sess-A", self.R / "r.txt", error="old string not found"), {})
        self.assertEqual(self.edit("sess-A", self.R / ".git" / "config"), {})
        self.assertEqual(self.edit("sess-A", self.T / "outside.txt"), {})

        plan = self.agy("plan", "--session", "sess-A")
        self.assertEqual([e["path"] for e in plan["ours"]], ["a.txt"])
        self.assertEqual([(e["path"], e["sessions"]) for e in plan["theirs"]], [("b.txt", ["sess-B"])])
        self.assertEqual(sorted(e["path"] for e in plan["unknown"]), ["r.txt", "u.txt"])
        self.assertEqual(plan["suggested_take"], ["a.txt"])
        log = (self.state / "sessions" / "sess-A.txt").read_text().splitlines()
        self.assertEqual(log, [f"{self.R}\ta.txt"])

    def test_edit_inside_worktree_is_recorded_there(self):
        wt = self.start("feat", "sess-A")
        self.write(wt / "w.txt", "w\n")
        self.edit("sess-A", wt / "w.txt", cwd=wt)
        out = self.agy("plan", "--session", "sess-A", cwd=wt)
        self.assertEqual([e["path"] for e in out["ours"]], ["w.txt"])

    def test_fails_open(self):
        plain = self.T / "plain"
        plain.mkdir()
        self.write(plain / "x.txt", "x\n")
        self.assertEqual(self.edit("sess-A", plain / "x.txt", cwd=plain), {})
        self.assertEqual(self.hook("post_edit", None, raw="not json"), {})
        self.assertEqual(self.hook("post_edit", None, raw=""), {})
        self.assertEqual(self.hook("post_edit", self.payload("sess-A", "PostToolUse")), {})  # no toolCall
        self.assertFalse((self.state / "sessions" / "sess-A.txt").exists())


# 2 -----------------------------------------------------------------------------
class TestSessionStart(HookBase):
    def test_silent_without_unlanded_work(self):
        self.assertEqual(self.hook("session_start", self.payload("s1", "SessionStart")), {})
        self.start("clean", "sess-C", "--no-bind")  # no commits, no dirty files: nothing to land
        self.assertEqual(self.hook("session_start", self.payload("s1", "SessionStart")), {})

    def test_lists_unlanded_and_dirty_worktrees(self):
        feat = self.start("feat", "sess-A", "--no-bind")
        self.commit(feat, "feat", **{"f.txt": "f\n"})
        wip = self.start("wip", "sess-B", "--no-bind")
        self.write(wip / "wip.txt", "wip\n")
        self.start("clean", "sess-C", "--no-bind")
        text = self.message(self.hook("session_start", self.payload("s1", "SessionStart")))
        self.assertTrue(text.startswith("agy-wt: worktrees with unlanded work in this repository:\n"))
        self.assertIn("- agy-wt-feat at .agents/worktrees/feat: 1 unlanded commit(s) on main", text)
        self.assertIn("- agy-wt-wip at .agents/worktrees/wip: 1 uncommitted file(s)", text)
        self.assertNotIn("agy-wt-clean", text)
        self.assertIn("/agy-wt:land", text)
        self.assertIn("/agy-wt:status", text)

        # an empty cwd falls back to the workspace path; a session inside a worktree skips its own
        text = self.message(self.hook("session_start", {**self.payload("s1", "SessionStart"), "cwd": ""}))
        self.assertIn("agy-wt-feat", text)
        text = self.message(self.hook("session_start", self.payload("s1", "SessionStart", cwd=feat)))
        self.assertNotIn("agy-wt-feat", text)
        self.assertIn("agy-wt-wip", text)

    def test_fails_open_outside_git(self):
        plain = self.T / "plain"
        plain.mkdir()
        self.assertEqual(self.hook("session_start", self.payload("s1", "SessionStart", cwd=plain)), {})
        self.assertEqual(self.hook("session_start", self.payload("s1", "SessionStart", cwd=self.T / "gone")), {})
        self.assertEqual(self.hook("session_start", None, raw="{"), {})


# 3 -----------------------------------------------------------------------------
class TestPreInvocation(HookBase):
    def turn(self, sid: str, n: int = 0) -> dict:
        return self.hook("pre_invocation", self.payload(sid, "PreInvocation", invocationNum=n, initialNumSteps=4))

    def test_announces_each_transition_once(self):
        self.assertEqual(self.turn("sess-A"), {})
        wt = self.start("feat", "sess-A")
        text = self.message(self.turn("sess-A"))
        self.assertEqual(text, f"agy-wt: this conversation is bound to worktree {os.path.realpath(wt)} (branch "
                               f"agy-wt-feat, base main). Perform edits, builds, tests, and commits inside "
                               f"{os.path.realpath(wt)}. Reading reference files in the main checkout ({self.R}) "
                               f"is fine. Run /agy-wt:land when ready to land.")
        self.assertEqual(self.turn("sess-A", 1), {})
        self.assertEqual(self.turn("sess-A", 2), {})
        self.assertEqual(self.turn("sess-B"), {})  # another conversation is not bound

        self.commit(wt, "feat", **{"f.txt": "f\n"})
        self.agy("land", "--session", "sess-A")
        self.assertFalse(wt.exists())
        text = self.message(self.turn("sess-A"))
        self.assertEqual(text, f"agy-wt: worktree binding cleared; this conversation is back on the main "
                               f"checkout ({self.R}).")
        self.assertEqual(self.turn("sess-A", 1), {})

        # a new binding is announced again, and so is `unbind`
        wt2 = self.start("next", "sess-A")
        self.assertIn(os.path.realpath(wt2), self.message(self.turn("sess-A")))
        self.assertEqual(self.turn("sess-A", 1), {})
        self.agy("unbind", "--session", "sess-A")
        self.assertIn("binding cleared", self.message(self.turn("sess-A")))
        self.assertEqual(self.turn("sess-A", 1), {})

    def test_fails_open(self):
        plain = self.T / "plain"
        plain.mkdir()
        self.assertEqual(self.hook("pre_invocation", self.payload("sess-A", "PreInvocation", cwd=plain)), {})
        self.assertEqual(self.hook("pre_invocation", {"cwd": str(self.R)}), {})
        self.assertEqual(self.hook("pre_invocation", None, raw="[]"), {})


# 4 -----------------------------------------------------------------------------
class TestPreEdit(HookBase):
    def pre(self, sid: str, path, tool="write_file") -> dict:
        return self.edit(sid, path, tool=tool, event="PreToolUse")

    def test_unbound_session_is_always_allowed(self):
        self.assertEqual(self.pre("sess-A", self.R / "a.txt"), {"decision": "allow"})

    def test_bound_session_asks_only_for_the_main_checkout(self):
        wt = self.start("feat", "sess-A")
        allow = {"decision": "allow"}
        self.assertEqual(self.pre("sess-A", wt / "a.txt"), allow)
        self.assertEqual(self.pre("sess-A", wt / "new" / "dir" / "n.txt", tool="edit_file"), allow)
        self.assertEqual(self.pre("sess-A", self.T / "artifacts" / "plan.md"), allow)
        self.assertEqual(self.pre("sess-A", "/tmp/scratch.txt"), allow)
        self.assertEqual(self.pre("sess-A", self.R / ".git" / "info" / "exclude"), allow)
        self.assertEqual(self.pre("sess-B", self.R / "a.txt"), allow)  # sess-B is not bound

        for target in (self.R / "a.txt", "a.txt", self.R / "src" / "new.py"):
            out = self.pre("sess-A", target)
            self.assertEqual(set(out), {"decision", "reason"})
            self.assertEqual(out["decision"], "ask")
            self.assertNotIn("overwrite", out)
        rel = os.path.join("src", "new.py")
        self.assertEqual(out["reason"], f"agy-wt: this conversation is bound to worktree {os.path.realpath(wt)} "
                                        f"(branch agy-wt-feat). Confirm if you intentionally want to modify {rel} "
                                        f"in the shared main checkout ({self.R}) instead of the worktree.")

    def test_fails_open_with_allow(self):
        self.start("feat", "sess-A")
        plain = self.T / "plain"
        plain.mkdir()
        allow = {"decision": "allow"}
        self.assertEqual(self.hook("pre_edit", None, raw="nope"), allow)
        self.assertEqual(self.hook("pre_edit", self.payload("sess-A", "PreToolUse")), allow)
        self.assertEqual(self.hook("pre_edit", self.payload("sess-A", "PreToolUse", cwd=plain,
                                                            toolCall={"args": {"Path": "x.txt"}})), allow)


# 5 -----------------------------------------------------------------------------
class TestOpen(HookBase):
    def setUp(self):
        super().setUp()
        self.calls = self.T / "agy-calls.txt"
        self.stub = self.T / "agy-stub"
        self.stub.write_text(f'#!/bin/sh\n{{ pwd -P; for a in "$@"; do printf "%s\\n" "$a"; done; }} > "{self.calls}"\n')
        self.stub.chmod(0o755)
        self.env_agy = {"AGY_BIN": str(self.stub)}

    def launched(self) -> tuple[str, list[str]]:
        lines = self.calls.read_text().splitlines()
        self.calls.unlink()
        return lines[0], lines[1:]

    def test_dry_run_changes_nothing(self):
        before = (self.git("for-each-ref"), self.git("worktree", "list"), self.porcelain())
        out = self.agy("open", "feat-auth", "--dry-run", "--", "--model", "flash", extra_env=self.env_agy)
        wt = self.R / ".agents" / "worktrees" / "feat-auth"
        self.assertEqual(out, {"ok": True, "name": "feat-auth", "branch": "agy-wt-feat-auth", "worktree": str(wt),
                               "reopened": False, "base": "main", "take": [], "dry_run": True,
                               "cmd": [str(self.stub), "--model", "flash"], "cwd": str(wt)})
        self.assertEqual((self.git("for-each-ref"), self.git("worktree", "list"), self.porcelain()), before)
        self.assertFalse(self.calls.exists())

        # flags before the name work as well, and a dirty --take path is checked
        self.write(self.R / "a.txt", "dirty\n")
        out = self.agy("open", "--dry-run", "feat-auth", "--take", "a.txt", "--prompt-interactive", "hi",
                       extra_env=self.env_agy)
        self.assertEqual((out["take"], out["cmd"][1:]), (["a.txt"], ["--prompt-interactive", "hi"]))
        err = self.agy("open", "x", "--dry-run", "--take", "b.txt", code=1, extra_env=self.env_agy)
        self.assertIn("not a modified or untracked path", err["error"])

    def test_creates_takes_and_execs_agy_inside(self):
        self.write(self.R / "a.txt", "moved\n")
        self.write(self.R / "b.txt", "stays\n")
        self.write(self.R / ".env", "SECRET=1\n")
        p = self.run_agy("open", "feat", "--take", "a.txt", "--", "--model", "flash", "two words",
                         extra_env=self.env_agy, use_bin=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        wt = self.R / ".agents" / "worktrees" / "feat"
        cwd, argv = self.launched()
        self.assertEqual(cwd, os.path.realpath(wt))
        self.assertEqual(argv, ["--model", "flash", "two words"])
        self.assertEqual(self.porcelain(), " M b.txt\n")
        self.assertEqual(self.porcelain(wt), " M a.txt\n")
        self.assertEqual((wt / "a.txt").read_text(), "moved\n")
        self.assertEqual((wt / ".env").read_text(), "SECRET=1\n")
        self.assertEqual(self.git("config", "--get", "branch.agy-wt-feat.agyWtBase").strip(), "main")
        self.assertEqual(list((self.state / "active").glob("*.json")), [])  # agy runs natively there

        # reopening without --take starts agy again in the same worktree
        p = self.run_agy("open", "feat", "--prompt-interactive", "hi", extra_env=self.env_agy)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("reopening", p.stderr)
        self.assertEqual(self.launched(), (os.path.realpath(wt), ["--prompt-interactive", "hi"]))
        self.assertEqual(self.porcelain(wt), " M a.txt\n")
        out = self.agy("open", "feat", "--dry-run", extra_env=self.env_agy)
        self.assertEqual((out["reopened"], out["base"]), (True, "main"))

        # --take on an existing worktree is refused rather than mixed in
        err = self.agy("open", "feat", "--take", "b.txt", code=1, extra_env=self.env_agy)
        self.assertIn("already exists", err["error"])

    def test_session_is_optional_and_recorded_when_given(self):
        self.write(self.R / "a.txt", "moved\n")
        p = self.run_agy("open", "feat", "--session", "sess-O", "--take", "a.txt", extra_env=self.env_agy)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.launched()
        wt = self.R / ".agents" / "worktrees" / "feat"
        self.assertEqual(self.git("config", "--get", "branch.agy-wt-feat.agyWtSession").strip(), "sess-O")
        self.assertEqual((self.state / "sessions" / "sess-O.txt").read_text(), f"{os.path.realpath(wt)}\ta.txt\n")
        self.assertFalse((self.state / "active" / "sess-O.json").exists())

    def test_missing_agy_changes_nothing(self):
        bindir = self.T / "bin"
        bindir.mkdir()
        git_bin = shutil.which("git")
        assert git_bin is not None
        os.symlink(git_bin, bindir / "git")
        path = f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin"
        if shutil.which("agy", path=path):
            self.skipTest("agy is installed in a system directory")
        err = self.agy("open", "feat", code=1, extra_env={"PATH": path})
        self.assertIn("agy binary not found", err["error"])
        self.assertFalse(self.branch_exists("agy-wt-feat"))
        self.assertFalse((self.R / ".agents" / "worktrees" / "feat").exists())


# 6 -----------------------------------------------------------------------------
class TestPluginLayout(unittest.TestCase):
    def test_manifest_hooks_and_skills(self):
        manifest = json.loads((ROOT / "plugin.json").read_text())
        self.assertEqual((manifest["name"], manifest["version"]), ("agy-wt", "0.1.0"))
        hooks = json.loads((ROOT / "hooks.json").read_text())["agy-wt"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart"])
        commands = [h["command"] for ev in ("SessionStart", "PreInvocation") for h in hooks[ev]]
        commands += [h["command"] for ev in ("PreToolUse", "PostToolUse") for g in hooks[ev] for h in g["hooks"]]
        for cmd in commands:
            script = ROOT / cmd
            self.assertTrue(script.is_file() and os.access(script, os.X_OK), cmd)
        for exe in (BIN, SCRIPT):
            self.assertTrue(os.access(exe, os.X_OK), exe)
        for skill in ("worktree", "land", "status"):
            text = (ROOT / "skills" / skill / "SKILL.md").read_text()
            front = re.match(r"---\n(.*?)\n---\n", text, re.S)
            self.assertIsNotNone(front, skill)
            assert front is not None
            self.assertIn(f"name: {skill}\n", front.group(1) + "\n")
            self.assertIn("description: ", front.group(1))
        self.assertFalse((ROOT / "rules" / "AGENTS.md").read_text().startswith("---"))

    def test_english_only_and_no_foreign_host_names(self):
        files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, text=True, capture_output=True).stdout
        scoped = [f for f in files.split("\0") if f and not f.startswith("docs/")
                  and f not in ("project.pmo", "DESIGNS.md")]
        for rel in scoped:
            text = (ROOT / rel).read_text(errors="replace")
            self.assertIsNone(CJK.search(text), f"non-English text in {rel}")
            for word in LEGACY:
                self.assertNotIn(word, text, f"{word} in {rel}")

    def test_agy_plugin_validate_strict(self):
        agy = shutil.which("agy")
        if not agy:
            self.skipTest("agy is not installed")
        p = subprocess.run([agy, "plugin", "validate", str(ROOT), "--strict", "--json"], text=True,
                           capture_output=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        report = json.loads(p.stdout)
        self.assertEqual([f for f in report["findings"] if f["severity"] != "note"], [])
        self.assertEqual({k: report["components"][k] for k in ("hooks", "rules", "skills")},
                         {"hooks": 1, "rules": 1, "skills": 3})


if __name__ == "__main__":
    unittest.main()
