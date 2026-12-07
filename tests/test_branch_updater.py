import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).resolve().parents[1] / "branch-updater"


class BranchUpdaterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.upstream = self.root / "upstream.git"
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = self.root / "branches.toml"
        git_config = self.root / "gitconfig"
        git_config.write_text("[user]\nname = Test\nemail = test@example.invalid\n")
        self.env = dict(
            os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(git_config),
        )
        self.git("init", "--bare", self.upstream)
        self.git("init", "--initial-branch=main", ".")
        (self.work / "other.txt").write_text("keep me\n")
        self.commit("file[1].txt", "base\n")

    def call(self, *args, status=0):
        result = subprocess.run(
            args, cwd=self.work, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout.strip()

    def git(self, *args):
        return self.call("git", *args)

    def commit(self, name, contents):
        (self.work / name).write_text(contents)
        self.git("add", ".")
        self.git("commit", "-m", f"Edit {name}")
        return self.git("rev-parse", "HEAD")

    def prepare(self, *, conflict=False, base_branch="main"):
        self.git("switch", "-c", "feature")
        original = self.commit("file[1].txt", "feature\n")
        self.git("switch", "main")
        base = self.commit("file[1].txt" if conflict else "main.txt", "upstream\n")
        self.git("push", self.upstream, f"HEAD:refs/heads/{base_branch}")
        self.git("switch", "feature")
        return original, base

    def configure(self, check=None, *, base_branch="main"):
        config = f"""
resolver = "codex"
timeout_seconds = 10

[[targets]]
id = "feature"
repo = "work"
upstream = {json.dumps(str(self.upstream))}
branch = "feature"
base = {json.dumps(base_branch)}
"""
        if check:
            config += f"check = {json.dumps(check)}\n"
        self.config.write_text(config)

    def run_cli(self, *args, status=0):
        return self.call(CLI, "--config", self.config, *args, status=status)

    def branch_tip(self, name="feature"):
        return self.git("rev-parse", f"refs/heads/{name}")

    def test_clean_rebase_requires_checks_to_pass(self):
        original, base = self.prepare(base_branch="master")
        self.git("remote", "add", "origin", self.root / "unused-fork.git")
        self.configure([sys.executable, "-c", "raise SystemExit(1)"], base_branch="master")
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)

        self.configure(base_branch="master")
        self.run_cli("run", "feature")
        self.assertEqual(self.git("rev-parse", "HEAD^"), base)
        self.assertEqual(self.git("branch", "--show-current"), "feature")
        self.assertEqual((self.work / "main.txt").read_text(), "upstream\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("-C", self.upstream, "for-each-ref", "--format=%(refname)", "refs/heads"), "refs/heads/master")
        self.assertIn("already contains upstream/master", self.run_cli("run"))

    def test_conflict_rebase_applies_resolver_edits(self):
        original, base = self.prepare(conflict=True)
        fake = self.root / "codex"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        self.configure()
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)

        fake.write_text(f"#!{sys.executable}\n" + r"""
from pathlib import Path
assert not Path("checkout/.git").exists()
Path("checkout/file[1].txt").write_text("merged\n")
Path("checkout/other.txt").write_text("ignore this edit\n")
""")
        self.run_cli("run")
        self.assertEqual(self.git("rev-parse", "HEAD^"), base)
        self.assertEqual((self.work / "other.txt").read_text(), "keep me\n")
        self.assertEqual(self.git("for-each-ref", "refs/heads/branch-updater/"), "")
        self.assertEqual((self.work / "file[1].txt").read_text(), "merged\n")

    def test_rebase_preserves_a_concurrent_local_commit(self):
        original, _ = self.prepare()
        self.configure(["git", "-C", str(self.work), "commit", "--allow-empty", "-m", "Concurrent commit"])
        self.run_cli("run", status=1)
        self.assertEqual(self.git("rev-parse", "HEAD^"), original)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Concurrent commit")

    def test_rebase_preserves_uncommitted_changes(self):
        original, _ = self.prepare()
        path = self.work / "other.txt"
        path.write_text("in progress\n")
        self.configure()
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)
        self.assertEqual(path.read_text(), "in progress\n")

    def test_rebase_preserves_an_ignored_file_at_an_incoming_path(self):
        original, _ = self.prepare()
        (self.work / ".git" / "info" / "exclude").write_text("main.txt\n")
        path = self.work / "main.txt"
        path.write_text("local data\n")
        self.configure()
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)
        self.assertEqual(path.read_text(), "local data\n")

    def test_rebase_preserves_a_paused_rebase(self):
        original, _ = self.prepare()
        self.call("git", "rebase", "--exec", "false", "main", status=1)
        manual_head = self.git("rev-parse", "HEAD")
        self.configure()
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)
        self.assertEqual(self.git("rev-parse", "HEAD"), manual_head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_rebase_rejects_unrelated_upstream(self):
        original, _ = self.prepare()
        self.git("switch", "--orphan", "unrelated")
        self.commit("unrelated.txt", "separate project\n")
        self.git("push", "--force", self.upstream, "HEAD:refs/heads/main")
        self.git("switch", "feature")
        self.configure()
        self.run_cli("run", status=1)
        self.assertEqual(self.branch_tip(), original)
