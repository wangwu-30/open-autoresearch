"""Tests for atomic Git-ref CAS task-claim leases."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.lease import acquire_claim, inspect_claim, list_claims, release_claim


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


class TestLease(unittest.TestCase):
    def test_atomic_race_renew_expiry_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "remote.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-b", "main")

            seed = root / "seed"
            _git(root, "clone", str(bare), str(seed))
            _git(seed, "config", "user.name", "Seed")
            _git(seed, "config", "user.email", "seed@example.com")
            (seed / "README.md").write_text("hi\n", encoding="utf-8")
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "init")
            _git(seed, "branch", "-M", "main")
            _git(seed, "push", "-u", "origin", "main")

            repo_a = root / "alice"
            repo_b = root / "bob"
            _git(root, "clone", "-b", "main", str(bare), str(repo_a))
            _git(root, "clone", "-b", "main", str(bare), str(repo_b))

            t0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)

            # Force deterministic race: alice inspects unclaimed, then bob claims & pushes before alice pushes.
            def bob_sneaks_in() -> None:
                res_b = acquire_claim(
                    repo_b, "oss-bug-hunter", "topic-1", "bob",
                    ttl_seconds=1800, run_id="run-b", now=t0,
                )
                self.assertTrue(res_b["acquired"])
                self.assertEqual(res_b["reason"], "claimed")

            res_a = acquire_claim(
                repo_a, "oss-bug-hunter", "topic-1", "alice",
                ttl_seconds=1800, run_id="run-a", now=t0,
                _after_inspect_hook=bob_sneaks_in,
            )
            self.assertFalse(res_a["acquired"])
            self.assertEqual(res_a["reason"], "lost_race")
            self.assertEqual(res_a["current"]["claim"]["holder"], "bob")

            # Active lock rejects other holder before expiry.
            res_a2 = acquire_claim(
                repo_a, "oss-bug-hunter", "topic-1", "alice",
                ttl_seconds=1800, now=t0 + timedelta(seconds=600),
            )
            self.assertFalse(res_a2["acquired"])
            self.assertEqual(res_a2["reason"], "held_by_other")

            # Same holder renews cleanly.
            res_b2 = acquire_claim(
                repo_b, "oss-bug-hunter", "topic-1", "bob",
                ttl_seconds=1800, now=t0 + timedelta(seconds=600),
            )
            self.assertTrue(res_b2["acquired"])
            self.assertEqual(res_b2["reason"], "renewed")

            # Expired TTL allows alice takeover.
            t_exp = t0 + timedelta(seconds=3000)
            res_a3 = acquire_claim(
                repo_a, "oss-bug-hunter", "topic-1", "alice",
                ttl_seconds=1800, now=t_exp,
            )
            self.assertTrue(res_a3["acquired"])
            self.assertEqual(res_a3["reason"], "claimed")
            self.assertEqual(res_a3["claim"]["holder"], "alice")

            # Release tombstone allows immediate re-claim.
            rel = release_claim(repo_a, "oss-bug-hunter", "topic-1", "alice", outcome="done", now=t_exp + timedelta(seconds=10))
            self.assertTrue(rel["released"])
            insp = inspect_claim(repo_b, "oss-bug-hunter", "topic-1", now=t_exp + timedelta(seconds=20))
            self.assertEqual(insp["status"], "released")

            claims = list_claims(repo_b, now=t_exp + timedelta(seconds=20))
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0]["topic_id"], "topic-1")


if __name__ == "__main__":
    unittest.main()
