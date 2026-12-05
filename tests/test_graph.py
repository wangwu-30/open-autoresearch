"""Tests for the durable autonomous research graph (discover -> explore -> verify -> package -> discover)."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.budget import BudgetPolicy
from core.graph import GraphController, graph_control, graph_recover, graph_status, open_graph_db
from core.lease import acquire_claim
from core.views import collect_committed_facts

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


def _setup_bare_and_clones(root: Path) -> tuple:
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

    alice = root / "alice"
    bob = root / "bob"
    _git(root, "clone", "-b", "main", str(bare), str(alice))
    _git(root, "clone", "-b", "main", str(bare), str(bob))
    return bare, alice, bob


def _write_oss_candidate(art: Path, patch_line: str) -> None:
    patch = f"--- a/sglang/foo.py\n+++ b/sglang/foo.py\n@@ -1 +1 @@\n-return None\n+{patch_line}\n"
    (art / "fix.patch").write_text(patch, encoding="utf-8")
    (art / "baseline.log").write_text("AssertionError: failed\n", encoding="utf-8")
    (art / "after.log").write_text("1 passed\n", encoding="utf-8")
    cand = {
        "target_repo": "sgl-project/sglang",
        "base_commit": "abc123",
        "baseline_exit_code": 1,
        "after_exit_code": 0,
        "patch_sha256": hashlib.sha256(patch.encode("utf-8")).hexdigest(),
        "dedup": {
            "checked_at_utc": "2026-12-04T18:00:00+00:00",
            "searched_queries": ["foo None"],
        },
    }
    (art / "candidate.json").write_text(json.dumps(cand), encoding="utf-8")


class TestAutonomousGraph(unittest.TestCase):
    def test_autonomous_loop_discover_backedge_package_and_budget_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, alice, _bob = _setup_bare_and_clones(root)

            clock = [datetime(2026, 12, 4, 18, 0, 0, tzinfo=timezone.utc)]

            def tick_clock() -> datetime:
                clock[0] += timedelta(seconds=5)
                return clock[0]

            discover_calls = []
            explore_calls = []
            verify_calls = []

            def handler(req: dict) -> dict:
                role = req["role"]
                ctx = req["context"]
                if role == "discover":
                    sc = ctx["search_context"]
                    discover_calls.append(sc)
                    idx = len(discover_calls)
                    if idx <= 2:
                        return {
                            "status": "completed",
                            "deliverable_complete": False,
                            "outcome_kind": "dead_end",
                            "vendor": "zhipu",
                            "resolved_model": "glm-5.3",
                            "isolation_tier": "prompt_and_git_guard",
                            "usage": {"total": 200},
                            "summary": f"empty scan {idx}",
                            "payload": {"outcome": "no_candidate", "summary": f"empty scan {idx}"},
                        }
                    self.assertEqual(sc["no_candidate_streak"], 2)
                    self.assertTrue(sc["change_search_method"])
                    return {
                        "status": "completed",
                        "deliverable_complete": False,
                        "outcome_kind": "candidate",
                        "vendor": "zhipu",
                        "resolved_model": "glm-5.3",
                        "isolation_tier": "prompt_and_git_guard",
                        "usage": {"total": 300},
                        "summary": "Selected auto-topic-1",
                        "payload": {
                            "outcome": "topic_selected",
                            "topic_id": "auto-topic-1",
                            "hypothesis": "Fix null return in foo",
                            "summary": "Selected auto-topic-1",
                        },
                    }

                if role == "explore":
                    explore_calls.append(ctx.get("predecessor_feedback", ""))
                    art = Path(req["artifact_dir"])
                    _write_oss_candidate(art, f"return {{}} # attempt {len(explore_calls)}")
                    return {
                        "status": "completed",
                        "deliverable_complete": True,
                        "outcome_kind": "candidate",
                        "vendor": "openai",
                        "resolved_model": "gpt-6-astra",
                        "isolation_tier": "os_sandbox",
                        "usage": {"total": 1000},
                        "artifact_dir": str(art),
                        "summary": "Implemented fix",
                    }

                if role == "verify":
                    verify_calls.append(ctx["candidate_id"])
                    verdict = "rejected" if len(verify_calls) == 1 else "passed"
                    return {
                        "status": "completed",
                        "deliverable_complete": True,
                        "outcome_kind": "candidate",
                        "vendor": "anthropic",
                        "resolved_model": "claude-sonnet-4-6",
                        "isolation_tier": "disallowed_tools",
                        "usage": {"total": 400},
                        "summary": "Need edge case fix" if verdict == "rejected" else "Verified clean",
                        "payload": {"verdict": verdict},
                    }
                raise AssertionError(f"Unexpected role {role}")

            roles = {
                "discover": {"driver": "mock", "vendor": "zhipu", "resolved_model": "glm-5.3"},
                "explore": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "verify": {"driver": "mock", "vendor": "anthropic", "resolved_model": "claude-sonnet-4-6"},
            }
            # Budget allows full 1st cycle (200+200+300+1000+400+1000+400 = 3500 tokens),
            # then blocks next discover admission cleanly at daily_max_tokens=3400!
            policy = BudgetPolicy(daily_max_tokens=3400, run_max_tokens=5000, outer_max_started_trials=20)

            with GraphController(
                repo=alice,
                mission_id="oss-bug-hunter",
                github_handle="alice",
                worker_id="alice@mac-1",
                role_overrides=roles,
                budget_policy=policy,
                allow_same_actor_cross_vendor=True,
                mock_handler=handler,
                now_fn=tick_clock,
            ) as ctrl:
                res = ctrl.run_loop(max_nodes=20)

            self.assertEqual(res["status"], "budget_stopped")
            self.assertEqual(res["reason"], "daily_token_cap_reached")
            self.assertEqual(len(discover_calls), 3)
            self.assertEqual(len(explore_calls), 2)
            self.assertEqual(len(verify_calls), 2)
            self.assertIn("Need edge case fix", explore_calls[1])

            ready_bundles = list((alice / ".local" / "ready-for-human").glob("*/bundle.json"))
            self.assertEqual(len(ready_bundles), 1)
            bundle = json.loads(ready_bundles[0].read_text(encoding="utf-8"))
            self.assertTrue(bundle["eligible"])
            self.assertTrue(bundle["manual_review_required"])

    def test_peer_auto_verify_handoff_between_two_friends(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, alice, bob = _setup_bare_and_clones(root)

            def alice_handler(req: dict) -> dict:
                if req["role"] == "discover":
                    return {
                        "status": "completed",
                        "deliverable_complete": False,
                        "outcome_kind": "candidate",
                        "vendor": "openai",
                        "resolved_model": "gpt-6-astra",
                        "isolation_tier": "os_sandbox",
                        "usage": {"total": 200},
                        "payload": {
                            "outcome": "topic_selected",
                            "topic_id": "peer-topic-1",
                            "hypothesis": "Fix missing check",
                        },
                    }
                art = Path(req["artifact_dir"])
                _write_oss_candidate(art, "return {'fixed': True}")
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "openai",
                    "resolved_model": "gpt-6-astra",
                    "isolation_tier": "os_sandbox",
                    "usage": {"total": 800},
                    "artifact_dir": str(art),
                    "summary": "Fixed missing check",
                }

            alice_roles = {
                "discover": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "explore": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "verify": None,
            }
            with GraphController(
                repo=alice,
                mission_id="oss-bug-hunter",
                github_handle="alice",
                worker_id="alice@box",
                role_overrides=alice_roles,
                mode="explore",
                mock_handler=alice_handler,
            ) as ctrl_a:
                # 3 steps: discover -> explore -> verify (yields awaiting_peer_verify)
                res_a = ctrl_a.run_loop(max_nodes=3)

            self.assertEqual(res_a["steps"][2]["outcome"], "awaiting_peer_verify")

            # Bob runs strictly in verify mode (never calls discover LLM) and picks up Alice's candidate.
            def bob_handler(req: dict) -> dict:
                self.assertEqual(req["role"], "verify")
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "anthropic",
                    "resolved_model": "claude-sonnet-4-6",
                    "isolation_tier": "disallowed_tools",
                    "usage": {"total": 350},
                    "summary": "Peer verification passed",
                    "payload": {"verdict": "passed"},
                }

            bob_roles = {
                "verify": {"driver": "mock", "vendor": "anthropic", "resolved_model": "claude-sonnet-4-6"},
            }
            with GraphController(
                repo=bob,
                mission_id="oss-bug-hunter",
                github_handle="bob",
                worker_id="bob@box",
                role_overrides=bob_roles,
                mode="verify",
                mock_handler=bob_handler,
            ) as ctrl_b:
                res_b = ctrl_b.run_loop(max_nodes=10)

            self.assertEqual(res_b["status"], "idle_no_verify_work")
            outcomes = [(s.get("stage"), s.get("outcome")) for s in res_b["steps"] if s.get("outcome")]
            self.assertEqual(
                outcomes,
                [("discover", "verify_selected"), ("verify", "passed"), ("package", "completed")],
            )

            facts = collect_committed_facts(bob)
            v_facts = [f for f in facts if f.get("type") == "verification_recorded"]
            self.assertEqual(len(v_facts), 1)
            self.assertEqual(v_facts[0]["data"]["verifier_github"], "bob")
            self.assertEqual(v_facts[0]["data"]["verdict"], "passed")

    def test_continuous_benchmark_optimizer_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, alice, _bob = _setup_bare_and_clones(root)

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

            incumbents_seen = []

            def handler(req: dict) -> dict:
                if req["role"] == "discover":
                    sc = req["context"]["search_context"]
                    incumbents_seen.append(sc["incumbent_best"])
                    return {
                        "status": "completed",
                        "deliverable_complete": False,
                        "outcome_kind": "candidate",
                        "vendor": "openai",
                        "resolved_model": "gpt-6-astra",
                        "isolation_tier": "os_sandbox",
                        "usage": {"total": 100},
                        "payload": {
                            "outcome": "topic_selected",
                            "topic_id": f"opt-{len(incumbents_seen)}",
                            "hypothesis": "Hash-index dedup",
                        },
                    }
                if req["role"] == "explore":
                    art = Path(req["artifact_dir"])
                    (art / "target.py").write_text(fast_target, encoding="utf-8")
                    return {
                        "status": "completed",
                        "deliverable_complete": True,
                        "outcome_kind": "candidate",
                        "vendor": "openai",
                        "resolved_model": "gpt-6-astra",
                        "isolation_tier": "os_sandbox",
                        "usage": {"total": 400},
                        "artifact_dir": str(art),
                        "summary": "O(N) optimization",
                    }
                return {
                    "status": "completed",
                    "deliverable_complete": True,
                    "outcome_kind": "candidate",
                    "vendor": "anthropic",
                    "resolved_model": "claude-sonnet-4-6",
                    "isolation_tier": "disallowed_tools",
                    "usage": {"total": 150},
                    "payload": {"verdict": "passed"},
                }

            roles = {
                "discover": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "explore": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "verify": {"driver": "mock", "vendor": "anthropic", "resolved_model": "claude-sonnet-4-6"},
            }
            with GraphController(
                repo=alice,
                mission_id="benchmark-optimizer",
                github_handle="alice",
                worker_id="alice@mac",
                role_overrides=roles,
                allow_same_actor_cross_vendor=True,
                mock_handler=handler,
            ) as ctrl:
                # 5 steps: discover -> explore -> verify -> package -> next discover sees incumbent_best!
                ctrl.run_loop(max_nodes=5)

            self.assertIsNone(incumbents_seen[0])
            self.assertIsNotNone(incumbents_seen[1])
            self.assertEqual(incumbents_seen[1]["metric_name"], "score_ops_per_sec")
            self.assertGreater(incumbents_seen[1]["candidate_score"], incumbents_seen[1]["baseline_score"])

    def test_boundary_controls_error_recovery_and_claim_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, alice, bob = _setup_bare_and_clones(root)

            # Bob holds topic-busy; Alice's discover selects topic-busy first, bounces via claim_collision, then hits crash.
            acquire_claim(bob, "oss-bug-hunter", "topic-busy", "bob@box", ttl_seconds=1800)

            step_counter = [0]

            def crash_handler(req: dict) -> dict:
                step_counter[0] += 1
                if step_counter[0] == 1:
                    return {
                        "status": "completed",
                        "deliverable_complete": False,
                        "outcome_kind": "candidate",
                        "vendor": "openai",
                        "resolved_model": "gpt-6-astra",
                        "isolation_tier": "os_sandbox",
                        "usage": {"total": 50},
                        "payload": {"outcome": "topic_selected", "topic_id": "topic-busy"},
                    }
                return {
                    "status": "failed",
                    "deliverable_complete": False,
                    "outcome_kind": "blocked",
                    "vendor": "openai",
                    "resolved_model": "gpt-6-astra",
                    "isolation_tier": "os_sandbox",
                    "usage": {"status": "unknown"},
                    "blocker_fingerprint": "cli_crash",
                    "summary": "simulated crash",
                }

            roles = {
                "discover": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
                "explore": {"driver": "mock", "vendor": "openai", "resolved_model": "gpt-6-astra"},
            }
            with GraphController(
                repo=alice,
                mission_id="oss-bug-hunter",
                github_handle="alice",
                worker_id="alice@box",
                role_overrides=roles,
                mock_handler=crash_handler,
            ) as ctrl:
                res = ctrl.run_loop(max_nodes=5)

            self.assertEqual(res["status"], "waiting_error")
            self.assertEqual(res["steps"][0]["outcome"], "claim_collision")

            st = graph_status(alice, "oss-bug-hunter")
            self.assertEqual(st["current_node"]["status"], "waiting_error")
            failed_node_id = st["current_node"]["id"]

            # Recover safely without deleting failed node record.
            rec_st = graph_recover(alice, "oss-bug-hunter", "reset after transient CLI crash")
            self.assertEqual(rec_st["current_node"]["status"], "queued")
            self.assertEqual(rec_st["current_node"]["stage"], "discover")
            self.assertNotEqual(rec_st["current_node"]["id"], failed_node_id)

            with open_graph_db(alice, "oss-bug-hunter") as db:
                parked = db.execute("SELECT status, error FROM nodes WHERE id=?", (failed_node_id,)).fetchone()
                self.assertEqual(parked["status"], "recovered_parked")
                self.assertIn("simulated crash", parked["error"])

            # Pause control stops loop before executing any node.
            with GraphController(
                repo=alice,
                mission_id="oss-bug-hunter",
                github_handle="alice",
                worker_id="alice@box",
                role_overrides=roles,
                mock_handler=crash_handler,
            ) as ctrl:
                graph_control(alice, "oss-bug-hunter", "pause")
                res_paused = ctrl.tick()
                self.assertEqual(res_paused["status"], "paused")


if __name__ == "__main__":
    unittest.main()
