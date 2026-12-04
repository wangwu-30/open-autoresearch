"""Full end-to-end bare-remote simulation across 2 friends and 2 diverse Mission Packs."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.runner import link_upstream_pr, prepare_pr_bundle, run_once, verify_candidate
from core.views import write_or_check_views

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _copy_project_skeleton(dst: Path) -> None:
    for rel in ("core", "adapters", "missions", "definitions", "bin", "scripts"):
        shutil.copytree(REPO_ROOT / rel, dst / rel, dirs_exist_ok=True)
    actors = json.loads((dst / "definitions" / "actors.json").read_text(encoding="utf-8"))
    actors["contributor:alice"] = {
        "github": "alice",
        "stream": "streams/alice",
        "path": "facts/contributors/alice/",
        "kinds": ["observation"],
        "scopes": ["*"],
    }
    actors["contributor:bob"] = {
        "github": "bob",
        "stream": "streams/bob",
        "path": "facts/contributors/bob/",
        "kinds": ["observation"],
        "scopes": ["*"],
    }
    (dst / "definitions" / "actors.json").write_text(json.dumps(actors, indent=2), encoding="utf-8")


class TestE2EMultiFriend(unittest.TestCase):
    def test_oss_bug_hunter_and_benchmark_optimizer_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "origin.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-b", "main")

            seed = root / "seed"
            _git(root, "clone", str(bare), str(seed))
            _git(seed, "config", "user.name", "Maintainer")
            _git(seed, "config", "user.email", "maint@example.com")
            _copy_project_skeleton(seed)
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "seed repo")
            _git(seed, "branch", "-M", "main")
            _git(seed, "push", "-u", "origin", "main")

            repo_alice = root / "clone_alice"
            repo_bob = root / "clone_bob"
            _git(root, "clone", "-b", "main", str(bare), str(repo_alice))
            _git(root, "clone", "-b", "main", str(bare), str(repo_bob))

            t0 = datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc)

            # --- Scenario A: oss-bug-hunter (Alice explores -> Bob cross-vendor verifies -> Alice links PR) ---
            def mock_alice_bug(req: dict) -> dict:
                art = Path(req["artifact_dir"])
                patch = "--- a/sglang/foo.py\n+++ b/sglang/foo.py\n@@ -1 +1 @@\n-return None\n+return {}\n"
                (art / "fix.patch").write_text(patch, encoding="utf-8")
                (art / "baseline.log").write_text("AssertionError: expected dict, got None\n", encoding="utf-8")
                (art / "after.log").write_text("1 passed in 0.02s\n", encoding="utf-8")
                cand = {
                    "target_repo": "sgl-project/sglang",
                    "base_commit": "abc1234",
                    "baseline_exit_code": 1,
                    "after_exit_code": 0,
                    "patch_sha256": hashlib.sha256(patch.encode("utf-8")).hexdigest(),
                    "dedup": {
                        "checked_at_utc": "2026-12-03T14:00:00+00:00",
                        "searched_queries": ["foo None return"],
                        "related_prs": [],
                    },
                    "unverified_scope": "GPU integration not run locally",
                }
                (art / "candidate.json").write_text(json.dumps(cand), encoding="utf-8")
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "openai",
                    "resolved_model": "gpt-6-astra",
                    "isolation_tier": "os_sandbox",
                    "usage": {"total": 2400, "usd": 0.08},
                    "artifact_dir": str(art),
                    "summary": "Fixed foo None return",
                }

            res_a = run_once(
                repo=repo_alice,
                mission_id="oss-bug-hunter",
                topic_id="sglang-foo-none",
                github_handle="alice",
                driver="mock",
                vendor="openai",
                resolved_model="gpt-6-astra",
                mock_handler=mock_alice_bug,
                now=t0,
            )
            self.assertEqual(res_a["status"], "candidate_produced")
            cand_id = res_a["candidate_id"]
            art_dir_alice = Path(res_a["artifact_dir"])

            # Bob pulls latest streams and runs cross-vendor independent verification.
            def mock_bob_verify(req: dict) -> dict:
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "anthropic",
                    "resolved_model": "claude-sonnet-4-6",
                    "isolation_tier": "disallowed_tools",
                    "usage": {"total": 600, "usd": 0.02},
                    "summary": "Diff minimal and logs verified",
                    "payload": {"verdict": "passed"},
                }

            _git(repo_bob, "fetch", "--no-tags", "origin", "+refs/heads/streams/*:refs/remotes/origin/streams/*")
            res_v = verify_candidate(
                repo=repo_bob,
                candidate_id=cand_id,
                verifier_github="bob",
                driver="mock",
                verifier_vendor="anthropic",
                verifier_model="claude-sonnet-4-6",
                artifact_dir=art_dir_alice,
                mock_handler=mock_bob_verify,
                now=t0 + timedelta(minutes=10),
            )
            self.assertEqual(res_v["status"], "passed")

            # Alice fetches Bob's verification stream and prepares PR bundle.
            _git(repo_alice, "fetch", "--no-tags", "origin", "+refs/heads/streams/*:refs/remotes/origin/streams/*")
            bob_gate = prepare_pr_bundle(
                repo=repo_alice,
                candidate_id=cand_id,
                requester_github="bob",
                now=t0 + timedelta(hours=1),
            )
            self.assertFalse(bob_gate["eligible"])
            self.assertEqual(bob_gate["reason"], "owner_exclusive_window_active")

            alice_gate = prepare_pr_bundle(
                repo=repo_alice,
                candidate_id=cand_id,
                requester_github="alice",
                now=t0 + timedelta(hours=1),
            )
            self.assertTrue(alice_gate["eligible"])
            self.assertEqual(alice_gate["verifiers"], ["bob"])

            # link-pr requires explicit --confirm-human-reviewed.
            with self.assertRaises(PermissionError):
                link_upstream_pr(
                    repo=repo_alice,
                    mission_id="oss-bug-hunter",
                    upstream_repo="sgl-project/sglang",
                    pr_number=88888,
                    pr_url="https://github.com/sgl-project/sglang/pull/88888",
                    pr_title="[Fix] foo None return",
                    pr_author="alice",
                    confirm_human_reviewed=False,
                    candidate_id=cand_id,
                    now=t0 + timedelta(hours=2),
                )

            link_res = link_upstream_pr(
                repo=repo_alice,
                mission_id="oss-bug-hunter",
                upstream_repo="sgl-project/sglang",
                pr_number=88888,
                pr_url="https://github.com/sgl-project/sglang/pull/88888",
                pr_title="[Fix] foo None return",
                pr_author="alice",
                confirm_human_reviewed=True,
                candidate_id=cand_id,
                now=t0 + timedelta(hours=2),
            )
            self.assertEqual(link_res["status"], "linked")

            # --- Scenario B: benchmark-optimizer (ZERO kernel changes, real eval_metric.py execution) ---
            fast_target = '''"""O(N) dict-based dedup_and_index."""
from __future__ import annotations
from typing import Any, Dict, List

def dedup_and_index(records: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    best = {}
    for idx, rec in enumerate(records):
        src = str(rec["source"])
        key = str(rec["key"])
        ts = int(rec["ts"])
        pair = (src, key)
        prev = best.get(pair)
        rank = (ts, idx)
        if prev is None or rank >= prev[0]:
            best[pair] = (rank, rec["value"])
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for (src, key), ((ts, _idx), val) in best.items():
        grouped.setdefault(src, []).append({"key": key, "ts": ts, "value": val})
    for src in grouped:
        grouped[src].sort(key=lambda r: r["key"])
    return dict(sorted(grouped.items()))
'''

            def mock_bob_bench(req: dict) -> dict:
                art = Path(req["artifact_dir"])
                (art / "target.py").write_text(fast_target, encoding="utf-8")
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "anthropic",
                    "resolved_model": "claude-sonnet-4-6",
                    "isolation_tier": "disallowed_tools",
                    "usage": {"total": 1500, "usd": 0.04},
                    "artifact_dir": str(art),
                    "summary": "Replaced O(N^2) scan with O(N) dict lookup",
                }

            res_b = run_once(
                repo=repo_bob,
                mission_id="benchmark-optimizer",
                topic_id="hash-index-opt",
                github_handle="bob",
                driver="mock",
                vendor="anthropic",
                resolved_model="claude-sonnet-4-6",
                mock_handler=mock_bob_bench,
                now=t0 + timedelta(hours=3),
            )
            self.assertEqual(res_b["status"], "candidate_produced", res_b)
            self.assertTrue(res_b["evaluator"]["holdout_passed"])
            self.assertGreater(res_b["evaluator"]["improvement_ratio"], 1.05)

            # Render views on Alice's clone after fetching origin streams and verify multi-role attribution.
            _git(repo_alice, "fetch", "--no-tags", "origin", "+refs/heads/streams/*:refs/remotes/origin/streams/*")
            ok, _ = write_or_check_views(repo_alice, check=False)
            self.assertTrue(ok)
            showcase = (repo_alice / "views" / "SHOWCASE.md").read_text(encoding="utf-8")
            lb = (repo_alice / "views" / "LEADERBOARD.md").read_text(encoding="utf-8")

            self.assertIn("sglang/pull/88888", showcase)
            self.assertIn("E: `@alice` / V: `@bob`", showcase)
            self.assertIn("benchmark-optimizer", showcase)
            self.assertIn("`@alice`", lb)
            self.assertIn("`@bob`", lb)


if __name__ == "__main__":
    unittest.main()
