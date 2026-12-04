"""Tests for same-account multi-machine lease isolation, concurrent stream retries, and credit aggregation."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.contracts import make_fact
from core.facts import append_fact_to_stream, check_diff
from core.lease import acquire_claim, release_claim
from core.views import write_or_check_views


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _setup_bare_and_clones(root: Path, actors: dict) -> tuple:
    bare = root / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    seed = root / "seed"
    _git(root, "clone", str(bare), str(seed))
    _git(seed, "config", "user.name", "Maintainer")
    _git(seed, "config", "user.email", "maint@example.com")
    (seed / "definitions").mkdir(parents=True, exist_ok=True)
    scopes = {"infra": "infra", "mission/oss-bug-hunter": "oss"}
    (seed / "definitions" / "actors.json").write_text(json.dumps(actors, indent=2), encoding="utf-8")
    (seed / "definitions" / "scopes.json").write_text(json.dumps(scopes, indent=2), encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    _git(seed, "branch", "-M", "main")
    _git(seed, "push", "-u", "origin", "main")

    mac_a = root / "mac_a"
    mac_b = root / "mac_b"
    _git(root, "clone", "-b", "main", str(bare), str(mac_a))
    _git(root, "clone", "-b", "main", str(bare), str(mac_b))
    return bare, mac_a, mac_b


class TestMultiMachine(unittest.TestCase):
    def test_same_account_two_machines_cannot_hijack_active_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            actors = {
                "contributor:wangwu-30": {
                    "github": "wangwu-30",
                    "stream": "streams/wangwu-30",
                    "path": "facts/contributors/wangwu-30/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                }
            }
            _bare, mac_a, mac_b = _setup_bare_and_clones(root, actors)
            t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)

            res_a = acquire_claim(
                mac_a, "oss-bug-hunter", "topic-shared", "wangwu-30@mac-a",
                ttl_seconds=1800, run_id="run-a", now=t0,
            )
            self.assertTrue(res_a["acquired"])

            res_b = acquire_claim(
                mac_b, "oss-bug-hunter", "topic-shared", "wangwu-30@mac-b",
                ttl_seconds=1800, run_id="run-b", now=t0,
            )
            self.assertFalse(res_b["acquired"])
            self.assertEqual(res_b["reason"], "held_by_other")
            self.assertEqual(res_b["current"]["claim"]["holder"], "wangwu-30@mac-a")

            rel = release_claim(mac_a, "oss-bug-hunter", "topic-shared", "wangwu-30@mac-a", now=t0)
            self.assertTrue(rel["released"])

    def test_same_account_concurrent_stream_push_retries_without_data_loss(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            actors = {
                "contributor:wangwu-30": {
                    "github": "wangwu-30",
                    "stream": "streams/wangwu-30",
                    "path": "facts/contributors/wangwu-30/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                }
            }
            _bare, mac_a, mac_b = _setup_bare_and_clones(root, actors)

            fact_a = make_fact(
                actor="contributor:wangwu-30",
                kind="observation",
                fact_type="dead_end_recorded",
                scope="mission/oss-bug-hunter",
                summary="Mac A recorded dead end",
                timestamp="2026-12-04T12:00:00+00:00",
                data={
                    "mission_id": "oss-bug-hunter",
                    "topic_id": "topic-a",
                    "owner_github": "wangwu-30",
                    "worker_id": "wangwu-30@mac-a",
                    "hypothesis": "hyp-a",
                    "reason": "already fixed",
                    "revisit_conditions": "none",
                    "tokens_used": 100,
                },
            )
            fact_b = make_fact(
                actor="contributor:wangwu-30",
                kind="observation",
                fact_type="dead_end_recorded",
                scope="mission/oss-bug-hunter",
                summary="Mac B recorded dead end",
                timestamp="2026-12-04T12:01:00+00:00",
                data={
                    "mission_id": "oss-bug-hunter",
                    "topic_id": "topic-b",
                    "owner_github": "wangwu-30",
                    "worker_id": "wangwu-30@mac-b",
                    "hypothesis": "hyp-b",
                    "reason": "cannot repro",
                    "revisit_conditions": "new repro",
                    "tokens_used": 150,
                },
            )

            # Seed initial commit on stream so both machines race on fast-forward push.
            seed_fact = make_fact(
                actor="contributor:wangwu-30",
                kind="observation",
                fact_type="claim_started",
                scope="mission/oss-bug-hunter",
                summary="Initial stream entry",
                timestamp="2026-12-04T11:59:00+00:00",
                data={"mission_id": "oss-bug-hunter", "topic_id": "seed"},
            )
            append_fact_to_stream(mac_a, "streams/wangwu-30", seed_fact, remote="origin")

            def mac_a_pushes_first() -> None:
                res_a = append_fact_to_stream(mac_a, "streams/wangwu-30", fact_a, remote="origin")
                self.assertEqual(res_a["attempts"], 1)

            res_b = append_fact_to_stream(
                mac_b,
                "streams/wangwu-30",
                fact_b,
                remote="origin",
                max_retries=4,
                _before_push_hook=mac_a_pushes_first,
            )
            self.assertGreaterEqual(res_b["attempts"], 2)

            _git(mac_b, "fetch", "--no-tags", "origin", "+refs/heads/streams/*:refs/remotes/origin/streams/*")
            n_err, errs, _ = check_diff(
                mac_b, "0" * 40, "refs/remotes/origin/streams/wangwu-30", "streams/wangwu-30", registry_rev="origin/main"
            )
            self.assertEqual(n_err, 0, errs)

            content = _git(
                mac_b, "show", "refs/remotes/origin/streams/wangwu-30:facts/contributors/wangwu-30/2026/12/04.jsonl"
            )
            lines = [json.loads(line) for line in content.splitlines() if line.strip()]
            ids = {row["id"] for row in lines}
            self.assertEqual(ids, {seed_fact["id"], fact_a["id"], fact_b["id"]})

    def test_multi_machine_actors_aggregate_under_single_github_handle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            actors = {
                "contributor:wangwu-30": {
                    "github": "wangwu-30",
                    "stream": "streams/wangwu-30",
                    "path": "facts/contributors/wangwu-30/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                },
                "contributor:wangwu-30-box2": {
                    "github": "wangwu-30",
                    "stream": "streams/wangwu-30-box2",
                    "path": "facts/contributors/wangwu-30-box2/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                },
            }
            _bare, _mac_a, mac_b = _setup_bare_and_clones(root, actors)

            de_box2 = make_fact(
                actor="contributor:wangwu-30-box2",
                kind="observation",
                fact_type="dead_end_recorded",
                scope="mission/oss-bug-hunter",
                summary="Box2 dead end without explicit owner_github",
                timestamp="2026-12-04T12:10:00+00:00",
                data={
                    "mission_id": "oss-bug-hunter",
                    "topic_id": "box2-topic",
                    "hypothesis": "missing check",
                    "reason": "covered upstream",
                    "revisit_conditions": "none",
                    "tokens_used": 250,
                },
            )
            append_fact_to_stream(mac_b, "streams/wangwu-30-box2", de_box2, remote="origin")

            ok, _ = write_or_check_views(mac_b, check=False)
            self.assertTrue(ok)
            lb = (mac_b / "views" / "LEADERBOARD.md").read_text(encoding="utf-8")
            de_md = (mac_b / "views" / "DEAD_ENDS.md").read_text(encoding="utf-8")

            self.assertIn("| `@wangwu-30` | 0 | 0 | 0 | 0 | 1 | 0 | 250 |", lb)
            self.assertNotIn("wangwu-30-box2", lb)
            self.assertIn("`@wangwu-30`", de_md)


if __name__ == "__main__":
    unittest.main()
