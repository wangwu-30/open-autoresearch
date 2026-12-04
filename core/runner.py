"""L3 zero-daemon Pull Worker orchestrator (mission-agnostic loop)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from adapters.cli_adapter import run_adapter
from core.budget import BudgetGuard, BudgetPolicy, extract_authoritative_usage
from core.contracts import make_fact, sha256_bytes, utc_now
from core.facts import append_fact_to_stream, load_registry
from core.lease import acquire_claim, release_claim
from core.snapshot import read_committed_snapshot
from core.verify_gate import (
    check_pr_publish_eligibility,
    freeze_artifact_manifest,
    validate_judge_separation,
    validate_resolved_model,
    verify_manifest_unchanged,
)
from core.views import collect_committed_facts, write_or_check_views


def load_mission_pack(repo: Path, mission_id: str, ref: str = "HEAD") -> Dict[str, Any]:
    """Load mission configuration, instructions, and frozen evaluator hash from committed Git snapshot."""
    repo = Path(repo)
    prefix = f"missions/{mission_id}"
    snap = read_committed_snapshot(repo, ref=ref, prefix=prefix, include_bytes=True)
    cfg_path = f"{prefix}/mission.json"
    doc_path = f"{prefix}/MISSION.md"
    if cfg_path not in snap["files"]:
        raise FileNotFoundError(f"Mission config not committed at {cfg_path} ({ref})")
    if doc_path not in snap["files"]:
        raise FileNotFoundError(f"Mission guide not committed at {doc_path} ({ref})")

    mission_cfg = json.loads(snap["files"][cfg_path]["bytes"].decode("utf-8"))
    mission_doc = snap["files"][doc_path]["bytes"].decode("utf-8")
    eval_rel = str(mission_cfg["evaluator"])
    eval_repo_path = f"{prefix}/{eval_rel}"
    if eval_repo_path not in snap["files"]:
        raise FileNotFoundError(f"Frozen evaluator not committed at {eval_repo_path} ({ref})")

    return {
        "mission_id": mission_id,
        "commit_sha": snap["commit_sha"],
        "config": mission_cfg,
        "mission_md": mission_doc,
        "evaluator_rel": eval_repo_path,
        "evaluator_sha256": snap["files"][eval_repo_path]["sha256"],
        "snapshot_bundle_sha256": snap["bundle_sha256"],
    }


def list_committed_missions(repo: Path, ref: str = "HEAD") -> List[Dict[str, Any]]:
    """List all committed Mission Packs in the repository."""
    snap = read_committed_snapshot(repo, ref=ref, prefix="missions/", include_bytes=True)
    missions: List[Dict[str, Any]] = []
    for path, item in sorted(snap["files"].items()):
        if path.endswith("/mission.json") and path.count("/") == 2:
            missions.append(json.loads(item["bytes"].decode("utf-8")))
    return missions


def run_frozen_evaluator(
    repo: Path,
    mission_pack: Dict[str, Any],
    artifact_dir: Path,
    *,
    python_exe: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify committed evaluator integrity on disk and execute it against artifact_dir."""
    eval_file = Path(repo) / mission_pack["evaluator_rel"]
    if not eval_file.exists():
        raise FileNotFoundError(f"Missing evaluator on disk: {eval_file}")
    disk_sha = sha256_bytes(eval_file.read_bytes())
    if disk_sha != mission_pack["evaluator_sha256"]:
        raise RuntimeError(
            f"Frozen evaluator modified locally (disk {disk_sha} != committed {mission_pack['evaluator_sha256']})"
        )

    py = python_exe or sys.executable
    eval_env = os.environ.copy()
    eval_env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [py, "-B", str(eval_file), "--artifact-dir", str(artifact_dir)],
        cwd=str(Path(repo)),
        env=eval_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if not proc.stdout.strip():
        return {
            "passed": False,
            "exit_code": proc.returncode,
            "error": proc.stderr.strip() or "Evaluator produced empty output",
        }
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError:
        out = {"passed": False, "raw_stdout": proc.stdout.strip(), "raw_stderr": proc.stderr.strip()}
    out["evaluator_exit_code"] = proc.returncode
    out["evaluator_sha256"] = disk_sha
    return out


