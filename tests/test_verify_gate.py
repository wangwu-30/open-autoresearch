"""Tests for writer/judge separation, resolved model IDs, TOCTOU manifest freeze, and owner exclusivity."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.verify_gate import (
    check_pr_publish_eligibility,
    freeze_artifact_manifest,
    validate_judge_separation,
    validate_resolved_model,
    verify_manifest_unchanged,
)


class TestVerifyGate(unittest.TestCase):
    def test_reject_raw_aliases_and_same_vendor(self) -> None:
        for alias in ("default", "sonnet", "pro", "flash", "auto", ""):
            with self.assertRaises(ValueError):
                validate_resolved_model(alias, "anthropic")

        validate_resolved_model("claude-sonnet-4-6", "anthropic")

        with self.assertRaises(ValueError):
            validate_judge_separation(
                "contributor:alice", "openai", "contributor:bob", "openai", "gpt-6-astra"
            )

        with self.assertRaises(ValueError):
            validate_judge_separation(
                "contributor:alice", "openai", "contributor:alice", "anthropic", "claude-sonnet-4-6"
            )

        validate_judge_separation(
            "contributor:alice", "openai", "contributor:bob", "anthropic", "claude-sonnet-4-6"
        )

    def test_toctou_manifest_freeze_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            art = Path(td)
            (art / "fix.patch").write_text("--- a/x.py\n+++ b/x.py\n", encoding="utf-8")
            manifest = freeze_artifact_manifest(art)
            verify_manifest_unchanged(art, manifest)

            # Tamper byte -> TOCTOU_DRIFT
            (art / "fix.patch").write_text("--- a/x.py\n+++ b/x.py\n# edited\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                verify_manifest_unchanged(art, manifest)
            self.assertIn("TOCTOU_DRIFT", str(ctx.exception))

            # Symlink rejected
            (art / "evil_link").symlink_to("/etc/hosts")
            with self.assertRaises(ValueError):
                freeze_artifact_manifest(art)

    def test_owner_72h_pr_exclusivity_window(self) -> None:
        t0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
        cand = {
            "id": "c1",
            "type": "candidate_produced",
            "data": {
                "candidate_id": "cand-1",
                "owner_github": "alice",
                "owner_exclusive_until": (t0 + timedelta(hours=72)).isoformat(),
                "artifact_sha256": "a" * 64,
            },
        }
        verifs = [
            {
                "id": "v1",
                "type": "verification_recorded",
                "data": {
                    "candidate_id": "cand-1",
                    "artifact_sha256": "a" * 64,
                    "verdict": "passed",
                },
            }
        ]

        # Owner allowed immediately.
        gate_alice = check_pr_publish_eligibility(cand, verifs, "alice", now=t0 + timedelta(hours=1))
        self.assertTrue(gate_alice["eligible"])
        self.assertTrue(gate_alice["manual_review_required"])

        # Non-owner blocked within 72h.
        gate_bob = check_pr_publish_eligibility(cand, verifs, "bob", now=t0 + timedelta(hours=12))
        self.assertFalse(gate_bob["eligible"])
        self.assertEqual(gate_bob["reason"], "owner_exclusive_window_active")

        # Non-owner allowed after 72h expiry.
        gate_bob_after = check_pr_publish_eligibility(cand, verifs, "bob", now=t0 + timedelta(hours=73))
        self.assertTrue(gate_bob_after["eligible"])


if __name__ == "__main__":
    unittest.main()
