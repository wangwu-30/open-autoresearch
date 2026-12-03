"""L2 atomic Git-ref CAS task-claim leases (refs/claims/<mission>/<topic>)."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.contracts import SLUG_RE, parse_utc, utc_now

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
RACE_STDERR_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "rejected",
    "stale info",
    "atomic push failed",
    "already exists",
    "cannot lock ref",
    "failed to lock",
)


def _normalize_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_claim_key(mission_id: str, topic_id: str) -> str:
    """Validate mission and topic identifiers and return canonical Git claim ref."""
    if not SLUG_RE.match(mission_id):
        raise ValueError(f"Invalid mission_id {mission_id!r}; expected {SLUG_RE.pattern}")
    if not SLUG_RE.match(topic_id):
        raise ValueError(f"Invalid topic_id {topic_id!r}; expected {SLUG_RE.pattern}")
    return f"refs/claims/{mission_id}/{topic_id}"


def _run_git(
    repo: Path,
    args: List[str],
    *,
    git_cmd: Optional[List[str]] = None,
) -> subprocess.CompletedProcess:
    base = list(git_cmd) if git_cmd else ["git"]
    cmd = [
        *base,
        "--no-optional-locks",
        "-C",
        str(repo),
        "-c",
        "user.name=open-autoresearch-lease",
        "-c",
        "user.email=lease@open-autoresearch.local",
        *args,
    ]
    return subprocess.run(cmd, text=True, capture_output=True)


def _read_claim_commit(repo: Path, oid: str) -> Dict[str, Any]:
    log_proc = _run_git(repo, ["log", "-1", "--format=%B", oid])
    if log_proc.returncode != 0:
        raise RuntimeError(f"git log failed for {oid}: {log_proc.stderr.strip()}")
    return json.loads(log_proc.stdout.strip())


def inspect_claim(
    repo: Path,
    mission_id: str,
    topic_id: str,
    *,
    remote: str = "origin",
    now: Optional[datetime] = None,
    git_cmd: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Inspect a remote task-claim ref without mutating local branches."""
    ref = validate_claim_key(mission_id, topic_id)
    repo = Path(repo)
    ls_proc = _run_git(repo, ["ls-remote", "--exit-code", remote, ref], git_cmd=git_cmd)
    if ls_proc.returncode == 2:
        return {
            "status": "unclaimed",
            "mission_id": mission_id,
            "topic_id": topic_id,
            "ref": ref,
            "commit": None,
            "claim": None,
        }
    if ls_proc.returncode != 0:
        raise RuntimeError(f"git ls-remote failed ({ls_proc.returncode}): {ls_proc.stderr.strip()}")

    first_line = ls_proc.stdout.strip().splitlines()[0]
    remote_oid = first_line.split()[0]

    fetch_proc = _run_git(repo, ["fetch", "--no-tags", remote, ref], git_cmd=git_cmd)
    if fetch_proc.returncode != 0:
        raise RuntimeError(f"git fetch {ref} failed ({fetch_proc.returncode}): {fetch_proc.stderr.strip()}")

    read_oid = remote_oid
    exists_proc = _run_git(repo, ["cat-file", "-e", f"{remote_oid}^{{commit}}"])
    if exists_proc.returncode != 0:
        fh_proc = _run_git(repo, ["rev-parse", "FETCH_HEAD"])
        if fh_proc.returncode != 0:
            raise RuntimeError(f"Unable to resolve fetched claim commit: {fh_proc.stderr.strip()}")
        read_oid = fh_proc.stdout.strip()

    claim = _read_claim_commit(repo, read_oid)
    now_dt = _normalize_utc(now)
    if claim.get("released_at"):
        status = "released"
    else:
        expires_dt = parse_utc(str(claim["expires_at"]))
        status = "active" if now_dt < expires_dt else "expired"

    return {
        "status": status,
        "mission_id": mission_id,
        "topic_id": topic_id,
        "ref": ref,
        "commit": read_oid,
        "claim": claim,
    }


