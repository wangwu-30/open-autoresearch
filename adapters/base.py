"""Normalized adapter output contract and isolation tier definitions."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

VALID_STATUSES = frozenset({"completed", "failed", "aborted", "stalled"})
VALID_OUTCOME_KINDS = frozenset({"candidate", "dead_end", "blocked"})
VALID_ISOLATION_TIERS = frozenset({"os_sandbox", "disallowed_tools", "prompt_and_git_guard"})


@dataclass
class AdapterResult:
    """Normalized result returned by all runtime adapters."""

    status: str
    deliverable_complete: bool
    outcome_kind: str
    vendor: str
    resolved_model: str
    isolation_tier: str
    usage: Dict[str, Any] = field(default_factory=dict)
    blocker_fingerprint: Optional[str] = None
    artifact_dir: Optional[str] = None
    summary: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"Invalid adapter status: {self.status!r}")
        if self.outcome_kind not in VALID_OUTCOME_KINDS:
            raise ValueError(f"Invalid outcome_kind: {self.outcome_kind!r}")
        if self.isolation_tier not in VALID_ISOLATION_TIERS:
            raise ValueError(f"Invalid isolation_tier: {self.isolation_tier!r}")
        # Enforce separation between process completion and deliverable completeness.
        if self.status != "completed" and self.deliverable_complete:
            raise ValueError("deliverable_complete cannot be True when status != 'completed'")

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AdapterResult":
        return cls(
            status=str(data["status"]),
            deliverable_complete=bool(data.get("deliverable_complete", False)),
            outcome_kind=str(data.get("outcome_kind", "blocked")),
            vendor=str(data["vendor"]),
            resolved_model=str(data["resolved_model"]),
            isolation_tier=str(data.get("isolation_tier", "prompt_and_git_guard")),
            usage=dict(data.get("usage") or {}),
            blocker_fingerprint=data.get("blocker_fingerprint"),
            artifact_dir=data.get("artifact_dir"),
            summary=str(data.get("summary", "")),
            payload=dict(data.get("payload") or {}),
        )
