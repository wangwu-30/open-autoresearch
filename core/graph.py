"""L3 durable SQLite-backed autonomous research graph controller."""
from __future__ import annotations

import fcntl
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from adapters.cli_adapter import run_adapter
from core.budget import BudgetGuard, BudgetPolicy, extract_authoritative_usage
from core.contracts import SLUG_RE, make_fact, sha256_bytes, utc_now
from core.facts import append_fact_to_stream, load_registry
from core.lease import acquire_claim, list_claims, release_claim
from core.runner import (
    _resolve_actor_and_stream,
    load_mission_pack,
    prepare_pr_bundle,
    run_frozen_evaluator,
    verify_candidate,
)
from core.verify_gate import freeze_artifact_manifest, verify_manifest_unchanged
from core.views import collect_committed_facts

DEFAULT_EDGES: Dict[str, Dict[str, Optional[str]]] = {
    "discover": {
        "topic_selected": "explore",
        "verify_selected": "verify",
        "no_candidate": "discover",
        "claim_collision": "discover",
    },
    "explore": {
        "candidate_ready": "verify",
        "dead_end": "discover",
        "resource_blocked": "discover",
        "needs_retry": "explore",
    },
    "verify": {
        "passed": "package",
        "failed": "explore",
        "invalidated": "discover",
        "awaiting_peer_verify": "discover",
        "resource_blocked": "discover",
    },
    "package": {
        "completed": "discover",
        "waiting_human": None,
    },
}


def graph_dir(repo: Path, mission_id: str) -> Path:
    return Path(repo).resolve() / ".local" / "graph" / mission_id


def _new_node(
    db: sqlite3.Connection,
    mission_id: str,
    stage: str,
    iteration: int,
    *,
    topic_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    hypothesis: Optional[str] = None,
    predecessor_id: Optional[str] = None,
) -> str:
    node_id = uuid.uuid4().hex[:16]
    db.execute(
        """
        INSERT INTO nodes(
            id, mission_id, stage, iteration, status, created_at,
            topic_id, candidate_id, hypothesis, predecessor_id
        ) VALUES(?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
        """,
        (node_id, mission_id, stage, iteration, utc_now(), topic_id, candidate_id, hypothesis, predecessor_id),
    )
    return node_id


def _record_event(db: sqlite3.Connection, kind: str, data: Dict[str, Any]) -> None:
    db.execute(
        "INSERT INTO events(id, created_at, kind, data) VALUES(?, ?, ?, ?)",
        (uuid.uuid4().hex, utc_now(), kind, json.dumps(data, ensure_ascii=False)),
    )


@contextmanager
def open_graph_db(repo: Path, mission_id: str) -> Iterator[sqlite3.Connection]:
    """Open per-mission WAL SQLite state database and initialize root discover node if empty."""
    gdir = graph_dir(repo, mission_id)
    gdir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(gdir / "state.sqlite3", timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes(
            id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            iteration INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            run_id TEXT UNIQUE,
            topic_id TEXT,
            candidate_id TEXT,
            hypothesis TEXT,
            result TEXT,
            error TEXT,
            predecessor_id TEXT
        );
        CREATE TABLE IF NOT EXISTS state(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            desired_mode TEXT NOT NULL,
            current_node_id TEXT NOT NULL,
            last_stop_reason TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events(
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            data TEXT NOT NULL
        );
        """
    )
    try:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM state").fetchone():
            root_node = _new_node(db, mission_id, "discover", 1)
            db.execute(
                "INSERT INTO state(singleton, desired_mode, current_node_id, last_stop_reason, updated_at) VALUES(1, 'stopped', ?, NULL, ?)",
                (root_node, utc_now()),
            )
            _record_event(db, "graph_initialized", {"mission_id": mission_id, "node_id": root_node})
        db.commit()
        yield db
    finally:
        if db.in_transaction:
            db.rollback()
        db.close()


def _sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-")
    if not cleaned or not SLUG_RE.match(cleaned):
        return f"topic-{uuid.uuid4().hex[:8]}"
    return cleaned[:96]


def _resolve_stage_role(
    profile: Optional[Dict[str, Any]],
    stage: str,
    role_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve driver/vendor/model for a stage; returns None for unconfigured verify role."""
    if role_overrides and stage in role_overrides:
        cfg = role_overrides[stage]
        if cfg is None:
            return None
        return dict(cfg)

    prof = profile or {}
    roles = prof.get("roles") or {}
    if stage in roles and isinstance(roles[stage], dict):
        cfg = roles[stage]
        model = cfg.get("resolved_model")
        vendor = cfg.get("vendor")
        if model and vendor:
            return {
                "driver": cfg.get("adapter") or cfg.get("driver") or prof.get("adapter", "codex"),
                "vendor": vendor,
                "resolved_model": model,
                "executable": cfg.get("executable") or prof.get("executable"),
            }

    if stage == "verify":
        return None

    model = prof.get("resolved_model")
    vendor = prof.get("vendor")
    if not model or not vendor:
        return None
    return {
        "driver": prof.get("adapter", "codex"),
        "vendor": vendor,
        "resolved_model": model,
        "executable": prof.get("executable"),
    }


def _fetch_remote_streams(repo: Path, remote: Optional[str]) -> None:
    if not remote:
        return
    import subprocess

    subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo),
            "fetch",
            "--no-tags",
            remote,
            "+refs/heads/streams/*:refs/remotes/" + remote + "/streams/*",
        ],
        capture_output=True,
        check=False,
    )


