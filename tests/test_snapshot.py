"""Tests for committed-Git-snapshot reading (blocking draft read leakage & symlinks)."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from core.snapshot import read_committed_snapshot, read_committed_text


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class TestSnapshot(unittest.TestCase):
    def test_ignores_uncommitted_edits_untracked_files_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")

            (repo / "AGENTS.md").write_text("committed truth\n", encoding="utf-8")
            (repo / "link.txt").symlink_to("AGENTS.md")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # Mutate tracked file without committing + create untracked draft.
            (repo / "AGENTS.md").write_text("UNCOMMITTED DRAFT POLLUTION\n", encoding="utf-8")
            (repo / "draft.md").write_text("untracked draft\n", encoding="utf-8")

            snap = read_committed_snapshot(repo, ref="HEAD")
            self.assertIn("AGENTS.md", snap["files"])
            self.assertNotIn("draft.md", snap["files"])
            self.assertNotIn("link.txt", snap["files"])
            self.assertEqual(read_committed_text(repo, "AGENTS.md"), "committed truth\n")


if __name__ == "__main__":
    unittest.main()
