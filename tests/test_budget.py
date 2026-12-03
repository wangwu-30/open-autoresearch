"""Tests for 3-layer local budget guard, outer/inner caps, stall breaker, and token metering."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.budget import BudgetGuard, BudgetPolicy, extract_authoritative_usage


class TestBudget(unittest.TestCase):
    def test_token_metering_laws(self) -> None:
        # Never add cache_read or reasoning on top of total.
        parsed = extract_authoritative_usage(
            {
                "total": 1000,
                "input": 800,
                "output": 200,
                "cache_read": 5000,
                "cache_write": 1200,
                "reasoning": 400,
                "usd": 0.05,
            }
        )
        self.assertEqual(parsed["status"], "known")
        self.assertEqual(parsed["tokens_total"], 1000)
        self.assertAlmostEqual(parsed["usd"], 0.05)

        # Missing usage must return 'unknown', NEVER 0 or $0.
        missing = extract_authoritative_usage(None)
        self.assertEqual(missing["status"], "unknown")
        self.assertIsNone(missing["tokens_total"])
        self.assertIsNone(missing["usd"])

    def test_quota_floor_daily_and_run_caps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "budget.jsonl"
            policy = BudgetPolicy(
                subscription_min_remaining_pct=15.0,
                daily_max_tokens=1000,
                daily_max_usd=1.0,
                run_max_tokens=600,
                run_max_usd=0.5,
                outer_max_started_trials=5,
                outer_max_consecutive_abnormal=2,
                inner_max_fix_attempts=3,
                stall_max_rounds_without_new_signal=2,
            )
            guard = BudgetGuard(policy, ledger)
            now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)

            ok, reason = guard.check_admission(quota_snapshot={"remaining_pct": 10.0}, now=now)
            self.assertFalse(ok)
            self.assertEqual(reason, "quota_floor_reached")

            ok, _ = guard.check_admission(quota_snapshot={"remaining_pct": 40.0}, now=now)
            self.assertTrue(ok)

            guard.record_admission("r1", "m1", "t1", now=now)
            ok, reason = guard.record_turn("r1", {"total": 400, "usd": 0.2}, now=now)
            self.assertTrue(ok)
            ok, reason = guard.record_turn("r1", {"total": 250, "usd": 0.1}, now=now)
            self.assertFalse(ok)
            self.assertEqual(reason, "run_token_cap_reached")

            # Run 2 hits run USD cap.
            guard.record_admission("r2", "m1", "t2", now=now)
            ok, reason = guard.record_turn("r2", {"total": 100, "usd": 0.55}, now=now)
            self.assertFalse(ok)
            self.assertEqual(reason, "run_usd_cap_reached")

            # Run 3 hits daily token cap (650 + 100 + 300 = 1050 >= 1000).
            guard.record_admission("r3", "m1", "t3", now=now)
            ok, reason = guard.record_turn("r3", {"total": 300, "usd": 0.05}, now=now)
            self.assertFalse(ok)
            self.assertEqual(reason, "daily_token_cap_reached")

            ok_adm, reason_adm = guard.check_admission(now=now)
            self.assertFalse(ok_adm)
            self.assertEqual(reason_adm, "daily_token_cap_reached")

    def test_outer_abnormal_trial_and_two_round_stall_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "budget.jsonl"
            policy = BudgetPolicy(
                outer_max_started_trials=4,
                outer_max_consecutive_abnormal=2,
                inner_max_fix_attempts=5,
                stall_max_rounds_without_new_signal=2,
            )
            guard = BudgetGuard(policy, ledger)
            now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)

            # 2-round identical blocker trips stall breaker.
            guard.record_admission("r1", "m1", "t1", now=now)
            ok1, _ = guard.record_turn("r1", {"total": 100}, blocker_fingerprint="missing_cuda", now=now)
            self.assertTrue(ok1)
            ok2, reason2 = guard.record_turn("r1", {"total": 100}, blocker_fingerprint="missing_cuda", now=now)
            self.assertFalse(ok2)
            self.assertEqual(reason2, "stall_breaker")
            guard.record_run_outcome("r1", "abnormal", now=now)

            # Second consecutive abnormal exit (even with 0 turns) trips outer consecutive abnormal cap.
            guard.record_admission("r2", "m1", "t2", now=now)
            guard.record_run_outcome("r2", "abnormal", now=now)
            ok_adm, reason_adm = guard.check_admission(now=now)
            self.assertFalse(ok_adm)
            self.assertEqual(reason_adm, "consecutive_abnormal_cap_reached")


if __name__ == "__main__":
    unittest.main()