def acquire_claim(
    repo: Path,
    mission_id: str,
    topic_id: str,
    holder: str,
    *,
    ttl_seconds: int = 1800,
    remote: str = "origin",
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
    git_cmd: Optional[List[str]] = None,
    _after_inspect_hook: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Atomically claim, renew, or take over an expired/released task-claim lease ref."""
    ref = validate_claim_key(mission_id, topic_id)
    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    repo = Path(repo)

    cur = inspect_claim(repo, mission_id, topic_id, remote=remote, now=now, git_cmd=git_cmd)
    if _after_inspect_hook is not None:
        _after_inspect_hook()

    if cur["status"] == "active" and cur["claim"].get("holder") != holder:
        return {
            "acquired": False,
            "reason": "held_by_other",
            "mission_id": mission_id,
            "topic_id": topic_id,
            "current": cur,
        }

    now_dt = _normalize_utc(now)
    expires_dt = now_dt + timedelta(seconds=ttl_seconds)
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "mission_id": mission_id,
        "topic_id": topic_id,
        "holder": holder,
        "acquired_at": utc_now(now_dt),
        "expires_at": utc_now(expires_dt),
        "ttl_seconds": ttl_seconds,
        "run_id": run_id,
    }
    msg = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    ct_args = ["commit-tree", EMPTY_TREE]
    if cur["commit"]:
        ct_args.extend(["-p", cur["commit"]])
    ct_args.extend(["-m", msg])
    ct_proc = _run_git(repo, ct_args)
    if ct_proc.returncode != 0:
        raise RuntimeError(f"git commit-tree failed: {ct_proc.stderr.strip()}")
    new_commit = ct_proc.stdout.strip()

    # Strictly fast-forward push; never force-push claim refs.
    push_proc = _run_git(repo, ["push", remote, f"{new_commit}:{ref}"], git_cmd=git_cmd)
    if push_proc.returncode == 0:
        reason = "renewed" if cur["status"] == "active" else "claimed"
        return {
            "acquired": True,
            "reason": reason,
            "mission_id": mission_id,
            "topic_id": topic_id,
            "ref": ref,
            "commit": new_commit,
            "claim": payload,
        }

    stderr_lower = push_proc.stderr.lower()
    if any(marker in stderr_lower for marker in RACE_STDERR_MARKERS):
        latest = inspect_claim(repo, mission_id, topic_id, remote=remote, now=now, git_cmd=git_cmd)
        return {
            "acquired": False,
            "reason": "lost_race",
            "mission_id": mission_id,
            "topic_id": topic_id,
            "current": latest,
        }
    raise RuntimeError(f"git push failed unexpectedly ({push_proc.returncode}): {push_proc.stderr.strip()}")


def release_claim(
    repo: Path,
    mission_id: str,
    topic_id: str,
    holder: str,
    *,
    outcome: str = "completed",
    remote: str = "origin",
    now: Optional[datetime] = None,
    git_cmd: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Append a released tombstone commit onto the claim ref (never force-delete)."""
    ref = validate_claim_key(mission_id, topic_id)
    repo = Path(repo)
    cur = inspect_claim(repo, mission_id, topic_id, remote=remote, now=now, git_cmd=git_cmd)
    if cur["status"] == "unclaimed":
        return {"released": False, "reason": "unclaimed", "mission_id": mission_id, "topic_id": topic_id}
    if cur["status"] == "active" and cur["claim"].get("holder") != holder:
        return {"released": False, "reason": "held_by_other", "current": cur}

    now_dt = _normalize_utc(now)
    payload = dict(cur["claim"])
    payload["released_at"] = utc_now(now_dt)
    payload["expires_at"] = utc_now(now_dt)
    payload["release_outcome"] = outcome
    msg = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    ct_proc = _run_git(repo, ["commit-tree", EMPTY_TREE, "-p", cur["commit"], "-m", msg])
    if ct_proc.returncode != 0:
        raise RuntimeError(f"git commit-tree failed: {ct_proc.stderr.strip()}")
    new_commit = ct_proc.stdout.strip()
    push_proc = _run_git(repo, ["push", remote, f"{new_commit}:{ref}"], git_cmd=git_cmd)
    if push_proc.returncode != 0:
        raise RuntimeError(f"git push release failed: {push_proc.stderr.strip()}")
    return {
        "released": True,
        "mission_id": mission_id,
        "topic_id": topic_id,
        "commit": new_commit,
        "claim": payload,
    }


def list_claims(
    repo: Path,
    *,
    remote: str = "origin",
    now: Optional[datetime] = None,
    git_cmd: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """List all claim refs on remote with decoded status."""
    repo = Path(repo)
    ls_proc = _run_git(repo, ["ls-remote", remote, "refs/claims/*"], git_cmd=git_cmd)
    if ls_proc.returncode != 0:
        raise RuntimeError(f"git ls-remote failed ({ls_proc.returncode}): {ls_proc.stderr.strip()}")
    results: List[Dict[str, Any]] = []
    for line in ls_proc.stdout.splitlines():
        if not line.strip():
            continue
        _oid, ref = line.split("\t", 1)
        parts = ref.split("/")
        if len(parts) != 4:
            continue
        results.append(inspect_claim(repo, parts[2], parts[3], remote=remote, now=now, git_cmd=git_cmd))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Atomic git-ref task-claim leases")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect")
    p_inspect.add_argument("--repo", type=Path, default=Path("."))
    p_inspect.add_argument("--mission", required=True)
    p_inspect.add_argument("--topic", required=True)
    p_inspect.add_argument("--remote", default="origin")

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("--repo", type=Path, default=Path("."))
    p_claim.add_argument("--mission", required=True)
    p_claim.add_argument("--topic", required=True)
    p_claim.add_argument("--holder", required=True)
    p_claim.add_argument("--ttl", type=int, default=1800)
    p_claim.add_argument("--remote", default="origin")
    p_claim.add_argument("--run-id", default=None)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("--repo", type=Path, default=Path("."))
    p_rel.add_argument("--mission", required=True)
    p_rel.add_argument("--topic", required=True)
    p_rel.add_argument("--holder", required=True)
    p_rel.add_argument("--outcome", default="completed")
    p_rel.add_argument("--remote", default="origin")

    p_list = sub.add_parser("list")
    p_list.add_argument("--repo", type=Path, default=Path("."))
    p_list.add_argument("--remote", default="origin")

    args = parser.parse_args(argv)
    if args.cmd == "inspect":
        res = inspect_claim(args.repo, args.mission, args.topic, remote=args.remote)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "claim":
        res = acquire_claim(
            args.repo, args.mission, args.topic, args.holder,
            ttl_seconds=args.ttl, remote=args.remote, run_id=args.run_id,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["acquired"] else 1
    if args.cmd == "release":
        res = release_claim(
            args.repo, args.mission, args.topic, args.holder,
            outcome=args.outcome, remote=args.remote,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["released"] else 1
    if args.cmd == "list":
        res = list_claims(args.repo, remote=args.remote)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
