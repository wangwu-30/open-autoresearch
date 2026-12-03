"""L2 3-way writer/judge/evaluator separation, TOCTOU manifest freeze, and anti-auto-PR gate."""
from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.contracts import canonical_json, parse_utc, sha256_bytes

RAW_MODEL_ALIASES = frozenset(
    {
        "default",
        "auto",
        "sonnet",
        "opus",
        "haiku",
        "pro",
        "flash",
        "latest",
        "codex",
        "claude",
        "kimi",
        "glm",
        "minimax",
    }
)


def validate_resolved_model(model_id: str, vendor: str) -> None:
    """Reject empty or un-pinned raw model aliases (fail-closed routing)."""
    if not vendor or not str(vendor).strip():
        raise ValueError("Model vendor must be a non-empty concrete string")
    cleaned = str(model_id or "").strip()
    if not cleaned:
        raise ValueError("Resolved model ID must be non-empty")
    if cleaned.lower() in RAW_MODEL_ALIASES:
        raise ValueError(f"Raw model alias {model_id!r} is forbidden; provide exact resolved model ID")


def freeze_artifact_manifest(artifact_dir: Path) -> Dict[str, Any]:
    """Compute a deterministic SHA-256 manifest of all regular files in artifact_dir (rejecting symlinks)."""
    root = Path(artifact_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Artifact directory does not exist: {root}")

    files: Dict[str, Dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        cur_dir = Path(dirpath)
        for dname in dirnames:
            dpath = cur_dir / dname
            if stat.S_ISLNK(dpath.lstat().st_mode):
                raise ValueError(f"Symlink directory refused in artifact bundle: {dpath}")
        for fname in filenames:
            fpath = cur_dir / fname
            st = fpath.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlink file refused in artifact bundle: {fpath}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Non-regular file refused in artifact bundle: {fpath}")
            rel = fpath.relative_to(root).as_posix()
            raw = fpath.read_bytes()
            files[rel] = {
                "sha256": sha256_bytes(raw),
                "size": len(raw),
            }

    manifest_rows = [{"path": p, **files[p]} for p in sorted(files)]
    manifest_sha256 = sha256_bytes(canonical_json(manifest_rows).encode("utf-8"))
    return {
        "manifest_sha256": manifest_sha256,
        "files": files,
    }


def verify_manifest_unchanged(artifact_dir: Path, expected_manifest: Dict[str, Any]) -> None:
    """Fail closed with TOCTOU_DRIFT if any byte in artifact_dir changed during verification."""
    current = freeze_artifact_manifest(artifact_dir)
    if current["manifest_sha256"] != expected_manifest.get("manifest_sha256"):
        raise RuntimeError(
            f"TOCTOU_DRIFT: artifact manifest changed from {expected_manifest.get('manifest_sha256')} "
            f"to {current['manifest_sha256']}"
        )


def validate_judge_separation(
    writer_actor: str,
    writer_vendor: str,
    judge_actor: str,
    judge_vendor: str,
    judge_model: str,
    *,
    allow_same_actor_cross_vendor: bool = False,
) -> None:
    """Enforce writer != judge and distinct model vendors with resolved model IDs."""
    validate_resolved_model(judge_model, judge_vendor)
    if str(writer_vendor).strip().lower() == str(judge_vendor).strip().lower():
        raise ValueError(
            f"Cross-vendor judge required: writer_vendor ({writer_vendor}) == judge_vendor ({judge_vendor})"
        )
    if not allow_same_actor_cross_vendor and str(writer_actor).strip() == str(judge_actor).strip():
        raise ValueError(
            f"Independent contributor verification required: writer_actor ({writer_actor}) == judge_actor ({judge_actor})"
        )


def check_pr_publish_eligibility(
    candidate_fact: Dict[str, Any],
    verification_facts: List[Dict[str, Any]],
    requester_github: str,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Verify independent pass + owner first-right-of-refusal window; NEVER opens PRs automatically."""
    data = candidate_fact.get("data", {})
    candidate_id = data.get("candidate_id")
    artifact_sha256 = data.get("artifact_sha256")
    owner_github = data.get("owner_github")
    exclusive_until_str = data.get("owner_exclusive_until")

    matching_passes = [
        vf
        for vf in verification_facts
        if vf.get("type") == "verification_recorded"
        and vf.get("data", {}).get("candidate_id") == candidate_id
        and vf.get("data", {}).get("artifact_sha256") == artifact_sha256
        and vf.get("data", {}).get("verdict") == "passed"
    ]

    if not matching_passes:
        return {
            "eligible": False,
            "reason": "no_matching_passed_verification",
            "manual_review_required": True,
            "owner_github": owner_github,
            "owner_exclusive_until": exclusive_until_str,
        }

    now_dt = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    if owner_github and requester_github != owner_github and exclusive_until_str:
        exclusive_dt = parse_utc(str(exclusive_until_str))
        if now_dt < exclusive_dt:
            return {
                "eligible": False,
                "reason": "owner_exclusive_window_active",
                "manual_review_required": True,
                "owner_github": owner_github,
                "owner_exclusive_until": exclusive_until_str,
            }

    return {
        "eligible": True,
        "reason": "verified_and_authorized_for_manual_pr",
        "manual_review_required": True,
        "owner_github": owner_github,
        "owner_exclusive_until": exclusive_until_str,
        "verification_ids": [vf["id"] for vf in matching_passes],
    }