def _extract_stage_payload(ares: Any, node_dir: Path) -> Dict[str, Any]:
    """Extract structured stage output from mock payload, node result.json, or stdout JSON."""
    if isinstance(ares.payload, dict) and ares.payload.get("outcome"):
        return dict(ares.payload)
    result_file = node_dir / "result.json"
    if result_file.is_file():
        return json.loads(result_file.read_text(encoding="utf-8"))
    stdout_text = ""
    if isinstance(ares.payload, dict):
        stdout_text = str(ares.payload.get("stdout") or "").strip()
    if stdout_text:
        fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stdout_text, re.DOTALL)
        candidate_text = fence.group(1) if fence else stdout_text
        try:
            parsed = json.loads(candidate_text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            for line in reversed(stdout_text.splitlines()):
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        pass
    return {}


def build_search_context(
    db: sqlite3.Connection,
    repo: Path,
    mission_id: str,
    *,
    remote: Optional[str] = "origin",
    verifier_actor: Optional[str] = None,
    verifier_vendor: Optional[str] = None,
    allow_same_actor_cross_vendor: bool = False,
    mission_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble search history, dead ends, active claims, unverified peer candidates, and incumbent score."""
    counts = dict.fromkeys(DEFAULT_EDGES, 0)
    for row in db.execute("SELECT stage, count(*) AS total FROM nodes WHERE status='completed' GROUP BY stage"):
        if row["stage"] in counts:
            counts[row["stage"]] = row["total"]

    streak = 0
    for row in db.execute(
        "SELECT stage, result FROM nodes WHERE status IN ('completed', 'waiting_human') ORDER BY rowid DESC"
    ):
        if row["stage"] != "discover" or not row["result"]:
            break
        res_obj = json.loads(row["result"])
        if res_obj.get("outcome") != "no_candidate":
            break
        streak += 1

    recent_discoveries = []
    for row in db.execute(
        "SELECT id, iteration, topic_id, result FROM nodes WHERE stage='discover' AND result IS NOT NULL ORDER BY rowid DESC LIMIT 6"
    ):
        res_obj = json.loads(row["result"])
        recent_discoveries.append(
            {
                "node_id": row["id"],
                "iteration": row["iteration"],
                "topic_id": row["topic_id"],
                "outcome": res_obj.get("outcome"),
                "summary": str(res_obj.get("summary", ""))[:800],
            }
        )

    _fetch_remote_streams(repo, remote)
    facts = collect_committed_facts(repo)

    dead_ends = []
    candidates: List[Dict[str, Any]] = []
    verifications_passed_or_rejected = set()

    for f in facts:
        ftype = f.get("type")
        d = f.get("data", {})
        if d.get("mission_id") != mission_id:
            continue
        if ftype == "dead_end_recorded":
            dead_ends.append(
                {
                    "topic_id": d.get("topic_id"),
                    "hypothesis": d.get("hypothesis"),
                    "reason": d.get("reason"),
                    "revisit_conditions": d.get("revisit_conditions"),
                }
            )
        elif ftype == "candidate_produced":
            candidates.append(f)
        elif ftype == "verification_recorded":
            verifications_passed_or_rejected.add((d.get("candidate_id"), d.get("artifact_sha256")))

    unverified_candidates = []
    for cf in candidates:
        cd = cf.get("data", {})
        key = (cd.get("candidate_id"), cd.get("artifact_sha256"))
        if key in verifications_passed_or_rejected:
            continue
        if verifier_vendor and str(cd.get("vendor", "")).lower() == verifier_vendor.lower():
            continue
        if verifier_actor and not allow_same_actor_cross_vendor and cf.get("actor") == verifier_actor:
            continue
        unverified_candidates.append(
            {
                "candidate_id": cd.get("candidate_id"),
                "topic_id": cd.get("topic_id"),
                "owner_github": cd.get("owner_github"),
                "author_actor": cf.get("actor"),
                "author_vendor": cd.get("vendor"),
                "artifact_dir": cd.get("artifact_dir"),
                "artifact_sha256": cd.get("artifact_sha256"),
                "is_peer": verifier_actor is not None and cf.get("actor") != verifier_actor,
            }
        )

    incumbent_best: Optional[Dict[str, Any]] = None
    if mission_cfg and mission_cfg.get("metric_name"):
        higher_is_better = bool(mission_cfg.get("higher_is_better", True))
        scored = [
            cf for cf in candidates
            if cf.get("data", {}).get("evaluator_passed") and cf.get("data", {}).get("candidate_score") is not None
        ]
        if scored:
            best_fact = (
                max(scored, key=lambda f: float(f["data"]["candidate_score"]))
                if higher_is_better
                else min(scored, key=lambda f: float(f["data"]["candidate_score"]))
            )
            bd = best_fact["data"]
            incumbent_best = {
                "candidate_id": bd.get("candidate_id"),
                "metric_name": bd.get("metric_name"),
                "candidate_score": bd.get("candidate_score"),
                "baseline_score": bd.get("baseline_score"),
                "owner_github": bd.get("owner_github"),
            }

    active_claims: List[str] = []
    if remote:
        try:
            for cl in list_claims(repo, remote=remote):
                if cl.get("mission_id") == mission_id and cl.get("status") == "active":
                    active_claims.append(str(cl["topic_id"]))
        except RuntimeError:
            pass

    collision_topics: List[str] = []
    for row in db.execute(
        "SELECT data FROM events WHERE kind='graph_claim_collision' ORDER BY sequence DESC LIMIT 20"
    ):
        ev = json.loads(row["data"])
        if ev.get("topic_id"):
            collision_topics.append(str(ev["topic_id"]))

    change_method = streak >= 2
    instruction = (
        "At least 2 consecutive no_candidate rounds: change search method now. "
        "Review recent_discoveries and dead_ends, pick an unexplored code path or hypothesis, "
        "and define a concrete discriminating experiment."
        if change_method
        else "Pick an un-claimed topic not in dead_ends or active_remote_claims, with a falsifiable hypothesis."
    )

    return {
        "mission_id": mission_id,
        "no_candidate_streak": streak,
        "change_search_method": change_method,
        "instruction": instruction,
        "stage_completed_counts": counts,
        "recent_discoveries": recent_discoveries,
        "dead_ends": dead_ends[-25:],
        "active_remote_claims": sorted(set(active_claims + collision_topics)),
        "unverified_candidates": unverified_candidates,
        "incumbent_best": incumbent_best,
    }


def graph_status(repo: Path, mission_id: str) -> Dict[str, Any]:
    """Return durable graph status, current node, and recent events."""
    with open_graph_db(repo, mission_id) as db:
        st = dict(db.execute("SELECT * FROM state WHERE singleton=1").fetchone())
        cur = dict(db.execute("SELECT * FROM nodes WHERE id=?", (st["current_node_id"],)).fetchone())
        counts = dict(db.execute("SELECT status, count(*) FROM nodes GROUP BY status").fetchall())
        return {
            "mission_id": mission_id,
            "desired_mode": st["desired_mode"],
            "last_stop_reason": st["last_stop_reason"],
            "updated_at": st["updated_at"],
            "current_node": {
                "id": cur["id"],
                "stage": cur["stage"],
                "iteration": cur["iteration"],
                "status": cur["status"],
                "topic_id": cur["topic_id"],
                "candidate_id": cur["candidate_id"],
                "error": cur["error"],
            },
            "node_status_counts": counts,
            "search_progress": {
                "stage_completed_counts": {
                    row["stage"]: row["c"]
                    for row in db.execute("SELECT stage, count(*) AS c FROM nodes WHERE status='completed' GROUP BY stage")
                }
            },
        }


def graph_control(repo: Path, mission_id: str, action: str) -> Dict[str, Any]:
    """Update persistent desired_mode ('pause' | 'resume' | 'stop') at node boundary."""
    mapping = {"pause": "paused", "resume": "running", "stop": "stopped"}
    if action not in mapping:
        raise ValueError(f"Unsupported graph control action: {action!r}")
    target_mode = mapping[action]
    with open_graph_db(repo, mission_id) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE state SET desired_mode=?, updated_at=?, last_stop_reason=CASE WHEN ?='running' THEN NULL ELSE last_stop_reason END WHERE singleton=1",
            (target_mode, utc_now(), target_mode),
        )
        _record_event(db, f"graph_{action}", {"mission_id": mission_id, "desired_mode": target_mode})
        db.commit()
    return graph_status(repo, mission_id)


def graph_recover(repo: Path, mission_id: str, reason: str) -> Dict[str, Any]:
    """Safely park a waiting_error or waiting_human node (preserving evidence) and queue a fresh discover node."""
    with open_graph_db(repo, mission_id) as db:
        db.execute("BEGIN IMMEDIATE")
        st = dict(db.execute("SELECT * FROM state WHERE singleton=1").fetchone())
        cur = dict(db.execute("SELECT * FROM nodes WHERE id=?", (st["current_node_id"],)).fetchone())
        if cur["status"] not in ("waiting_error", "waiting_human"):
            db.rollback()
            raise RuntimeError(f"Cannot recover node {cur['id']} in status {cur['status']!r}")
        db.execute(
            "UPDATE nodes SET status='recovered_parked', finished_at=? WHERE id=?",
            (utc_now(), cur["id"]),
        )
        successor = _new_node(db, mission_id, "discover", cur["iteration"] + 1, predecessor_id=cur["id"])
        db.execute(
            "UPDATE state SET current_node_id=?, last_stop_reason=NULL, updated_at=? WHERE singleton=1",
            (successor, utc_now()),
        )
        _record_event(
            db,
            "graph_node_recovered",
            {"parked_node_id": cur["id"], "successor_node_id": successor, "reason": reason},
        )
        db.commit()
    return graph_status(repo, mission_id)


class GraphController:
    """Per-mission locked autonomous research graph controller."""

    def __init__(
        self,
        *,
        repo: Path,
        mission_id: str,
        github_handle: str,
        worker_id: str,
        actor_name: Optional[str] = None,
        profile: Optional[Dict[str, Any]] = None,
        role_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        remote: Optional[str] = "origin",
        mode: str = "auto",
        prefer_peer_verify: bool = True,
        block_on_human_review: bool = False,
        allow_same_actor_cross_vendor: bool = False,
        max_verify_failures: int = 2,
        ttl_seconds: int = 1800,
        quota_snapshot: Optional[Dict[str, Any]] = None,
        mock_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        if mode not in ("auto", "explore", "verify"):
            raise ValueError(f"Invalid graph mode: {mode!r}")
        self.repo = Path(repo).resolve()
        self.mission_id = mission_id
        self.github_handle = github_handle
        self.worker_id = worker_id
        self.actor_name = actor_name
        self.profile = profile or {}
        self.role_overrides = role_overrides
        self.remote = remote
        self.mode = mode
        self.prefer_peer_verify = prefer_peer_verify
        self.block_on_human_review = block_on_human_review
        self.allow_same_actor_cross_vendor = allow_same_actor_cross_vendor
        self.max_verify_failures = max_verify_failures
        self.ttl_seconds = ttl_seconds
        self.quota_snapshot = quota_snapshot
        self.mock_handler = mock_handler
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self.mission_pack = load_mission_pack(self.repo, self.mission_id)
        self.mission_cfg = self.mission_pack["config"]
        self.policy = budget_policy or (
            BudgetPolicy.from_dict(self.profile["budget"])
            if self.profile.get("budget")
            else BudgetPolicy.from_dict(self.mission_cfg.get("default_budget"))
        )
        self.guard = BudgetGuard(self.policy, self.repo / ".local" / "budget-ledger.jsonl")
        self.actor, self.stream_branch = _resolve_actor_and_stream(self.repo, self.github_handle, self.actor_name)
        self._lock_fh = None

    def __enter__(self) -> "GraphController":
        with open_graph_db(self.repo, self.mission_id):
            pass
        lock_path = graph_dir(self.repo, self.mission_id) / ".graph.lock"
        self._lock_fh = lock_path.open("a", encoding="utf-8")
        try:
            fcntl.flock(self._lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_fh.close()
            self._lock_fh = None
            raise RuntimeError(f"Another graph controller already holds {lock_path}") from exc
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._lock_fh is not None:
            self._lock_fh.close()
            self._lock_fh = None

    def _now(self) -> datetime:
        return self.now_fn()

    def _hold_error(self, db: sqlite3.Connection, node: Dict[str, Any], message: str) -> Dict[str, Any]:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE nodes SET status='waiting_error', finished_at=?, error=? WHERE id=?",
            (utc_now(self._now()), message, node["id"]),
        )
        _record_event(db, "graph_node_error", {"node_id": node["id"], "stage": node["stage"], "error": message})
        db.commit()
        return {"status": "waiting_error", "node_id": node["id"], "stage": node["stage"], "error": message}

    def _complete_and_advance(
        self,
        db: sqlite3.Connection,
        node: Dict[str, Any],
        run_id: str,
        outcome: str,
        result_payload: Dict[str, Any],
        *,
        next_topic_id: Optional[str] = None,
        next_candidate_id: Optional[str] = None,
        next_hypothesis: Optional[str] = None,
        waiting_human: bool = False,
    ) -> Dict[str, Any]:
        next_stage = DEFAULT_EDGES[node["stage"]][outcome]
        node_status = "waiting_human" if waiting_human else "completed"
        full_result = {
            "node_id": node["id"],
            "stage": node["stage"],
            "outcome": outcome,
            "next_stage": next_stage,
            **result_payload,
        }
        ndir = graph_dir(self.repo, self.mission_id) / "nodes" / node["id"]
        ndir.mkdir(parents=True, exist_ok=True)
        (ndir / "result.json").write_text(json.dumps(full_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE nodes SET status=?, finished_at=?, run_id=?, result=?, error=NULL WHERE id=?",
            (node_status, utc_now(self._now()), run_id, json.dumps(full_result, ensure_ascii=False), node["id"]),
        )
        _record_event(
            db,
            "graph_node_completed",
            {
                "node_id": node["id"],
                "stage": node["stage"],
                "iteration": node["iteration"],
                "outcome": outcome,
                "next_stage": next_stage,
                "topic_id": next_topic_id or node.get("topic_id"),
                "candidate_id": next_candidate_id or node.get("candidate_id"),
            },
        )
        successor_id = None
        if not waiting_human and next_stage is not None:
            restart = next_stage == "discover"
            next_iter = node["iteration"] + (1 if restart else 0)
            successor_id = _new_node(
                db,
                self.mission_id,
                next_stage,
                next_iter,
                topic_id=None if restart else (next_topic_id or node.get("topic_id")),
                candidate_id=None if restart else (next_candidate_id or node.get("candidate_id")),
                hypothesis=None if restart else (next_hypothesis or node.get("hypothesis")),
                predecessor_id=node["id"],
            )
            db.execute(
                "UPDATE state SET current_node_id=?, updated_at=? WHERE singleton=1",
                (successor_id, utc_now(self._now())),
            )
        db.commit()
        return {
            "status": node_status,
            "node_id": node["id"],
            "stage": node["stage"],
            "outcome": outcome,
            "next_stage": next_stage,
            "successor_node_id": successor_id,
            "result": full_result,
        }

    def _release_lease_safe(self, topic_id: Optional[str], outcome: str) -> None:
        if not self.remote or not topic_id:
            return
        try:
            release_claim(
                self.repo,
                self.mission_id,
                topic_id,
                self.worker_id,
                outcome=outcome,
                remote=self.remote,
                now=self._now(),
            )
        except RuntimeError:
            pass

    def _emit_dead_end_fact(
        self,
        *,
        topic_id: str,
        hypothesis: str,
        reason: str,
        revisit_conditions: str,
        run_id: str,
        tokens_used: int,
    ) -> Dict[str, Any]:
        fact = make_fact(
            actor=self.actor,
            kind="observation",
            fact_type="dead_end_recorded",
            scope=self.mission_cfg["scope"],
            summary=f"[{self.mission_id}/{topic_id}] Falsified/blocked: {reason}",
            subject=f"{self.mission_id}/{topic_id}",
            run_id=run_id,
            timestamp=utc_now(self._now()),
            data={
                "mission_id": self.mission_id,
                "topic_id": topic_id,
                "owner_github": self.github_handle,
                "worker_id": self.worker_id,
                "hypothesis": hypothesis,
                "reason": reason,
                "revisit_conditions": revisit_conditions,
                "tokens_used": tokens_used,
            },
        )
        return append_fact_to_stream(self.repo, self.stream_branch, fact, remote=self.remote)

    def _write_node_input(self, db: sqlite3.Connection, node: Dict[str, Any], payload: Dict[str, Any]) -> Path:
        ndir = graph_dir(self.repo, self.mission_id) / "nodes" / node["id"]
        ndir.mkdir(parents=True, exist_ok=True)
        inp = ndir / "input.json"
        if not inp.exists():
            pred = None
            if node.get("predecessor_id"):
                row = db.execute("SELECT id, stage, result FROM nodes WHERE id=?", (node["predecessor_id"],)).fetchone()
                if row:
                    pred = {
                        "node_id": row["id"],
                        "stage": row["stage"],
                        "result": json.loads(row["result"]) if row["result"] else None,
                    }
            full_inp = {
                "schema_version": 1,
                "node": node,
                "predecessor": pred,
                **payload,
            }
            inp.write_text(json.dumps(full_inp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return ndir

    def tick(self) -> Dict[str, Any]:
        """Execute exactly one durable graph node transition."""
        now_dt = self._now()
        with open_graph_db(self.repo, self.mission_id) as db:
            st = dict(db.execute("SELECT * FROM state WHERE singleton=1").fetchone())
            if st["desired_mode"] != "running":
                return {"status": st["desired_mode"], "reason": st.get("last_stop_reason") or "not_running"}

            node = dict(db.execute("SELECT * FROM nodes WHERE id=?", (st["current_node_id"],)).fetchone())
            if node["status"] in ("waiting_human", "waiting_error"):
                return {"status": node["status"], "node_id": node["id"], "error": node["error"]}

            stage = node["stage"]
            if stage != "package":
                admitted, deny_reason = self.guard.check_admission(quota_snapshot=self.quota_snapshot, now=now_dt)
                if not admitted:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "UPDATE state SET desired_mode='paused', last_stop_reason=?, updated_at=? WHERE singleton=1",
                        (deny_reason, utc_now(now_dt)),
                    )
                    _record_event(
                        db,
                        "graph_budget_stopped",
                        {"node_id": node["id"], "stage": stage, "reason": deny_reason},
                    )
                    db.commit()
                    return {"status": "budget_stopped", "reason": deny_reason, "node_id": node["id"]}

            if stage == "discover":
                return self._tick_discover(db, node)
            if stage == "explore":
                return self._tick_explore(db, node)
            if stage == "verify":
                return self._tick_verify(db, node)
            if stage == "package":
                return self._tick_package(db, node)
            return self._hold_error(db, node, f"Unknown graph stage: {stage!r}")

    def _tick_discover(self, db: sqlite3.Connection, node: Dict[str, Any]) -> Dict[str, Any]:
        now_dt = self._now()
        verifier_role = _resolve_stage_role(self.profile, "verify", self.role_overrides)
        ctx = build_search_context(
            db,
            self.repo,
            self.mission_id,
            remote=self.remote,
            verifier_actor=self.actor if verifier_role else None,
            verifier_vendor=verifier_role["vendor"] if verifier_role else None,
            allow_same_actor_cross_vendor=self.allow_same_actor_cross_vendor,
            mission_cfg=self.mission_cfg,
        )

        # Deterministic peer verification selection (zero discovery tokens spent).
        if self.mode == "verify" or (self.mode == "auto" and self.prefer_peer_verify and verifier_role):
            eligible_cands = [
                c for c in ctx["unverified_candidates"]
                if (self.mode == "verify" or c.get("is_peer"))
            ]
            for cand in eligible_cands:
                cand_id = str(cand["candidate_id"])
                verify_topic = _sanitize_slug(f"verify-{cand_id}")
                if self.remote:
                    cl = acquire_claim(
                        self.repo,
                        self.mission_id,
                        verify_topic,
                        self.worker_id,
                        ttl_seconds=self.ttl_seconds,
                        remote=self.remote,
                        run_id=f"graph-{node['id']}",
                        now=now_dt,
                    )
                    if not cl["acquired"]:
                        continue
                run_id = f"graph-disc-{uuid.uuid4().hex[:10]}"
                self._write_node_input(db, node, {"search_context": ctx, "selected_peer_candidate": cand})
                return self._complete_and_advance(
                    db,
                    node,
                    run_id,
                    "verify_selected",
                    {
                        "candidate_id": cand_id,
                        "topic_id": verify_topic,
                        "summary": f"Selected unverified peer candidate {cand_id} for cross-vendor verification.",
                        "artifact_dir": cand.get("artifact_dir"),
                        "from_peer_verify_queue": True,
                    },
                    next_topic_id=verify_topic,
                    next_candidate_id=cand_id,
                )
            if self.mode == "verify":
                return {"status": "idle_no_verify_work", "node_id": node["id"], "stage": "discover"}

        role = _resolve_stage_role(self.profile, "discover", self.role_overrides)
        if not role:
            return self._hold_error(db, node, "No discover model configured in profile or overrides")

        run_id = f"graph-disc-{uuid.uuid4().hex[:10]}"
        ndir = self._write_node_input(db, node, {"search_context": ctx, "role": role})
        ws = ndir / "workspace"
        art = ndir / "artifact"
        ws.mkdir(parents=True, exist_ok=True)
        art.mkdir(parents=True, exist_ok=True)

        self.guard.record_admission(run_id, self.mission_id, f"discover-{node['iteration']}", now=now_dt)
        prompt = (
            f"# Autonomous Discovery: {self.mission_id} (Iteration {node['iteration']})\n\n"
            f"{self.mission_pack['mission_md']}\n\n"
            f"## Search Context\n```json\n{json.dumps(ctx, ensure_ascii=False, indent=2)}\n```\n\n"
            f"## Output Contract\n"
            f"Write JSON to `{ndir / 'result.json'}` (or stdout) with keys:\n"
            f"- `outcome`: `topic_selected` or `no_candidate`\n"
            f"- `topic_id`: short safe slug `[A-Za-z0-9._-]+` (when `topic_selected`)\n"
            f"- `hypothesis`: falsifiable hypothesis + next experiment\n"
            f"- `summary`: concise rationale\n"
        )
        ares = run_adapter(
            driver=role["driver"],
            vendor=role["vendor"],
            resolved_model=role["resolved_model"],
            role="discover",
            workspace=ws,
            artifact_dir=art,
            prompt=prompt,
            executable=role.get("executable"),
            mock_handler=self.mock_handler,
            context={"stage": "discover", "mission_id": self.mission_id, "node_id": node["id"], "search_context": ctx},
        )
        self.guard.record_turn(
            run_id,
            ares.usage,
            blocker_fingerprint=ares.blocker_fingerprint,
            status=ares.status,
            now=self._now(),
        )
        if ares.status != "completed":
            self.guard.record_run_outcome(run_id, "abnormal", now=self._now())
            return self._hold_error(db, node, f"discover adapter failed ({ares.status}): {ares.summary}")

        self.guard.record_run_outcome(run_id, "completed", now=self._now())
        payload = _extract_stage_payload(ares, ndir)
        outcome = payload.get("outcome", "no_candidate")
        if outcome != "topic_selected" or not payload.get("topic_id"):
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "no_candidate",
                {"summary": payload.get("summary") or ares.summary or "No candidate selected."},
            )

        topic_id = _sanitize_slug(str(payload["topic_id"]))
        hypothesis = str(payload.get("hypothesis") or payload.get("summary") or topic_id)
        if self.remote:
            cl = acquire_claim(
                self.repo,
                self.mission_id,
                topic_id,
                self.worker_id,
                ttl_seconds=self.ttl_seconds,
                remote=self.remote,
                run_id=run_id,
                now=self._now(),
            )
            if not cl["acquired"]:
                db.execute("BEGIN IMMEDIATE")
                _record_event(
                    db,
                    "graph_claim_collision",
                    {"node_id": node["id"], "topic_id": topic_id, "reason": cl["reason"]},
                )
                db.commit()
                return self._complete_and_advance(
                    db,
                    node,
                    run_id,
                    "claim_collision",
                    {
                        "topic_id": topic_id,
                        "reason": cl["reason"],
                        "summary": f"Topic {topic_id} already claimed ({cl['reason']}); pivoting.",
                    },
                )

        return self._complete_and_advance(
            db,
            node,
            run_id,
            "topic_selected",
            {"topic_id": topic_id, "hypothesis": hypothesis, "summary": payload.get("summary") or hypothesis},
            next_topic_id=topic_id,
            next_hypothesis=hypothesis,
        )

    def _tick_explore(self, db: sqlite3.Connection, node: Dict[str, Any]) -> Dict[str, Any]:
        now_dt = self._now()
        role = _resolve_stage_role(self.profile, "explore", self.role_overrides)
        if not role:
            return self._hold_error(db, node, "No explore model configured in profile or overrides")

        topic_id = str(node.get("topic_id") or f"topic-{node['id'][:8]}")
        hypothesis = str(node.get("hypothesis") or topic_id)
        if self.remote:
            cl = acquire_claim(
                self.repo,
                self.mission_id,
                topic_id,
                self.worker_id,
                ttl_seconds=self.ttl_seconds,
                remote=self.remote,
                run_id=f"graph-{node['id']}",
                now=now_dt,
            )
            if not cl["acquired"]:
                return self._complete_and_advance(
                    db,
                    node,
                    f"graph-exp-{uuid.uuid4().hex[:10]}",
                    "dead_end",
                    {"topic_id": topic_id, "summary": f"Lost lease on {topic_id} ({cl['reason']})."},
                )

        run_id = f"graph-exp-{uuid.uuid4().hex[:10]}"
        ctx = build_search_context(db, self.repo, self.mission_id, remote=None, mission_cfg=self.mission_cfg)
        ndir = self._write_node_input(db, node, {"search_context": ctx, "role": role})
        ws = ndir / "workspace"
        art = ndir / "artifact"
        ws.mkdir(parents=True, exist_ok=True)
        art.mkdir(parents=True, exist_ok=True)

        pred_feedback = ""
        if node.get("predecessor_id"):
            row = db.execute("SELECT stage, result FROM nodes WHERE id=?", (node["predecessor_id"],)).fetchone()
            if row and row["result"] and row["stage"] in ("explore", "verify"):
                pred_feedback = row["result"]

        self.guard.record_admission(run_id, self.mission_id, topic_id, now=now_dt)
        prompt = (
            f"# Explore: {self.mission_id} / {topic_id}\n\n"
            f"## Hypothesis\n{hypothesis}\n\n"
            f"{self.mission_pack['mission_md']}\n\n"
            f"## Artifact Directory\nWrite candidate deliverables to: `{art}`\n"
        )
        if pred_feedback:
            prompt += f"\n## Feedback From Prior Attempt / Verifier\n```json\n{pred_feedback}\n```\n"

        ares = run_adapter(
            driver=role["driver"],
            vendor=role["vendor"],
            resolved_model=role["resolved_model"],
            role="explore",
            workspace=ws,
            artifact_dir=art,
            prompt=prompt,
            executable=role.get("executable"),
            mock_handler=self.mock_handler,
            context={
                "stage": "explore",
                "mission_id": self.mission_id,
                "topic_id": topic_id,
                "hypothesis": hypothesis,
                "node_id": node["id"],
                "predecessor_feedback": pred_feedback,
                "search_context": ctx,
            },
        )
        parsed_usage = extract_authoritative_usage(ares.usage)
        tokens_used = parsed_usage["tokens_total"] or 0
        is_retry = bool(pred_feedback)
        budget_ok, stop_reason = self.guard.record_turn(
            run_id,
            ares.usage,
            blocker_fingerprint=ares.blocker_fingerprint,
            status=ares.status,
            is_fix_attempt=is_retry,
            now=self._now(),
        )
        payload = _extract_stage_payload(ares, ndir)

        if ares.outcome_kind == "dead_end" or payload.get("outcome") in ("dead_end", "resource_blocked"):
            out_name = "resource_blocked" if payload.get("outcome") == "resource_blocked" else "dead_end"
            reason = str(payload.get("reason") or ares.summary or "Hypothesis falsified")
            self._emit_dead_end_fact(
                topic_id=topic_id,
                hypothesis=str(payload.get("hypothesis") or hypothesis),
                reason=reason,
                revisit_conditions=str(payload.get("revisit_conditions") or "New upstream evidence"),
                run_id=run_id,
                tokens_used=tokens_used,
            )
            self.guard.record_run_outcome(run_id, "completed", now=self._now())
            self._release_lease_safe(topic_id, out_name)
            return self._complete_and_advance(db, node, run_id, out_name, {"topic_id": topic_id, "summary": reason})

        if ares.status != "completed":
            self.guard.record_run_outcome(run_id, "abnormal", now=self._now())
            self._release_lease_safe(topic_id, "error")
            return self._hold_error(db, node, f"explore adapter failed ({ares.status}): {ares.summary}")

        manifest = freeze_artifact_manifest(art)
        eval_out = run_frozen_evaluator(self.repo, self.mission_pack, art)
        verify_manifest_unchanged(art, manifest)

        if eval_out.get("passed"):
            candidate_id = f"cand-{uuid.uuid4().hex[:12]}"
            excl_hours = int(self.mission_cfg.get("owner_exclusive_hours", 72))
            excl_until = utc_now(self._now() + timedelta(hours=excl_hours))
            cand_data: Dict[str, Any] = {
                "mission_id": self.mission_id,
                "topic_id": topic_id,
                "candidate_id": candidate_id,
                "owner_github": self.github_handle,
                "worker_id": self.worker_id,
                "owner_exclusive_until": excl_until,
                "artifact_dir": str(art),
                "artifact_sha256": manifest["manifest_sha256"],
                "vendor": role["vendor"],
                "resolved_model": role["resolved_model"],
                "isolation_tier": ares.isolation_tier,
                "evaluator_sha256": eval_out["evaluator_sha256"],
                "evaluator_passed": True,
                "tokens_used": tokens_used,
            }
            for opt_k in ("metric_name", "baseline_score", "candidate_score", "improvement_ratio", "holdout_passed"):
                if opt_k in eval_out:
                    cand_data[opt_k] = eval_out[opt_k]

            cand_fact = make_fact(
                actor=self.actor,
                kind="observation",
                fact_type="candidate_produced",
                scope=self.mission_cfg["scope"],
                summary=f"[{self.mission_id}/{topic_id}] Produced evaluator-passing candidate {candidate_id}",
                subject=candidate_id,
                run_id=run_id,
                timestamp=utc_now(self._now()),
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
            append_fact_to_stream(self.repo, self.stream_branch, cand_fact, remote=self.remote)
            self.guard.record_run_outcome(run_id, "completed", now=self._now())
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "candidate_ready",
                {
                    "topic_id": topic_id,
                    "candidate_id": candidate_id,
                    "artifact_dir": str(art),
                    "artifact_sha256": manifest["manifest_sha256"],
                    "evaluator": eval_out,
                    "summary": f"Candidate {candidate_id} passed frozen evaluator.",
                },
                next_topic_id=topic_id,
                next_candidate_id=candidate_id,
                next_hypothesis=hypothesis,
            )

        # Evaluator failed -> retry inside iteration up to inner_max_fix_attempts if budget allows.
        explore_retries = db.execute(
            "SELECT count(*) FROM nodes WHERE iteration=? AND stage='explore' AND topic_id=? AND status='completed'",
            (node["iteration"], topic_id),
        ).fetchone()[0]
        if budget_ok and (explore_retries + 1) < max(1, self.policy.inner_max_fix_attempts):
            self.guard.record_run_outcome(run_id, "completed", now=self._now())
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "needs_retry",
                {
                    "topic_id": topic_id,
                    "evaluator": eval_out,
                    "summary": f"Evaluator rejected attempt {explore_retries + 1}; retrying with feedback.",
                },
                next_topic_id=topic_id,
                next_hypothesis=hypothesis,
            )

        reason = f"Evaluator failed after retries ({stop_reason or 'inner_fix_cap'})"
        self._emit_dead_end_fact(
            topic_id=topic_id,
            hypothesis=hypothesis,
            reason=reason,
            revisit_conditions="New implementation strategy or updated evaluator context",
            run_id=run_id,
            tokens_used=tokens_used,
        )
        self.guard.record_run_outcome(run_id, "abnormal" if not budget_ok else "completed", now=self._now())
        self._release_lease_safe(topic_id, "dead_end")
        if not budget_ok:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE state SET desired_mode='paused', last_stop_reason=?, updated_at=? WHERE singleton=1",
                (stop_reason, utc_now(self._now())),
            )
            db.commit()
        return self._complete_and_advance(
            db, node, run_id, "dead_end", {"topic_id": topic_id, "evaluator": eval_out, "summary": reason}
        )

    def _tick_verify(self, db: sqlite3.Connection, node: Dict[str, Any]) -> Dict[str, Any]:
        now_dt = self._now()
        cand_id = str(node.get("candidate_id") or "")
        topic_id = str(node.get("topic_id") or "")
        run_id = f"graph-ver-{uuid.uuid4().hex[:10]}"

        _fetch_remote_streams(self.repo, self.remote)
        facts = collect_committed_facts(self.repo)
        cand_fact = next(
            (f for f in facts if f.get("type") == "candidate_produced" and f.get("data", {}).get("candidate_id") == cand_id),
            None,
        )
        if cand_fact is None:
            return self._hold_error(db, node, f"Candidate {cand_id!r} missing from committed facts")

        cdata = cand_fact["data"]
        author_actor = cand_fact["actor"]
        author_vendor = str(cdata.get("vendor", ""))
        pred_result = {}
        if node.get("predecessor_id"):
            prow = db.execute("SELECT result FROM nodes WHERE id=?", (node["predecessor_id"],)).fetchone()
            if prow and prow["result"]:
                pred_result = json.loads(prow["result"])
        from_peer_queue = bool(pred_result.get("from_peer_verify_queue"))

        verifier_role = _resolve_stage_role(self.profile, "verify", self.role_overrides)
        compatible = (
            verifier_role is not None
            and verifier_role["vendor"].lower() != author_vendor.lower()
            and (author_actor != self.actor or self.allow_same_actor_cross_vendor)
        )
        if not compatible:
            self._release_lease_safe(topic_id, "awaiting_peer_verify")
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "awaiting_peer_verify",
                {
                    "candidate_id": cand_id,
                    "topic_id": topic_id,
                    "summary": f"No compatible cross-vendor verifier locally for {cand_id}; awaiting peer verify.",
                },
            )

        self._write_node_input(db, node, {"candidate": cdata, "role": verifier_role})
        self.guard.record_admission(run_id, self.mission_id, f"verify-{cand_id}", now=now_dt)

        art_dir = Path(str(pred_result.get("artifact_dir") or cdata["artifact_dir"]))
        ver_res = verify_candidate(
            repo=self.repo,
            candidate_id=cand_id,
            verifier_github=self.github_handle,
            driver=verifier_role["driver"],
            verifier_vendor=verifier_role["vendor"],
            verifier_model=verifier_role["resolved_model"],
            worker_id=self.worker_id,
            actor_name=self.actor_name,
            artifact_dir=art_dir,
            remote=self.remote,
            allow_same_actor_cross_vendor=self.allow_same_actor_cross_vendor,
            executable=verifier_role.get("executable"),
            mock_handler=self.mock_handler,
            now=now_dt,
        )
        v_tokens = ver_res["fact"]["data"].get("tokens_used", 0)
        self.guard.record_turn(run_id, {"total": v_tokens} if v_tokens else None, status="ok", now=self._now())
        self.guard.record_run_outcome(run_id, "completed", now=self._now())

        if from_peer_queue:
            self._release_lease_safe(topic_id, f"verified:{ver_res['status']}")

        if ver_res["status"] == "passed":
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "passed",
                {
                    "candidate_id": cand_id,
                    "topic_id": topic_id,
                    "verification_id": ver_res["fact"]["id"],
                    "summary": f"Independent verification passed for {cand_id}.",
                },
                next_topic_id=topic_id,
                next_candidate_id=cand_id,
            )

        if from_peer_queue:
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "invalidated",
                {
                    "candidate_id": cand_id,
                    "topic_id": topic_id,
                    "summary": f"Peer candidate {cand_id} rejected by independent verifier.",
                },
            )

        prev_verify_fails = db.execute(
            "SELECT count(*) FROM nodes WHERE iteration=? AND stage='verify' AND status='completed'",
            (node["iteration"],),
        ).fetchone()[0]
        if (prev_verify_fails + 1) < self.max_verify_failures:
            return self._complete_and_advance(
                db,
                node,
                run_id,
                "failed",
                {
                    "candidate_id": cand_id,
                    "topic_id": topic_id,
                    "notes": ver_res["fact"]["data"].get("notes"),
                    "summary": f"Verification rejected {cand_id}; routing back to explore.",
                },
                next_topic_id=topic_id,
            )

        reason = f"Verification failed {prev_verify_fails + 1} times for {topic_id}"
        self._emit_dead_end_fact(
            topic_id=topic_id,
            hypothesis=str(node.get("hypothesis") or topic_id),
            reason=reason,
            revisit_conditions="New root-cause evidence",
            run_id=run_id,
            tokens_used=v_tokens,
        )
        self._release_lease_safe(topic_id, "invalidated")
        return self._complete_and_advance(
            db,
            node,
            run_id,
            "invalidated",
            {"candidate_id": cand_id, "topic_id": topic_id, "summary": reason},
        )

    def _tick_package(self, db: sqlite3.Connection, node: Dict[str, Any]) -> Dict[str, Any]:
        cand_id = str(node.get("candidate_id") or "")
        topic_id = str(node.get("topic_id") or "")
        run_id = f"graph-pkg-{uuid.uuid4().hex[:10]}"

        bundle: Optional[Dict[str, Any]] = None
        if self.mission_cfg.get("requires_human_pr_review"):
            bundle = prepare_pr_bundle(
                repo=self.repo,
                candidate_id=cand_id,
                requester_github=self.github_handle,
                now=self._now(),
            )
            ready_dir = self.repo / ".local" / "ready-for-human" / cand_id
            ready_dir.mkdir(parents=True, exist_ok=True)
            (ready_dir / "bundle.json").write_text(
                json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

        self._release_lease_safe(topic_id, "packaged")
        wait_human = bool(self.mission_cfg.get("requires_human_pr_review") and self.block_on_human_review)
        outcome = "waiting_human" if wait_human else "completed"
        return self._complete_and_advance(
            db,
            node,
            run_id,
            outcome,
            {
                "candidate_id": cand_id,
                "topic_id": topic_id,
                "bundle": bundle,
                "summary": (
                    f"Prepared human PR bundle for {cand_id} (awaiting human review)."
                    if self.mission_cfg.get("requires_human_pr_review")
                    else f"Packaged metric candidate {cand_id}; continuing loop."
                ),
            },
            waiting_human=wait_human,
        )

    def run_loop(self, *, max_nodes: int = 20) -> Dict[str, Any]:
        """Run autonomous graph transitions until budget stop, pause/error/human wait, or max_nodes."""
        if max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")
        graph_control(self.repo, self.mission_id, "resume")

        steps: List[Dict[str, Any]] = []
        stop_status = "max_nodes_reached"
        stop_reason = None

        for _ in range(max_nodes):
            res = self.tick()
            steps.append(res)
            st = res.get("status")
            if st in ("budget_stopped", "paused", "stopped", "waiting_human", "waiting_error", "idle_no_verify_work"):
                stop_status = str(st)
                stop_reason = res.get("reason") or res.get("error")
                break

        return {
            "status": stop_status,
            "reason": stop_reason,
            "mission_id": self.mission_id,
            "steps_executed": len(steps),
            "steps": steps,
        }
