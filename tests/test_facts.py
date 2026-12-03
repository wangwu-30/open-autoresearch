"""Tests for Fact v2 schema validation, append-only diffs, stream isolation, and protected paths."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from core.contracts import check_fact_schema, make_fact
from core.facts import append_fact_to_stream, check_diff, check_protected_paths, validate_files

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")
    (root / "definitions").mkdir(parents=True, exist_ok=True)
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
            "scopes": ["mission/oss-bug-hunter"],
        },
    }
    scopes = {"infra": "infra", "mission/oss-bug-hunter": "oss"}
    (root / "definitions" / "actors.json").write_text(json.dumps(actors), encoding="utf-8")
    (root / "definitions" / "scopes.json").write_text(json.dumps(scopes), encoding="utf-8")
    (root / "missions" / "demo" / "evaluators").mkdir(parents=True, exist_ok=True)
    (root / "missions" / "demo" / "evaluators" / "eval.py").write_text("print('ok')\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")


class TestFacts(unittest.TestCase):
    def test_seed_facts_valid(self) -> None:
        seed = REPO_ROOT / "facts" / "human" / "maintainers" / "2026" / "12" / "03.jsonl"
        n_err, errs, count = validate_files([seed])
        self.assertEqual(n_err, 0, errs)
        self.assertEqual(count, 12)

    def test_reject_non_human_decision_and_secrets(self) -> None:
        bad_decision = {
            "schema_version": 2,
            "id": "11111111-1111-4111-8111-111111111111",
            "timestamp": "2026-12-03T10:00:00+00:00",
            "actor": "contributor:alice",
            "kind": "decision",
            "type": "project_charter",
            "scope": "infra",
            "summary": "Agents cannot make decisions",
            "data": {},
        }
        errs = check_fact_schema(bad_decision)
        self.assertTrue(any("human actor" in e for e in errs))

        synthetic_secret = "sk-" + "1234567890" + "abcdefghij123456"
        secret_obs = {
            "schema_version": 2,
            "id": "22222222-2222-4222-8222-222222222222",
            "timestamp": "2026-12-03T10:00:00+00:00",
            "actor": "contributor:alice",
            "kind": "observation",
            "type": "dead_end_recorded",
            "scope": "mission/oss-bug-hunter",
            "summary": "leaked key",
            "data": {"note": synthetic_secret},
        }
        errs2 = check_fact_schema(secret_obs)
        self.assertTrue(any("secret" in e for e in errs2))

    def test_append_only_cross_actor_and_date_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)

            f1 = make_fact(
                actor="contributor:alice",
                kind="observation",
                fact_type="claim_started",
                scope="mission/oss-bug-hunter",
                summary="Alice started topic",
                timestamp="2026-12-03T12:00:00+00:00",
                data={"mission_id": "oss-bug-hunter", "topic_id": "t1"},
            )
            res = append_fact_to_stream(repo, "streams/alice", f1)
            c1 = res["commit"]

            n_err, errs, _ = check_diff(repo, "0" * 40, c1, "streams/alice", registry_rev="main")
            self.assertEqual(n_err, 0, errs)

            # Rewrite existing line on streams/alice -> rejected
            _git(repo, "checkout", "-b", "bad-rewrite", c1)
            target = repo / "facts" / "contributors" / "alice" / "2026" / "12" / "03.jsonl"
            target.write_text('{"rewritten": true}\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "rewrite")
            c_rewritten = _git(repo, "rev-parse", "HEAD")
            n_err, errs, _ = check_diff(repo, c1, c_rewritten, "streams/alice", registry_rev="main")
            self.assertGreater(n_err, 0)
            self.assertTrue(any("changed or removed" in e for e in errs))

            # Cross-actor path write -> rejected
            _git(repo, "checkout", "-b", "bad-actor-path", c1)
            bob_path = repo / "facts" / "contributors" / "bob" / "2026" / "12" / "03.jsonl"
            bob_path.parent.mkdir(parents=True, exist_ok=True)
            bob_path.write_text(json.dumps(f1) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "cross actor")
            c_cross = _git(repo, "rev-parse", "HEAD")
            n_err, errs, _ = check_diff(repo, c1, c_cross, "streams/alice", registry_rev="main")
            self.assertGreater(n_err, 0)
            self.assertTrue(any("may only write under" in e for e in errs))

            # Date mismatch -> rejected
            _git(repo, "checkout", "-b", "bad-date", c1)
            wrong_date = repo / "facts" / "contributors" / "alice" / "2026" / "12" / "04.jsonl"
            wrong_date.write_text(json.dumps(f1) + "\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "date mismatch")
            c_date = _git(repo, "rev-parse", "HEAD")
            n_err, errs, _ = check_diff(repo, c1, c_date, "streams/alice", registry_rev="main")
            self.assertGreater(n_err, 0)
            self.assertTrue(any("timestamp date differs" in e for e in errs))

    def test_protected_paths_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_repo(repo)
            base = _git(repo, "rev-parse", "HEAD")
            eval_file = repo / "missions" / "demo" / "evaluators" / "eval.py"
            eval_file.write_text("print('tampered')\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "tamper evaluator")
            head = _git(repo, "rev-parse", "HEAD")
            hits = check_protected_paths(repo, base, head)
            self.assertIn("missions/demo/evaluators/eval.py", hits)


if __name__ == "__main__":
    unittest.main()
