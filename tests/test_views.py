"""Tests for deterministic pure-function Showcase, Leaderboard, and Dead Ends rendering."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.contracts import make_fact
from core.facts import append_fact_to_stream
from core.views import write_or_check_views


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


class TestViews(unittest.TestCase):
    def test_renders_multi_contributor_multi_mission_views(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")

            (repo / "definitions").mkdir(parents=True)
            actors = {
                "human:maint": {
                    "github": "maint",
                    "path": "facts/human/maintainers/",
                    "kinds": ["decision", "observation", "definition"],
                    "scopes": ["*"],
                },
                "contributor:alice": {
                    "github": "alice",
                    "stream": "streams/alice",
                    "path": "facts/contributors/alice/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                },
                "contributor:bob": {
                    "github": "bob",
                    "stream": "streams/bob",
                    "path": "facts/contributors/bob/",
                    "kinds": ["observation"],
                    "scopes": ["*"],
                },
            }
            scopes = {
                "infra": "infra",
                "mission/oss-bug-hunter": "oss",
                "mission/benchmark-optimizer": "bench",
            }
            (repo / "definitions" / "actors.json").write_text(json.dumps(actors), encoding="utf-8")
            (repo / "definitions" / "scopes.json").write_text(json.dumps(scopes), encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            cand = make_fact(
                actor="contributor:alice",
                kind="observation",
                fact_type="candidate_produced",
                scope="mission/benchmark-optimizer",
                summary="Alice sped up dedup",
                timestamp="2026-12-03T12:00:00+00:00",
                data={
                    "mission_id": "benchmark-optimizer",
                    "topic_id": "dedup-opt",
                    "candidate_id": "cand-1",
                    "owner_github": "alice",
                    "artifact_sha256": "a" * 64,
                    "vendor": "openai",
                    "resolved_model": "gpt-6-astra",
                    "evaluator_passed": True,
                    "tokens_used": 1200,
                    "metric_name": "score_ops_per_sec",
                    "baseline_score": 1000.0,
                    "candidate_score": 25000.0,
                },
            )
            append_fact_to_stream(repo, "streams/alice", cand)

            ver = make_fact(
                actor="contributor:bob",
                kind="observation",
                fact_type="verification_recorded",
                scope="mission/benchmark-optimizer",
                summary="Bob verified cand-1",
                timestamp="2026-12-03T12:05:00+00:00",
                data={
                    "mission_id": "benchmark-optimizer",
                    "topic_id": "dedup-opt",
                    "candidate_id": "cand-1",
                    "artifact_sha256": "a" * 64,
                    "verdict": "passed",
                    "author_github": "alice",
                    "verifier_github": "bob",
                    "author_vendor": "openai",
                    "verifier_vendor": "anthropic",
                    "verifier_model": "claude-sonnet-4-6",
                    "tokens_used": 300,
                    "notes": "Verified",
                },
            )
            append_fact_to_stream(repo, "streams/bob", ver)

            de = make_fact(
                actor="contributor:bob",
                kind="observation",
                fact_type="dead_end_recorded",
                scope="mission/oss-bug-hunter",
                summary="Already fixed in PR #999",
                timestamp="2026-12-03T12:10:00+00:00",
                data={
                    "mission_id": "oss-bug-hunter",
                    "topic_id": "dup-bug",
                    "owner_github": "bob",
                    "hypothesis": "Null pointer in parser",
                    "reason": "Covered by upstream #999",
                    "revisit_conditions": "If #999 closes unmerged",
                    "tokens_used": 400,
                },
            )
            append_fact_to_stream(repo, "streams/bob", de)

            pr = make_fact(
                actor="contributor:alice",
                kind="observation",
                fact_type="upstream_pr_linked",
                scope="mission/oss-bug-hunter",
                summary="Linked PR",
                timestamp="2026-12-03T12:15:00+00:00",
                data={
                    "mission_id": "oss-bug-hunter",
                    "repo": "sgl-project/sglang",
                    "pr_number": 99999,
                    "pr_url": "https://github.com/sgl-project/sglang/pull/99999",
                    "pr_title": "[Fix] example",
                    "pr_state": "open",
                    "pr_author": "alice",
                    "explorers": ["alice"],
                    "verifiers": ["bob"],
                },
            )
            append_fact_to_stream(repo, "streams/alice", pr)

            ok, _ = write_or_check_views(repo, check=False)
            self.assertTrue(ok)
            ok_chk, drifted = write_or_check_views(repo, check=True)
            self.assertTrue(ok_chk, drifted)

            showcase = (repo / "views" / "SHOWCASE.md").read_text(encoding="utf-8")
            lb = (repo / "views" / "LEADERBOARD.md").read_text(encoding="utf-8")
            de_md = (repo / "views" / "DEAD_ENDS.md").read_text(encoding="utf-8")

            self.assertIn("`open`", showcase)
            self.assertIn("E: `@alice` / V: `@bob`", showcase)
            self.assertIn("1000.0` -> `25000.0", showcase)
            self.assertIn("`@alice`", lb)
            self.assertIn("`@bob`", lb)
            self.assertIn("Covered by upstream #999", de_md)


if __name__ == "__main__":
    unittest.main()
