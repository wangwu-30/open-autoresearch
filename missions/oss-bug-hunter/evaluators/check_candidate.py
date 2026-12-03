#!/usr/bin/env python3
"""Frozen deterministic evaluator for oss-bug-hunter candidate bundles."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

FORBIDDEN_PATCH_PREFIXES = (
    "AGENTS.md",
    "memory/",
    ".local/",
    "missions/",
    "core/",
    ".github/",
)
DIFF_PATH_RE = re.compile(r"^(?:\+\+\+|---) [ab]/(.+)$", re.MULTILINE)


def evaluate_bundle(artifact_dir: Path) -> Dict[str, Any]:
    artifact_dir = Path(artifact_dir)
    errors: List[str] = []
    checks: List[Dict[str, Any]] = []

    cand_file = artifact_dir / "candidate.json"
    patch_file = artifact_dir / "fix.patch"
    base_log = artifact_dir / "baseline.log"
    after_log = artifact_dir / "after.log"

    for req_file in (cand_file, patch_file, base_log, after_log):
        if not req_file.is_file():
            errors.append(f"Missing required artifact file: {req_file.name}")

    if errors:
        return {"passed": False, "checks": checks, "errors": errors}

    try:
        cand = json.loads(cand_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"passed": False, "checks": checks, "errors": [f"Invalid candidate.json: {exc}"]}

    patch_bytes = patch_file.read_bytes()
    patch_text = patch_bytes.decode("utf-8", errors="replace")
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()

    if not patch_text.strip():
        errors.append("fix.patch must not be empty")
    checks.append({"name": "non_empty_patch", "ok": bool(patch_text.strip())})

    expected_sha = cand.get("patch_sha256")
    sha_ok = expected_sha == patch_sha
    if not sha_ok:
        errors.append(f"patch_sha256 mismatch: candidate.json={expected_sha!r} actual={patch_sha}")
    checks.append({"name": "patch_sha256_match", "ok": sha_ok})

    touched_paths = [m.group(1).strip() for m in DIFF_PATH_RE.finditer(patch_text) if m.group(1).strip() != "/dev/null"]
    forbidden_hits = [p for p in touched_paths if any(p.startswith(pref) for pref in FORBIDDEN_PATCH_PREFIXES)]
    if not touched_paths:
        errors.append("fix.patch must contain at least one diff header (--- a/... / +++ b/...)")
    if forbidden_hits:
        errors.append(f"fix.patch touches forbidden control/meta paths: {forbidden_hits}")
    checks.append({"name": "clean_patch_paths", "ok": bool(touched_paths) and not forbidden_hits, "paths": sorted(set(touched_paths))})

    base_rc = cand.get("baseline_exit_code")
    after_rc = cand.get("after_exit_code")
    repro_ok = isinstance(base_rc, int) and not isinstance(base_rc, bool) and base_rc != 0 and after_rc == 0
    if not repro_ok:
        errors.append(f"Expected baseline_exit_code != 0 and after_exit_code == 0, got base={base_rc!r}, after={after_rc!r}")
    if not base_log.read_text(encoding="utf-8", errors="replace").strip():
        errors.append("baseline.log must not be empty")
        repro_ok = False
    if not after_log.read_text(encoding="utf-8", errors="replace").strip():
        errors.append("after.log must not be empty")
        repro_ok = False
    checks.append({"name": "baseline_fail_after_pass", "ok": repro_ok})

    dedup = cand.get("dedup")
    dedup_ok = (
        isinstance(dedup, dict)
        and bool(str(dedup.get("checked_at_utc", "")).strip())
        and isinstance(dedup.get("searched_queries"), list)
        and len(dedup["searched_queries"]) > 0
    )
    if not dedup_ok:
        errors.append("candidate.json must include dedup.checked_at_utc and non-empty dedup.searched_queries")
    checks.append({"name": "dedup_recorded", "ok": dedup_ok})

    return {
        "passed": len(errors) == 0,
        "checks": checks,
        "errors": errors,
        "patch_sha256": patch_sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate oss-bug-hunter candidate bundle")
    parser.add_argument("--artifact-dir", type=Path, required=True)
    args = parser.parse_args()

    result = evaluate_bundle(args.artifact_dir)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
