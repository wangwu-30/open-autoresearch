"""L2 3-layer local hard budget & stall guard."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.contracts import utc_now


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def extract_authoritative_usage(raw_usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read authoritative token/cost metrics without double-counting cache or reasoning tokens."""
    if not isinstance(raw_usage, dict):
        return {"status": "unknown", "tokens_total": None, "usd": None}

    tokens_total: Optional[int] = None
    if _is_number(raw_usage.get("total")):
        tokens_total = int(raw_usage["total"])
    elif _is_number(raw_usage.get("tokens_total")):
        tokens_total = int(raw_usage["tokens_total"])
    else:
        inp = raw_usage.get("input", raw_usage.get("input_tokens"))
        out = raw_usage.get("output", raw_usage.get("output_tokens"))
        if _is_number(inp) or _is_number(out):
            tokens_total = int(inp or 0) + int(out or 0)

    usd: Optional[float] = None
    for key in ("usd", "cost_usd"):
        if _is_number(raw_usage.get(key)):
            usd = float(raw_usage[key])
            break

    if tokens_total is None and usd is None:
        return {"status": "unknown", "tokens_total": None, "usd": None}

    return {
        "status": "known",
        "tokens_total": tokens_total,
        "usd": usd,
    }


@dataclass
class BudgetPolicy:
    """Hard local budget limits enforced in code before and during worker turns."""

    subscription_min_remaining_pct: Optional[float] = 10.0
    daily_max_tokens: int = 500_000
    daily_max_usd: float = 10.0
    run_max_tokens: int = 120_000
    run_max_usd: float = 3.0
    outer_max_started_trials: int = 5
    outer_max_consecutive_abnormal: int = 2
    inner_max_fix_attempts: int = 3
    stall_max_rounds_without_new_signal: int = 2

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "BudgetPolicy":
        if not data:
            return cls()
        return cls(
            subscription_min_remaining_pct=data.get("subscription_min_remaining_pct", 10.0),
            daily_max_tokens=int(data.get("daily_max_tokens", 500_000)),
            daily_max_usd=float(data.get("daily_max_usd", 10.0)),
            run_max_tokens=int(data.get("run_max_tokens", 120_000)),
            run_max_usd=float(data.get("run_max_usd", 3.0)),
            outer_max_started_trials=int(data.get("outer_max_started_trials", 5)),
            outer_max_consecutive_abnormal=int(data.get("outer_max_consecutive_abnormal", 2)),
            inner_max_fix_attempts=int(data.get("inner_max_fix_attempts", 3)),
            stall_max_rounds_without_new_signal=int(data.get("stall_max_rounds_without_new_signal", 2)),
        )


