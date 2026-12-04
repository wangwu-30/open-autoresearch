"""L2 pure-function view renderer (views/SHOWCASE.md, LEADERBOARD.md, DEAD_ENDS.md)."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.facts import parse_jsonl_bytes
from core.snapshot import read_committed_snapshot


def _list_refs(repo: Path, pattern: str) -> List[str]:
    proc = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), "for-each-ref", "--format=%(refname)", pattern],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def collect_committed_state(repo: Path) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Collect deduplicated Fact v2 records and actors registry strictly from committed Git blobs."""
    repo = Path(repo)
    facts_by_id: Dict[str, Dict[str, Any]] = {}

    main_ref = None
    for cand in ("refs/heads/main", "refs/remotes/origin/main", "HEAD"):
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "rev-parse", "--verify", "-q", f"{cand}^{{commit}}"],
            capture_output=True,
        )
        if proc.returncode == 0:
            main_ref = cand
            break

    actors: Dict[str, Any] = {}
    if main_ref:
        snap = read_committed_snapshot(repo, ref=main_ref, prefix="", include_bytes=True)
        if "definitions/actors.json" in snap["files"]:
            actors = json.loads(snap["files"]["definitions/actors.json"]["bytes"].decode("utf-8"))
        for path, item in sorted(snap["files"].items()):
            if path.startswith("facts/") and path.endswith(".jsonl"):
                rows, errs = parse_jsonl_bytes(item["bytes"], path)
                if errs:
                    raise ValueError(f"Corrupt committed fact file {path}: {errs[0]}")
                for _ln, entry in rows:
                    facts_by_id[entry["id"]] = entry

    by_stream = {cfg["stream"]: name for name, cfg in actors.items() if cfg.get("stream")}
    stream_refs = _list_refs(repo, "refs/heads/streams/*") + _list_refs(repo, "refs/remotes/origin/streams/*")
    for ref in sorted(set(stream_refs)):
        if ref.startswith("refs/heads/"):
            stream_name = ref[len("refs/heads/"):]
        elif ref.startswith("refs/remotes/origin/"):
            stream_name = ref[len("refs/remotes/origin/"):]
        else:
            continue

        expected_actor = by_stream.get(stream_name)
        expected_prefix = actors.get(expected_actor, {}).get("path", "") if expected_actor else ""
        snap = read_committed_snapshot(repo, ref=ref, prefix="facts/", include_bytes=True)
        for path, item in sorted(snap["files"].items()):
            if not path.endswith(".jsonl"):
                continue
            if expected_prefix and not path.startswith(expected_prefix):
                continue
            rows, errs = parse_jsonl_bytes(item["bytes"], f"{ref}:{path}")
            if errs:
                raise ValueError(f"Corrupt stream fact {ref}:{path}: {errs[0]}")
            for _ln, entry in rows:
                if expected_actor and entry.get("actor") != expected_actor:
                    continue
                facts_by_id[entry["id"]] = entry

    all_facts = list(facts_by_id.values())
    all_facts.sort(key=lambda f: (str(f.get("timestamp", "")), str(f.get("id", ""))))
    return all_facts, actors


def collect_committed_facts(repo: Path) -> List[Dict[str, Any]]:
    """Collect deduplicated Fact v2 records strictly from committed Git blobs on main and streams/*."""
    facts, _actors = collect_committed_state(repo)
    return facts


