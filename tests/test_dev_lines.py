"""Maintenance lines (2026-12-10): work on a part of a project that main no longer runs (e2e's AutoRef lives on in the
qa-20261203-3 tree) -- a candidate branches from line/NAME, finish merges into it and never into main, release tags it
NAME-YYYYMMDD-N so machines that install the newest project release never take it."""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from reins import dev
from reins.store import ReinsError, connect


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout.strip()


class Lines(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("REINS_HOME", "REINS_SESSION")}
        self.tmp = Path(tempfile.mkdtemp(prefix="reins-ln-"))
        os.environ["REINS_HOME"] = str(self.tmp / "home")
        os.environ["REINS_SESSION"] = "sess-A"
        self.con = connect(self.tmp / "home")
        self.repo = self.tmp / "proj"; self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main"); git(self.repo, "config", "user.email", "t@t"); git(self.repo, "config", "user.name", "t")
        (self.repo / "reins.toml").write_text(
            'project = "p"\n[dev]\ngate = "false"\nline_gate = "test -f old.txt"\nrelease_prefix = "qa"\n'
            '[modules.m]\nabout = "a module"\nfiles = ["*.txt"]\nprompts = ["ask"]\n'
            '[prompts.ask]\nfile = "new.txt"\n')   # main's prompt file: the line's tree has none
        (self.repo / "old.txt").write_text("v1\n")
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "init")
        git(self.repo, "tag", "-a", "qa-20261203-3", "-m", "old release")
        git(self.repo, "rm", "-q", "old.txt"); (self.repo / "new.txt").write_text("main moved on\n")
        git(self.repo, "add", "-A"); git(self.repo, "commit", "-qm", "main drops old.txt")
        self.main0 = git(self.repo, "rev-parse", "main")

    def tearDown(self):
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_line_from_tag_finish_and_release_leave_main_alone(self):
        with self.assertRaises(ReinsError):                      # no line yet: --base is needed once
            dev.start(self.con, self.repo, "m", "fix", "old file reads v2 on the line", line="autoref")
        r = dev.start(self.con, self.repo, "m", "fix", "old file reads v2 on the line", line="autoref", base="qa-20261203-3")
        wt = Path(r["worktree"])
        self.assertTrue((wt / "old.txt").exists())               # the candidate starts from the tag's tree
        (wt / "old.txt").write_text("v2\n"); git(wt, "commit", "-qam", "v2")
        f = dev.finish(self.con, r["version"])                   # line_gate runs (main's gate is 'false')
        self.assertEqual(f["into"], "line/autoref")
        self.assertEqual(git(self.repo, "rev-parse", "main"), self.main0)
        self.assertEqual(git(self.repo, "show", "line/autoref:old.txt"), "v2")
        rel = dev.release(self.con, self.repo, "autoref plus fix", line="autoref")
        self.assertTrue(rel["name"].startswith("autoref-"))
        self.assertIsNone(rel["post_release"])
        self.assertEqual(git(self.repo, "show", f"{rel['name']}:old.txt"), "v2")
        self.assertEqual(git(self.repo, "tag", "-l", "qa-*"), "qa-20261203-3")   # no new qa- tag
        self.assertEqual(rel["versions"], [r["version"]])
        r2 = dev.start(self.con, self.repo, "m", "more", "another change on the same line", line="autoref")   # the line exists: no --base
        self.assertEqual(git(Path(r2["worktree"]), "show", "HEAD:old.txt"), "v2")

    def test_line_names_that_look_like_releases_are_refused(self):
        for bad in ("qa", "qafix", "Auto", "a"):
            with self.assertRaises(ReinsError):
                dev.start(self.con, self.repo, "m", "x", "a change with a bad line name", line=bad, base="qa-20261203-3")


if __name__ == "__main__":
    unittest.main()