class BudgetGuard:
    """Append-only local ledger enforcing quota, daily/run caps, outer trials, and 2-round stall breakers."""

    def __init__(self, policy: BudgetPolicy, ledger_path: Path) -> None:
        self.policy = policy
        self.ledger_path = Path(ledger_path)

    def _append(self, record: Dict[str, Any]) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _read_entries(self) -> List[Dict[str, Any]]:
        if not self.ledger_path.exists():
            return []
        rows: List[Dict[str, Any]] = []
        for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def summarize(self, *, run_id: Optional[str] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
        now_dt = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        today_prefix = now_dt.strftime("%Y-%m-%d")

        daily_tokens = 0
        daily_usd = 0.0
        started_trials_today = 0
        outcomes: List[str] = []

        run_tokens = 0
        run_usd = 0.0
        run_fix_attempts = 0
        run_blockers: List[str] = []

        for row in self._read_entries():
            ts = str(row.get("timestamp", ""))
            ev = row.get("event")
            is_today = ts.startswith(today_prefix)

            if is_today:
                if ev == "admission":
                    started_trials_today += 1
                elif ev == "turn":
                    if _is_number(row.get("tokens_total")):
                        daily_tokens += int(row["tokens_total"])
                    if _is_number(row.get("usd")):
                        daily_usd += float(row["usd"])
                elif ev == "outcome":
                    outcomes.append(str(row.get("status", "abnormal")))

            if run_id and row.get("run_id") == run_id and ev == "turn":
                if _is_number(row.get("tokens_total")):
                    run_tokens += int(row["tokens_total"])
                if _is_number(row.get("usd")):
                    run_usd += float(row["usd"])
                if row.get("is_fix_attempt"):
                    run_fix_attempts += 1
                fp = row.get("blocker_fingerprint")
                run_blockers.append(str(fp) if fp else "")

        consecutive_abnormal = 0
        for status in reversed(outcomes):
            if status in ("abnormal", "failed", "crashed", "aborted"):
                consecutive_abnormal += 1
            else:
                break

        consecutive_same_blocker = 0
        if run_blockers and run_blockers[-1]:
            last_fp = run_blockers[-1]
            for fp in reversed(run_blockers):
                if fp == last_fp:
                    consecutive_same_blocker += 1
                else:
                    break

        return {
            "date_utc": today_prefix,
            "daily_tokens": daily_tokens,
            "daily_usd": round(daily_usd, 6),
            "started_trials_today": started_trials_today,
            "consecutive_abnormal": consecutive_abnormal,
            "run_tokens": run_tokens,
            "run_usd": round(run_usd, 6),
            "run_fix_attempts": run_fix_attempts,
            "consecutive_same_blocker": consecutive_same_blocker,
        }

    def check_admission(
        self,
        *,
        quota_snapshot: Optional[Dict[str, Any]] = None,
        outer_state: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Layer 1 & 2 pre-flight admission check before starting any model session."""
        if (
            self.policy.subscription_min_remaining_pct is not None
            and isinstance(quota_snapshot, dict)
            and _is_number(quota_snapshot.get("remaining_pct"))
        ):
            if float(quota_snapshot["remaining_pct"]) < float(self.policy.subscription_min_remaining_pct):
                return False, "quota_floor_reached"

        stats = self.summarize(now=now)
        if stats["daily_tokens"] >= self.policy.daily_max_tokens:
            return False, "daily_token_cap_reached"
        if stats["daily_usd"] >= self.policy.daily_max_usd:
            return False, "daily_usd_cap_reached"

        started = stats["started_trials_today"]
        abnormal = stats["consecutive_abnormal"]
        if isinstance(outer_state, dict):
            if _is_number(outer_state.get("started_trials")):
                started = max(started, int(outer_state["started_trials"]))
            if _is_number(outer_state.get("consecutive_abnormal")):
                abnormal = max(abnormal, int(outer_state["consecutive_abnormal"]))

        if started >= self.policy.outer_max_started_trials:
            return False, "outer_trial_cap_reached"
        if abnormal >= self.policy.outer_max_consecutive_abnormal:
            return False, "consecutive_abnormal_cap_reached"

        return True, None

    def record_admission(
        self,
        run_id: str,
        mission_id: str,
        topic_id: str,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        """Count started trial immediately on admission (before execution)."""
        self._append(
            {
                "event": "admission",
                "timestamp": utc_now(now),
                "run_id": run_id,
                "mission_id": mission_id,
                "topic_id": topic_id,
            }
        )

    def record_turn(
        self,
        run_id: str,
        raw_usage: Optional[Dict[str, Any]],
        *,
        blocker_fingerprint: Optional[str] = None,
        status: str = "ok",
        is_fix_attempt: bool = False,
        now: Optional[datetime] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Record turn usage and check run, daily, inner-fix, and 2-round stall breakers."""
        parsed = extract_authoritative_usage(raw_usage)
        self._append(
            {
                "event": "turn",
                "timestamp": utc_now(now),
                "run_id": run_id,
                "usage_status": parsed["status"],
                "tokens_total": parsed["tokens_total"],
                "usd": parsed["usd"],
                "blocker_fingerprint": blocker_fingerprint,
                "status": status,
                "is_fix_attempt": bool(is_fix_attempt),
            }
        )

        stats = self.summarize(run_id=run_id, now=now)
        if stats["run_tokens"] >= self.policy.run_max_tokens:
            return False, "run_token_cap_reached"
        if stats["run_usd"] >= self.policy.run_max_usd:
            return False, "run_usd_cap_reached"
        if stats["daily_tokens"] >= self.policy.daily_max_tokens:
            return False, "daily_token_cap_reached"
        if stats["daily_usd"] >= self.policy.daily_max_usd:
            return False, "daily_usd_cap_reached"
        if stats["run_fix_attempts"] >= self.policy.inner_max_fix_attempts:
            return False, "inner_fix_cap_reached"
        if stats["consecutive_same_blocker"] >= self.policy.stall_max_rounds_without_new_signal:
            return False, "stall_breaker"

        return True, None

    def record_run_outcome(
        self,
        run_id: str,
        status: str,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        """Record final outcome ('completed' vs 'abnormal'/'failed') for consecutive failure tracking."""
        self._append(
            {
                "event": "outcome",
                "timestamp": utc_now(now),
                "run_id": run_id,
                "status": status,
            }
        )