def _resolve_active_facts(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    superseded_ids = {f["supersedes"] for f in facts if f.get("supersedes")}
    return [f for f in facts if f["id"] not in superseded_ids]


def render_views(facts: List[Dict[str, Any]], actors: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Deterministically render SHOWCASE.md, LEADERBOARD.md, and DEAD_ENDS.md from facts."""
    active = _resolve_active_facts(facts)

    prs = [f for f in active if f.get("type") == "upstream_pr_linked"]
    candidates = [f for f in active if f.get("type") == "candidate_produced"]
    verifications = [f for f in active if f.get("type") == "verification_recorded"]
    dead_ends = [f for f in active if f.get("type") == "dead_end_recorded"]

    # Index latest PR status per (repo, pr_number)
    pr_rows: List[Dict[str, Any]] = []
    for f in prs:
        d = f.get("data", {})
        pr_rows.append(
            {
                "mission_id": d.get("mission_id", ""),
                "repo": d.get("repo", ""),
                "pr_number": d.get("pr_number", ""),
                "pr_url": d.get("pr_url", ""),
                "pr_title": d.get("pr_title", ""),
                "pr_state": d.get("pr_state", "open"),
                "pr_author": d.get("pr_author", ""),
                "explorers": d.get("explorers", []),
                "verifiers": d.get("verifiers", []),
                "timestamp": f.get("timestamp", ""),
            }
        )

    metric_wins = [
        f
        for f in candidates
        if f.get("data", {}).get("evaluator_passed") and f.get("data", {}).get("metric_name")
    ]

    # --- SHOWCASE.md ---
    showcase_lines = [
        "# Research Showcase",
        "",
        "> Pure deterministic view generated from committed facts (`main` + `streams/*`). Open PRs are never reported as merged.",
        "",
        "## Upstream Pull Requests",
        "",
        "| Repo | PR | Title | Status | PR Author | Credits (Explorers / Verifiers) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    if pr_rows:
        for row in pr_rows:
            pr_link = f"[#{row['pr_number']}]({row['pr_url']})" if row["pr_url"] else f"#{row['pr_number']}"
            explorers = ", ".join(f"`@{u}`" for u in row["explorers"]) or "-"
            verifiers = ", ".join(f"`@{u}`" for u in row["verifiers"]) or "-"
            credits = f"E: {explorers} / V: {verifiers}"
            title = str(row["pr_title"]).replace("|", "\\|")
            showcase_lines.append(
                f"| `{row['repo']}` | {pr_link} | {title} | `{row['pr_state']}` | `@{row['pr_author']}` | {credits} |"
            )
    else:
        showcase_lines.append("| - | - | No upstream PRs linked yet | - | - | - |")

    showcase_lines.extend(
        [
            "",
            "## Metric & Benchmark Wins",
            "",
            "| Mission | Topic | Contributor | Metric | Baseline -> Candidate | Artifact SHA-256 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    if metric_wins:
        for f in metric_wins:
            d = f.get("data", {})
            b_score = d.get("baseline_score", "-")
            c_score = d.get("candidate_score", "-")
            sha_short = str(d.get("artifact_sha256", ""))[:12]
            showcase_lines.append(
                f"| `{d.get('mission_id')}` | `{d.get('topic_id')}` | `@{d.get('owner_github')}` | "
                f"`{d.get('metric_name')}` | `{b_score}` -> `{c_score}` | `{sha_short}` |"
            )
    else:
        showcase_lines.append("| - | - | - | No benchmark improvements recorded yet | - | - |")
    showcase_lines.append("")

    # --- LEADERBOARD.md ---
    stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "prs_merged": 0,
            "prs_open": 0,
            "candidates": 0,
            "verifications": 0,
            "dead_ends": 0,
            "metric_wins": 0,
            "tokens": 0,
        }
    )

    def _add_tokens(handle: Optional[str], raw_tokens: Any) -> None:
        if handle and isinstance(raw_tokens, (int, float)) and not isinstance(raw_tokens, bool):
            stats[handle]["tokens"] += int(raw_tokens)

    for row in pr_rows:
        author = row["pr_author"]
        if author:
            if row["pr_state"] == "merged":
                stats[author]["prs_merged"] += 1
            elif row["pr_state"] == "open":
                stats[author]["prs_open"] += 1
        for exp in row["explorers"]:
            _ = stats[exp]
        for ver in row["verifiers"]:
            _ = stats[ver]

    for f in candidates:
        d = f.get("data", {})
        owner = d.get("owner_github")
        if owner:
            stats[owner]["candidates"] += 1
            if d.get("evaluator_passed") and d.get("metric_name"):
                stats[owner]["metric_wins"] += 1
            _add_tokens(owner, d.get("tokens_used"))

    for f in verifications:
        d = f.get("data", {})
        verifier = d.get("verifier_github")
        if verifier:
            stats[verifier]["verifications"] += 1
            _add_tokens(verifier, d.get("tokens_used"))

    def _actor_github(actor: str, data: Dict[str, Any]) -> str:
        if data.get("owner_github"):
            return str(data["owner_github"])
        cfg = (actors or {}).get(actor, {})
        if cfg.get("github"):
            return str(cfg["github"])
        return actor.split(":", 1)[1] if ":" in actor else actor

    for f in dead_ends:
        d = f.get("data", {})
        actor = str(f.get("actor", ""))
        handle = _actor_github(actor, d)
        if handle:
            stats[handle]["dead_ends"] += 1
            _add_tokens(handle, d.get("tokens_used"))

    ranked = sorted(
        stats.items(),
        key=lambda kv: (
            -kv[1]["prs_merged"],
            -kv[1]["prs_open"],
            -kv[1]["metric_wins"],
            -kv[1]["candidates"],
            -kv[1]["verifications"],
            -kv[1]["dead_ends"],
            kv[0],
        ),
    )

    lb_lines = [
        "# Contributor Leaderboard",
        "",
        "> Multi-role credit across PR authors, explorers, independent cross-vendor verifiers, and dead-end falsifiers.",
        "",
        "| Contributor | PRs Merged | PRs Open | Verified Candidates | Independent Verifications | Dead Ends Falsified | Metric Wins | Reported Tokens |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    if ranked:
        for handle, s in ranked:
            lb_lines.append(
                f"| `@{handle}` | {s['prs_merged']} | {s['prs_open']} | {s['candidates']} | "
                f"{s['verifications']} | {s['dead_ends']} | {s['metric_wins']} | {s['tokens']:,} |"
            )
    else:
        lb_lines.append("| - | 0 | 0 | 0 | 0 | 0 | 0 | 0 |")
    lb_lines.append("")

    # --- DEAD_ENDS.md ---
    de_lines = [
        "# Falsified Hypotheses & Dead Ends",
        "",
        "> Check this ledger before claiming a topic so contributors do not re-burn tokens on already falsified paths.",
        "",
        "| Mission | Topic | Hypothesis | Reason | Revisit Conditions | Recorded By |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    if dead_ends:
        for f in dead_ends:
            d = f.get("data", {})
            actor = str(f.get("actor", ""))
            handle = _actor_github(actor, d)
            hyp = str(d.get("hypothesis", "")).replace("|", "\\|")
            reason = str(d.get("reason", "")).replace("|", "\\|")
            revisit = str(d.get("revisit_conditions", "")).replace("|", "\\|")
            de_lines.append(
                f"| `{d.get('mission_id', '')}` | `{d.get('topic_id', '')}` | {hyp} | {reason} | {revisit} | `@{handle}` |"
            )
    else:
        de_lines.append("| - | - | No dead ends recorded yet | - | - | - |")
    de_lines.append("")

    return {
        "SHOWCASE.md": "\n".join(showcase_lines),
        "LEADERBOARD.md": "\n".join(lb_lines),
        "DEAD_ENDS.md": "\n".join(de_lines),
    }


def write_or_check_views(repo: Path, *, check: bool = False) -> Tuple[bool, List[str]]:
    """Render views from committed facts and either write views/*.md or verify zero drift."""
    repo = Path(repo)
    facts, actors = collect_committed_state(repo)
    rendered = render_views(facts, actors=actors)
    views_dir = repo / "views"
    drifted: List[str] = []

    for filename, content in rendered.items():
        target = views_dir / filename
        if check:
            existing = target.read_text(encoding="utf-8") if target.exists() else None
            if existing != content:
                drifted.append(filename)
        else:
            views_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    return len(drifted) == 0, drifted


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Render deterministic views from committed facts")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_render = sub.add_parser("render", help="Render or verify views/*.md")
    p_render.add_argument("--repo", type=Path, default=Path("."))
    p_render.add_argument("--check", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "render":
        ok, drifted = write_or_check_views(args.repo, check=args.check)
        if args.check:
            if not ok:
                print(f"views out of date: {drifted}")
                return 1
            print("views up to date (3/3 matched)")
            return 0
        print("rendered views/SHOWCASE.md, views/LEADERBOARD.md, views/DEAD_ENDS.md")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
