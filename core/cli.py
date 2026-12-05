"""L3 unified CLI entrypoint for open-autoresearch."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.budget import BudgetPolicy
from core.facts import check_diff, validate_files
from core.graph import GraphController, graph_control, graph_recover, graph_status
from core.lease import acquire_claim, inspect_claim, list_claims, release_claim
from core.runner import link_upstream_pr, list_committed_missions, prepare_pr_bundle, run_once, verify_candidate
from core.views import write_or_check_views


def _load_profile(repo: Path) -> Dict[str, Any]:
    prof = repo / ".local" / "profile.json"
    if not prof.exists():
        return {}
    return json.loads(prof.read_text(encoding="utf-8"))


def _cmd_init_profile(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    example = repo / "examples" / "local-profile.example.json"
    target = repo / ".local" / "profile.json"
    if target.exists() and not args.force:
        print(f"Profile already exists at {target} (use --force to overwrite)")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(example, target)
    print(f"Initialized local profile at {target}")
    return 0


def _default_worker_id(
    github_handle: str,
    profile: Dict[str, Any],
    cli_worker_id: Optional[str] = None,
) -> str:
    if cli_worker_id:
        return cli_worker_id
    if profile.get("worker_id"):
        return str(profile["worker_id"])
    raw_host = socket.gethostname().split(".", 1)[0]
    safe_host = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_host).strip("-") or "host"
    return f"{github_handle}@{safe_host}"


def _cmd_doctor(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    profile = _load_profile(repo)
    gh_handle = profile.get("github_handle")
    checks: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "git": shutil.which("git") is not None,
        "node": shutil.which("node") or shutil.which("/opt/homebrew/bin/node"),
        "profile_exists": (repo / ".local" / "profile.json").exists(),
        "github_handle": gh_handle,
        "effective_worker_id": _default_worker_id(str(gh_handle), profile) if gh_handle else None,
        "missions": [m["id"] for m in list_committed_missions(repo)],
    }
    git_clean = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    checks["git_dirty_paths"] = [line for line in git_clean.stdout.splitlines() if line.strip()]
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="autoresearch", description="open-autoresearch Pull Worker CLI")
    parser.add_argument("--repo", type=Path, default=Path("."))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-profile", help="Create .local/profile.json from example")
    p_init.add_argument("--force", action="store_true")

    sub.add_parser("doctor", help="Inspect local environment, profile, and missions")
    sub.add_parser("missions", help="List committed Mission Packs")

    p_claim = sub.add_parser("claim", help="Acquire atomic Git-ref lease")
    p_claim.add_argument("--mission", required=True)
    p_claim.add_argument("--topic", required=True)
    p_claim.add_argument("--holder", default=None)
    p_claim.add_argument("--worker-id", default=None)
    p_claim.add_argument("--ttl", type=int, default=1800)
    p_claim.add_argument("--remote", default="origin")

    p_iclaim = sub.add_parser("inspect-claim", help="Inspect atomic Git-ref lease")
    p_iclaim.add_argument("--mission", required=True)
    p_iclaim.add_argument("--topic", required=True)
    p_iclaim.add_argument("--remote", default="origin")

    p_rclaim = sub.add_parser("release-claim", help="Release atomic Git-ref lease")
    p_rclaim.add_argument("--mission", required=True)
    p_rclaim.add_argument("--topic", required=True)
    p_rclaim.add_argument("--holder", default=None)
    p_rclaim.add_argument("--worker-id", default=None)
    p_rclaim.add_argument("--outcome", default="completed")
    p_rclaim.add_argument("--remote", default="origin")

    p_lclaims = sub.add_parser("list-claims", help="List remote claim leases")
    p_lclaims.add_argument("--remote", default="origin")

    p_run = sub.add_parser("run", help="Run one bounded Pull Worker exploration tick")
    p_run.add_argument("--mission", required=True)
    p_run.add_argument("--topic", required=True)
    p_run.add_argument("--holder", default=None)
    p_run.add_argument("--worker-id", default=None)
    p_run.add_argument("--actor", default=None)
    p_run.add_argument("--driver", default=None)
    p_run.add_argument("--vendor", default=None)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--remote", default="origin")
    p_run.add_argument("--no-remote", action="store_true")
    p_run.add_argument("--ttl", type=int, default=1800)

    p_ver = sub.add_parser("verify", help="Run cross-vendor independent verification")
    p_ver.add_argument("--candidate-id", required=True)
    p_ver.add_argument("--verifier", default=None)
    p_ver.add_argument("--worker-id", default=None)
    p_ver.add_argument("--actor", default=None)
    p_ver.add_argument("--driver", default=None)
    p_ver.add_argument("--vendor", default=None)
    p_ver.add_argument("--model", default=None)
    p_ver.add_argument("--artifact-dir", type=Path, default=None)
    p_ver.add_argument("--remote", default="origin")
    p_ver.add_argument("--no-remote", action="store_true")
    p_ver.add_argument("--allow-same-actor-cross-vendor", action="store_true")

    p_prep = sub.add_parser("prepare-pr", help="Check PR eligibility and print manual review bundle")
    p_prep.add_argument("--candidate-id", required=True)
    p_prep.add_argument("--requester", default=None)

    p_link = sub.add_parser("link-pr", help="Record manually reviewed and opened upstream PR")
    p_link.add_argument("--mission", required=True)
    p_link.add_argument("--upstream-repo", required=True)
    p_link.add_argument("--pr-number", type=int, required=True)
    p_link.add_argument("--pr-url", required=True)
    p_link.add_argument("--pr-title", required=True)
    p_link.add_argument("--pr-author", default=None)
    p_link.add_argument("--pr-state", default="open")
    p_link.add_argument("--candidate-id", default=None)
    p_link.add_argument("--confirm-human-reviewed", action="store_true")
    p_link.add_argument("--remote", default="origin")
    p_link.add_argument("--no-remote", action="store_true")
    p_link.add_argument("--render-views", action="store_true")

    p_facts = sub.add_parser("facts", help="Validate or diff-check Fact v2 files")
    f_sub = p_facts.add_subparsers(dest="facts_cmd", required=True)
    p_fval = f_sub.add_parser("validate")
    p_fval.add_argument("files", nargs="+", type=Path)
    p_fdiff = f_sub.add_parser("check-diff")
    p_fdiff.add_argument("base")
    p_fdiff.add_argument("head")
    p_fdiff.add_argument("--ref", required=True)

    p_views = sub.add_parser("views", help="Render or check deterministic views")
    v_sub = p_views.add_subparsers(dest="views_cmd", required=True)
    p_vren = v_sub.add_parser("render")
    p_vren.add_argument("--check", action="store_true")

    p_loop = sub.add_parser("loop", help="Run continuous autonomous research graph until budget or control stop")
    p_loop.add_argument("--mission", required=True)
    p_loop.add_argument("--mode", default="auto", choices=("auto", "explore", "verify"))
    p_loop.add_argument("--max-nodes", type=int, default=20)
    p_loop.add_argument("--holder", default=None)
    p_loop.add_argument("--worker-id", default=None)
    p_loop.add_argument("--actor", default=None)
    p_loop.add_argument("--remote", default="origin")
    p_loop.add_argument("--no-remote", action="store_true")
    p_loop.add_argument("--ttl", type=int, default=1800)
    p_loop.add_argument("--block-on-human-review", action="store_true")
    p_loop.add_argument("--allow-same-actor-cross-vendor", action="store_true")

    p_graph = sub.add_parser("graph", help="Inspect or control durable mission research graph")
    g_sub = p_graph.add_subparsers(dest="graph_cmd", required=True)
    for g_act in ("status", "pause", "resume", "stop"):
        p_gact = g_sub.add_parser(g_act)
        p_gact.add_argument("--mission", required=True)
    p_grec = g_sub.add_parser("recover", help="Park a waiting_error/waiting_human node and resume discover")
    p_grec.add_argument("--mission", required=True)
    p_grec.add_argument("--reason", required=True)

    args = parser.parse_args(argv)
    repo = Path(args.repo)
    profile = _load_profile(repo)

    if args.cmd == "init-profile":
        return _cmd_init_profile(args)
    if args.cmd == "doctor":
        return _cmd_doctor(args)
    if args.cmd == "missions":
        print(json.dumps(list_committed_missions(repo), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "claim":
        gh_handle = args.holder or profile.get("github_handle")
        if not gh_handle and not args.worker_id:
            parser.error("--holder, --worker-id, or .local/profile.json github_handle is required")
        holder = args.worker_id or (args.holder if args.holder else _default_worker_id(str(gh_handle), profile))
        res = acquire_claim(repo, args.mission, args.topic, holder, ttl_seconds=args.ttl, remote=args.remote)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["acquired"] else 1
    if args.cmd == "inspect-claim":
        res = inspect_claim(repo, args.mission, args.topic, remote=args.remote)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "release-claim":
        gh_handle = args.holder or profile.get("github_handle")
        if not gh_handle and not args.worker_id:
            parser.error("--holder, --worker-id, or .local/profile.json github_handle is required")
        holder = args.worker_id or (args.holder if args.holder else _default_worker_id(str(gh_handle), profile))
        res = release_claim(repo, args.mission, args.topic, holder, outcome=args.outcome, remote=args.remote)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["released"] else 1
    if args.cmd == "list-claims":
        print(json.dumps(list_claims(repo, remote=args.remote), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "run":
        holder = args.holder or profile.get("github_handle")
        driver = args.driver or profile.get("adapter", "codex")
        vendor = args.vendor or profile.get("vendor", "openai")
        model = args.model or profile.get("resolved_model")
        if not holder or not model:
            parser.error("--holder and --model (or .local/profile.json) are required")
        worker_id = _default_worker_id(holder, profile, args.worker_id)
        actor_name = args.actor or profile.get("actor")
        policy = BudgetPolicy.from_dict(profile.get("budget")) if profile.get("budget") else None
        res = run_once(
            repo=repo,
            mission_id=args.mission,
            topic_id=args.topic,
            github_handle=holder,
            driver=driver,
            vendor=vendor,
            resolved_model=model,
            worker_id=worker_id,
            actor_name=actor_name,
            budget_policy=policy,
            remote=None if args.no_remote else args.remote,
            ttl_seconds=args.ttl,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") in ("candidate_produced", "dead_end_recorded") else 1
    if args.cmd == "verify":
        verifier = args.verifier or profile.get("github_handle")
        driver = args.driver or profile.get("adapter", "claude")
        vendor = args.vendor or profile.get("vendor", "anthropic")
        model = args.model or profile.get("resolved_model")
        if not verifier or not model:
            parser.error("--verifier and --model (or .local/profile.json) are required")
        worker_id = _default_worker_id(verifier, profile, args.worker_id)
        actor_name = args.actor or profile.get("actor")
        res = verify_candidate(
            repo=repo,
            candidate_id=args.candidate_id,
            verifier_github=verifier,
            driver=driver,
            verifier_vendor=vendor,
            verifier_model=model,
            worker_id=worker_id,
            actor_name=actor_name,
            artifact_dir=args.artifact_dir,
            remote=None if args.no_remote else args.remote,
            allow_same_actor_cross_vendor=args.allow_same_actor_cross_vendor,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") == "passed" else 1
    if args.cmd == "prepare-pr":
        requester = args.requester or profile.get("github_handle")
        if not requester:
            parser.error("--requester or .local/profile.json github_handle is required")
        res = prepare_pr_bundle(repo=repo, candidate_id=args.candidate_id, requester_github=requester)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("eligible") else 1
    if args.cmd == "link-pr":
        author = args.pr_author or profile.get("github_handle")
        if not author:
            parser.error("--pr-author or .local/profile.json github_handle is required")
        res = link_upstream_pr(
            repo=repo,
            mission_id=args.mission,
            upstream_repo=args.upstream_repo,
            pr_number=args.pr_number,
            pr_url=args.pr_url,
            pr_title=args.pr_title,
            pr_author=author,
            confirm_human_reviewed=args.confirm_human_reviewed,
            pr_state=args.pr_state,
            candidate_id=args.candidate_id,
            remote=None if args.no_remote else args.remote,
            render_views_after=args.render_views,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "facts":
        if args.facts_cmd == "validate":
            n_err, errs, count = validate_files(args.files)
            for e in errs:
                print(e)
            print(f"checked {count} facts, problems={n_err}")
            return 1 if n_err else 0
        if args.facts_cmd == "check-diff":
            n_err, errs, n_changes = check_diff(repo, args.base, args.head, args.ref)
            for e in errs:
                print(e)
            print(f"check-diff {args.base[:12]}..{args.head[:12]} ref={args.ref}: {n_changes} changed paths, problems={n_err}")
            return 1 if n_err else 0
    if args.cmd == "views":
        if args.views_cmd == "render":
            ok, drifted = write_or_check_views(repo, check=args.check)
            if args.check:
                if not ok:
                    print(f"views out of date: {drifted}")
                    return 1
                print("views up to date (3/3 matched)")
                return 0
            print("rendered views/SHOWCASE.md, views/LEADERBOARD.md, views/DEAD_ENDS.md")
            return 0
    if args.cmd == "loop":
        holder = args.holder or profile.get("github_handle")
        if not holder:
            parser.error("--holder or .local/profile.json github_handle is required")
        worker_id = _default_worker_id(holder, profile, args.worker_id)
        actor_name = args.actor or profile.get("actor")
        with GraphController(
            repo=repo,
            mission_id=args.mission,
            github_handle=holder,
            worker_id=worker_id,
            actor_name=actor_name,
            profile=profile,
            remote=None if args.no_remote else args.remote,
            mode=args.mode,
            block_on_human_review=args.block_on_human_review,
            allow_same_actor_cross_vendor=args.allow_same_actor_cross_vendor,
            ttl_seconds=args.ttl,
        ) as ctrl:
            res = ctrl.run_loop(max_nodes=args.max_nodes)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") != "waiting_error" else 1
    if args.cmd == "graph":
        if args.graph_cmd == "status":
            print(json.dumps(graph_status(repo, args.mission), ensure_ascii=False, indent=2))
            return 0
        if args.graph_cmd in ("pause", "resume", "stop"):
            print(json.dumps(graph_control(repo, args.mission, args.graph_cmd), ensure_ascii=False, indent=2))
            return 0
        if args.graph_cmd == "recover":
            print(json.dumps(graph_recover(repo, args.mission, args.reason), ensure_ascii=False, indent=2))
            return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
