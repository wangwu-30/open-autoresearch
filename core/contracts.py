"""L0 contracts: Fact v2 schema, canonical hashing, UTC timestamps, secret guards."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 2
KINDS = frozenset({"observation", "decision", "definition"})
REQUIRED_FIELDS = frozenset(
    {"schema_version", "id", "timestamp", "actor", "kind", "type", "scope", "summary", "data"}
)
OPTIONAL_FIELDS = frozenset(
    {"occurred_at", "subject", "basis", "evidence", "supersedes", "run_id", "legacy_refs"}
)

ACTOR_RE = re.compile(r"^(human|contributor|agent|system):[A-Za-z0-9._/@-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UTC_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T\d{2}:\d{2}:\d{2}(\.\d+)?\+00:00$")
SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

SECRET_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9_]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|AIza[0-9A-Za-z_-]{30,})"
)


def utc_now(dt: Optional[datetime] = None) -> str:
    """Return UTC ISO-8601 string guaranteed to end with +00:00."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    elif dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def parse_utc(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest for raw bytes."""
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    """Deterministic UTF-8 JSON serialization."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def contains_secret(text: str) -> bool:
    """Check whether text matches known token/private-key patterns."""
    return bool(SECRET_RE.search(text))


def make_fact(
    actor: str,
    kind: str,
    fact_type: str,
    scope: str,
    summary: str,
    data: Dict[str, Any],
    *,
    subject: Optional[str] = None,
    basis: Optional[List[str]] = None,
    evidence: Optional[List[Dict[str, Any]]] = None,
    supersedes: Optional[str] = None,
    run_id: Optional[str] = None,
    occurred_at: Optional[str] = None,
    legacy_refs: Optional[List[str]] = None,
    timestamp: Optional[str] = None,
    fact_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a Fact v2 dictionary and validate its schema."""
    entry: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": fact_id or str(uuid.uuid4()),
        "timestamp": timestamp or utc_now(),
        "actor": actor,
        "kind": kind,
        "type": fact_type,
        "scope": scope,
        "summary": summary,
        "data": data,
    }
    if occurred_at is not None:
        entry["occurred_at"] = occurred_at
    if subject is not None:
        entry["subject"] = subject
    if basis is not None:
        entry["basis"] = basis
    if evidence is not None:
        entry["evidence"] = evidence
    if supersedes is not None:
        entry["supersedes"] = supersedes
    if run_id is not None:
        entry["run_id"] = run_id
    if legacy_refs is not None:
        entry["legacy_refs"] = legacy_refs

    errs = check_fact_schema(entry)
    if errs:
        raise ValueError("Invalid fact: " + "; ".join(errs))
    return entry


def check_fact_schema(entry: Any) -> List[str]:
    """Validate a Fact v2 entry; returns a list of human-readable errors."""
    if not isinstance(entry, dict):
        return ["fact entry must be a JSON object"]

    errs: List[str] = []
    if entry.get("schema_version") != SCHEMA_VERSION:
        errs.append("schema_version must be 2")

    missing = REQUIRED_FIELDS - set(entry.keys())
    if missing:
        errs.append(f"missing {sorted(missing)}")

    extra = set(entry.keys()) - REQUIRED_FIELDS - OPTIONAL_FIELDS
    if extra:
        errs.append(f"unknown fields {sorted(extra)}")

    kind = entry.get("kind")
    if kind not in KINDS:
        errs.append(f"bad kind {kind!r}")

    actor = str(entry.get("actor", ""))
    if not ACTOR_RE.match(actor):
        errs.append(f"bad actor {entry.get('actor')!r}")

    if kind == "decision" and not actor.startswith("human:"):
        errs.append("decision facts must have a human actor (agents draft, humans merge)")

    for field in ("timestamp", "occurred_at"):
        if field in entry and not UTC_TS_RE.match(str(entry[field])):
            errs.append(f"bad {field} {entry[field]!r} (UTC ISO-8601 with +00:00 required)")

    ev_list = entry.get("evidence")
    if ev_list is not None:
        if not isinstance(ev_list, list):
            errs.append("evidence must be a list")
        else:
            for ev in ev_list:
                if not isinstance(ev, dict) or not SHA256_RE.match(str(ev.get("sha256", ""))):
                    errs.append(f"bad evidence ref {ev!r}")

    for list_field in ("basis", "legacy_refs"):
        if list_field in entry and not isinstance(entry[list_field], list):
            errs.append(f"{list_field} must be a list")

    if not isinstance(entry.get("data"), dict):
        errs.append("data must be an object")

    if not str(entry.get("summary", "")).strip():
        errs.append("summary must not be empty")

    if not str(entry.get("type", "")).strip():
        errs.append("type must not be empty")

    try:
        serialized = json.dumps(entry, ensure_ascii=False)
        if contains_secret(serialized):
            errs.append("secret or token pattern detected in fact payload")
    except (TypeError, ValueError) as exc:
        errs.append(f"unserializable fact: {exc}")

    return errs