def _dead_ends_digest(facts: List[Dict[str, Any]], mission_id: str) -> str:
    rows = [
        f for f in facts
        if f.get("type") == "dead_end_recorded" and f.get("data", {}).get("mission_id") == mission_id
    ]
    if not rows:
        return "None recorded yet."
    lines = []
    for f in rows[-20:]:
        d = f.get("data", {})
        lines.append(f"- [{d.get('topic_id')}] {d.get('hypothesis')}: {d.get('reason')} (revisit: {d.get('revisit_conditions')})")
    return "\n".join(lines)


def _resolve_actor_and_stream(
    repo: Path,
    github_handle: str,
    actor_name: Optional[str] = None,
) -> Tuple[str, str]:
    """Resolve actor name and its registered stream branch from definitions/actors.json."""
    actors, _scopes = load_registry(repo, "HEAD")
    resolved_actor = actor_name or f"contributor:{github_handle}"
    cfg = actors.get(resolved_actor, {})
    stream_branch = cfg.get("stream") or f"streams/{github_handle}"
    return resolved_actor, str(stream_branch)


def run_once(
    *,
    repo: Path,
    mission_id: str,
    topic_id: str,
    github_handle: str,
    driver: str,
    vendor: str,
    resolved_model: str,
    worker_id: Optional[str] = None,
    actor_name: Optional[str] = None,
    budget_policy: Optional[BudgetPolicy] = None,
    remote: Optional[str] = "origin",
    quota_snapshot: Optional[Dict[str, Any]] = None,
    ttl_seconds: int = 1800,
    executable: Optional[str] = None,
    mock_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Execute one zero-daemon Pull Worker tick: admit -> claim -> explore -> evaluate -> stream fact -> release."""
    repo = Path(repo)
    validate_resolved_model(resolved_model, vendor)

    mission_pack = load_mission_pack(repo, mission_id)
    mission_cfg = mission_pack["config"]
    policy = budget_policy or BudgetPolicy.from_dict(mission_cfg.get("default_budget"))
    actor, stream_branch = _resolve_actor_and_stream(repo, github_handle, actor_name)
    lease_holder = worker_id or github_handle
    run_id = f"run-{uuid.uuid4().hex[:12]}"

    local_root = repo / ".local"
    guard = BudgetGuard(policy, local_root / "budget-ledger.jsonl")

    admitted, deny_reason = guard.check_admission(quota_snapshot=quota_snapshot, now=now)
    if not admitted:
        return {
            "status": "budget_blocked",
            "reason": deny_reason,
            "run_id": run_id,
            "mission_id": mission_id,
            "topic_id": topic_id,
        }

    if remote:
        claim_res = acquire_claim(
            repo, mission_id, topic_id, lease_holder,
            ttl_seconds=ttl_seconds, remote=remote, run_id=run_id, now=now,
        )
        if not claim_res["acquired"]:
            return {
                "status": "claim_rejected",
                "reason": claim_res["reason"],
                "run_id": run_id,
                "mission_id": mission_id,
                "topic_id": topic_id,
                "claim": claim_res,
            }
        lease_commit = claim_res["commit"]
    else:
        lease_commit = "local-no-remote"

    guard.record_admission(run_id, mission_id, topic_id, now=now)

    all_facts = collect_committed_facts(repo)
    dead_digest = _dead_ends_digest(all_facts, mission_id)

    run_dir = local_root / "runs" / run_id
    workspace = run_dir / "workspace"
    artifact_dir = run_dir / "artifact"
    workspace.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)

    total_tokens = 0
    total_usd = 0.0
    final_result: Dict[str, Any] = {}
    release_outcome = "aborted"

    try:
        max_attempts = max(1, policy.inner_max_fix_attempts)
        last_feedback = ""

        for attempt in range(1, max_attempts + 1):
            prompt = (
                f"# Mission: {mission_id} (Topic: {topic_id})\n\n"
                f"{mission_pack['mission_md']}\n\n"
                f"## Known Dead Ends\n{dead_digest}\n\n"
                f"## Artifact Directory\nWrite deliverables to: {artifact_dir}\n"
            )
            if last_feedback:
                prompt += f"\n## Previous Evaluator Feedback (Attempt {attempt - 1})\n{last_feedback}\n"

            ares = run_adapter(
                driver=driver,
                vendor=vendor,
                resolved_model=resolved_model,
                role="explore",
                workspace=workspace,
                artifact_dir=artifact_dir,
                prompt=prompt,
                executable=executable,
                mock_handler=mock_handler,
                context={
                    "mission_id": mission_id,
                    "topic_id": topic_id,
                    "attempt": attempt,
                    "github_handle": github_handle,
                    "run_id": run_id,
                },
            )

            parsed_usage = extract_authoritative_usage(ares.usage)
            if parsed_usage["tokens_total"] is not None:
                total_tokens += parsed_usage["tokens_total"]
            if parsed_usage["usd"] is not None:
                total_usd += parsed_usage["usd"]

            budget_ok, stop_reason = guard.record_turn(
                run_id,
                ares.usage,
                blocker_fingerprint=ares.blocker_fingerprint,
                status=ares.status,
                is_fix_attempt=(attempt > 1),
                now=now,
            )

            if ares.outcome_kind == "dead_end":
                de_fact = make_fact(
                    actor=actor,
                    kind="observation",
                    fact_type="dead_end_recorded",
                    scope=mission_cfg["scope"],
                    summary=f"[{mission_id}/{topic_id}] Falsified hypothesis: {ares.summary}",
                    subject=f"{mission_id}/{topic_id}",
                    run_id=run_id,
                    timestamp=utc_now(now),
                    data={
                        "mission_id": mission_id,
                        "topic_id": topic_id,
                        "owner_github": github_handle,
                        "worker_id": lease_holder,
                        "hypothesis": str(ares.payload.get("hypothesis") or topic_id),
                        "reason": str(ares.payload.get("reason") or ares.summary),
                        "revisit_conditions": str(ares.payload.get("revisit_conditions") or "New upstream evidence"),
                        "tokens_used": total_tokens,
                    },
                )
                stream_res = append_fact_to_stream(repo, stream_branch, de_fact, remote=remote)
                guard.record_run_outcome(run_id, "completed", now=now)
                release_outcome = "dead_end"
                final_result = {
                    "status": "dead_end_recorded",
                    "run_id": run_id,
                    "fact": de_fact,
                    "stream": stream_res,
                    "tokens_used": total_tokens,
                }
                break

            if ares.status == "completed" and ares.outcome_kind == "candidate":
                manifest = freeze_artifact_manifest(artifact_dir)
                eval_out = run_frozen_evaluator(repo, mission_pack, artifact_dir)
                verify_manifest_unchanged(artifact_dir, manifest)

                if eval_out.get("passed"):
                    candidate_id = f"cand-{uuid.uuid4().hex[:12]}"
                    now_dt = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
                    excl_hours = int(mission_cfg.get("owner_exclusive_hours", 72))
                    excl_until = utc_now(now_dt + timedelta(hours=excl_hours))

                    cand_data: Dict[str, Any] = {
                        "mission_id": mission_id,
                        "topic_id": topic_id,
                        "candidate_id": candidate_id,
                        "owner_github": github_handle,
                        "worker_id": lease_holder,
                        "owner_exclusive_until": excl_until,
                        "artifact_dir": str(artifact_dir),
                        "artifact_sha256": manifest["manifest_sha256"],
                        "vendor": vendor,
                        "resolved_model": resolved_model,
                        "isolation_tier": ares.isolation_tier,
                        "evaluator_sha256": eval_out["evaluator_sha256"],
                        "evaluator_passed": True,
                        "tokens_used": total_tokens,
                        "lease_commit": lease_commit,
                    }
                    for opt_k in ("metric_name", "baseline_score", "candidate_score", "improvement_ratio", "holdout_passed"):
                        if opt_k in eval_out:
                            cand_data[opt_k] = eval_out[opt_k]

                    cand_fact = make_fact(
                        actor=actor,
                        kind="observation",
                        fact_type="candidate_produced",
                        scope=mission_cfg["scope"],
                        summary=f"[{mission_id}/{topic_id}] Produced evaluator-passing candidate {candidate_id}",
                        subject=candidate_id,
                        run_id=run_id,
                        timestamp=utc_now(now_dt),
                        evidence=[
                            {
                                "sha256": manifest["manifest_sha256"],
                                "size": sum(v["size"] for v in manifest["files"].values()),
                                "media_type": "application/vnd.open-autoresearch.artifact-manifest+json",
                                "label": "frozen-candidate-bundle",
                            }
                        ],
                        data=cand_data,
                    )
                    stream_res = append_fact_to_stream(repo, stream_branch, cand_fact, remote=remote)
                    guard.record_run_outcome(run_id, "completed", now=now)
                    release_outcome = "candidate_produced"
                    final_result = {
                        "status": "candidate_produced",
                        "run_id": run_id,
                        "candidate_id": candidate_id,
                        "artifact_dir": str(artifact_dir),
                        "artifact_sha256": manifest["manifest_sha256"],
                        "evaluator": eval_out,
                        "fact": cand_fact,
                        "stream": stream_res,
                        "tokens_used": total_tokens,
                    }
                    break

                last_feedback = json.dumps(eval_out, ensure_ascii=False)

            if not budget_ok:
                stop_fact = make_fact(
                    actor=actor,
                    kind="observation",
                    fact_type="budget_stopped",
                    scope=mission_cfg["scope"],
                    summary=f"[{mission_id}/{topic_id}] Stopped by budget guard ({stop_reason})",
                    subject=f"{mission_id}/{topic_id}",
                    run_id=run_id,
                    timestamp=utc_now(now),
                    data={
                        "mission_id": mission_id,
                        "topic_id": topic_id,
                        "owner_github": github_handle,
                        "worker_id": lease_holder,
                        "stop_reason": stop_reason,
                        "tokens_used": total_tokens,
                        "usd_used": round(total_usd, 6),
                    },
                )
                stream_res = append_fact_to_stream(repo, stream_branch, stop_fact, remote=remote)
                guard.record_run_outcome(run_id, "abnormal", now=now)
                release_outcome = f"budget_stopped:{stop_reason}"
                final_result = {
                    "status": "budget_stopped",
                    "reason": stop_reason,
                    "run_id": run_id,
                    "fact": stop_fact,
                    "stream": stream_res,
                    "tokens_used": total_tokens,
                }
                break
        else:
            guard.record_run_outcome(run_id, "abnormal", now=now)
            release_outcome = "exhausted_attempts"
            final_result = {
                "status": "failed",
                "reason": "exhausted_attempts",
                "run_id": run_id,
                "tokens_used": total_tokens,
            }
    finally:
        if remote:
            release_claim(repo, mission_id, topic_id, lease_holder, outcome=release_outcome, remote=remote, now=now)

    return final_result


def verify_candidate(
    *,
    repo: Path,
    candidate_id: str,
    verifier_github: str,
    driver: str,
    verifier_vendor: str,
    verifier_model: str,
    worker_id: Optional[str] = None,
    actor_name: Optional[str] = None,
    artifact_dir: Optional[Path] = None,
    remote: Optional[str] = "origin",
    allow_same_actor_cross_vendor: bool = False,
    executable: Optional[str] = None,
    mock_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Run independent cross-vendor verification against a frozen candidate artifact."""
    repo = Path(repo)
    facts = collect_committed_facts(repo)
    cand_fact = next(
        (f for f in facts if f.get("type") == "candidate_produced" and f.get("data", {}).get("candidate_id") == candidate_id),
        None,
    )
    if cand_fact is None:
        raise KeyError(f"Candidate not found in committed facts: {candidate_id}")

    cdata = cand_fact["data"]
    author_actor = cand_fact["actor"]
    author_github = cdata["owner_github"]
    author_vendor = cdata["vendor"]
    verifier_actor, verifier_stream = _resolve_actor_and_stream(repo, verifier_github, actor_name)
    verifier_worker = worker_id or verifier_github

    validate_judge_separation(
        author_actor,
        author_vendor,
        verifier_actor,
        verifier_vendor,
        verifier_model,
        allow_same_actor_cross_vendor=allow_same_actor_cross_vendor,
    )

    resolved_art_dir = Path(artifact_dir or cdata["artifact_dir"])
    manifest = freeze_artifact_manifest(resolved_art_dir)
    if manifest["manifest_sha256"] != cdata["artifact_sha256"]:
        raise RuntimeError(
            f"Candidate artifact SHA-256 mismatch: expected {cdata['artifact_sha256']}, got {manifest['manifest_sha256']}"
        )

    mission_pack = load_mission_pack(repo, cdata["mission_id"])
    eval_out = run_frozen_evaluator(repo, mission_pack, resolved_art_dir)

    run_id = f"verify-{uuid.uuid4().hex[:12]}"
    verify_ws = repo / ".local" / "runs" / run_id / "workspace"
    verify_ws.mkdir(parents=True, exist_ok=True)
    prompt = (
        f"Independently verify candidate {candidate_id} for mission {cdata['mission_id']}.\n"
        f"Frozen artifact sha256: {manifest['manifest_sha256']}\n"
        f"Evaluator output: {json.dumps(eval_out, ensure_ascii=False)}\n"
    )
    ares = run_adapter(
        driver=driver,
        vendor=verifier_vendor,
        resolved_model=verifier_model,
        role="verify",
        workspace=verify_ws,
        artifact_dir=resolved_art_dir,
        prompt=prompt,
        executable=executable,
        mock_handler=mock_handler,
        context={"candidate_id": candidate_id, "evaluator": eval_out},
    )

    # Confirm artifact was not tampered with during verification.
    verify_manifest_unchanged(resolved_art_dir, manifest)

    parsed_usage = extract_authoritative_usage(ares.usage)
    tokens_used = parsed_usage["tokens_total"] or 0

    judge_passed = bool(eval_out.get("passed")) and ares.status == "completed" and bool(ares.payload.get("verdict", "passed") == "passed")
    verdict = "passed" if judge_passed else "rejected"

    v_fact = make_fact(
        actor=verifier_actor,
        kind="observation",
        fact_type="verification_recorded",
        scope=mission_pack["config"]["scope"],
        summary=f"[{cdata['mission_id']}] Independent verification {verdict} for {candidate_id}",
        subject=candidate_id,
        basis=[cand_fact["id"]],
        run_id=run_id,
        timestamp=utc_now(now),
        data={
            "mission_id": cdata["mission_id"],
            "topic_id": cdata["topic_id"],
            "candidate_id": candidate_id,
            "artifact_sha256": manifest["manifest_sha256"],
            "verdict": verdict,
            "author_github": author_github,
            "verifier_github": verifier_github,
            "worker_id": verifier_worker,
            "author_vendor": author_vendor,
            "verifier_vendor": verifier_vendor,
            "verifier_model": verifier_model,
            "isolation_tier": ares.isolation_tier,
            "evaluator_passed": bool(eval_out.get("passed")),
            "tokens_used": tokens_used,
            "notes": ares.summary,
        },
    )
    stream_res = append_fact_to_stream(repo, verifier_stream, v_fact, remote=remote)
    return {
        "status": verdict,
        "candidate_id": candidate_id,
        "fact": v_fact,
        "stream": stream_res,
        "evaluator": eval_out,
    }


def prepare_pr_bundle(
    *,
    repo: Path,
    candidate_id: str,
    requester_github: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Verify PR readiness & owner window and build human-review checklist (NEVER submits upstream PRs)."""
    repo = Path(repo)
    facts = collect_committed_facts(repo)
    cand_fact = next(
        (f for f in facts if f.get("type") == "candidate_produced" and f.get("data", {}).get("candidate_id") == candidate_id),
        None,
    )
    if cand_fact is None:
        raise KeyError(f"Candidate not found: {candidate_id}")

    v_facts = [f for f in facts if f.get("type") == "verification_recorded"]
    gate = check_pr_publish_eligibility(cand_fact, v_facts, requester_github, now=now)
    cdata = cand_fact["data"]

    verifiers = sorted(
        {
            vf["data"]["verifier_github"]
            for vf in v_facts
            if vf.get("data", {}).get("candidate_id") == candidate_id and vf.get("data", {}).get("verdict") == "passed"
        }
    )

    return {
        **gate,
        "candidate_id": candidate_id,
        "mission_id": cdata["mission_id"],
        "topic_id": cdata["topic_id"],
        "artifact_sha256": cdata["artifact_sha256"],
        "artifact_dir": cdata.get("artifact_dir"),
        "explorers": [cdata["owner_github"]],
        "verifiers": verifiers,
        "human_checklist": [
            "Review every modified line of the candidate patch personally.",
            "Confirm baseline reproduction failed and post-fix tests passed on target codebase.",
            "Confirm no duplicate upstream open/closed PR exists with the same root cause.",
            "Submit the PR manually under your own GitHub account, then run `bin/autoresearch link-pr --confirm-human-reviewed ...`.",
        ],
    }


def link_upstream_pr(
    *,
    repo: Path,
    mission_id: str,
    upstream_repo: str,
    pr_number: int,
    pr_url: str,
    pr_title: str,
    pr_author: str,
    confirm_human_reviewed: bool,
    pr_state: str = "open",
    candidate_id: Optional[str] = None,
    explorers: Optional[List[str]] = None,
    verifiers: Optional[List[str]] = None,
    remote: Optional[str] = "origin",
    now: Optional[datetime] = None,
    render_views_after: bool = False,
) -> Dict[str, Any]:
    """Record a manually reviewed & submitted upstream PR into the contributor's fact stream."""
    if not confirm_human_reviewed:
        raise PermissionError("Refusing link-pr without explicit --confirm-human-reviewed attestation")
    if pr_state not in ("open", "merged", "closed"):
        raise ValueError(f"Invalid pr_state: {pr_state!r}")

    repo = Path(repo)
    mission_pack = load_mission_pack(repo, mission_id)
    facts = collect_committed_facts(repo)

    resolved_explorers = list(explorers or [])
    resolved_verifiers = list(verifiers or [])
    basis: List[str] = []

    if candidate_id:
        cand_fact = next(
            (f for f in facts if f.get("type") == "candidate_produced" and f.get("data", {}).get("candidate_id") == candidate_id),
            None,
        )
        if cand_fact is None:
            raise KeyError(f"Candidate not found: {candidate_id}")
        v_facts = [f for f in facts if f.get("type") == "verification_recorded"]
        gate = check_pr_publish_eligibility(cand_fact, v_facts, pr_author, now=now)
        if not gate["eligible"]:
            raise PermissionError(f"Candidate {candidate_id} not eligible for PR link by {pr_author}: {gate['reason']}")
        basis.append(cand_fact["id"])
        basis.extend(gate.get("verification_ids", []))
        if not resolved_explorers:
            resolved_explorers = [cand_fact["data"]["owner_github"]]
        if not resolved_verifiers:
            resolved_verifiers = sorted(
                {
                    vf["data"]["verifier_github"]
                    for vf in v_facts
                    if vf.get("data", {}).get("candidate_id") == candidate_id and vf.get("data", {}).get("verdict") == "passed"
                }
            )

    if not resolved_explorers:
        resolved_explorers = [pr_author]

    fact = make_fact(
        actor=f"contributor:{pr_author}",
        kind="observation",
        fact_type="upstream_pr_linked",
        scope=mission_pack["config"]["scope"],
        summary=f"Linked upstream PR {upstream_repo}#{pr_number} ({pr_state}) by @{pr_author}",
        subject=f"{upstream_repo}#{pr_number}",
        basis=basis or None,
        timestamp=utc_now(now),
        data={
            "mission_id": mission_id,
            "repo": upstream_repo,
            "pr_number": int(pr_number),
            "pr_url": pr_url,
            "pr_title": pr_title,
            "pr_state": pr_state,
            "pr_author": pr_author,
            "explorers": resolved_explorers,
            "verifiers": resolved_verifiers,
            "candidate_id": candidate_id,
            "human_reviewed": True,
        },
    )
    stream_res = append_fact_to_stream(repo, f"streams/{pr_author}", fact, remote=remote)
    if render_views_after:
        write_or_check_views(repo, check=False)
    return {
        "status": "linked",
        "fact": fact,
        "stream": stream_res,
    }
