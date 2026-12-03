# AGENTS.md — Cold-Start Contract

Welcome to `open-autoresearch`. Read this file first whenever a fresh session opens this repository.

## Cold-Start Read Order

1. `AGENTS.md` (this file)
2. `definitions/principles.md`
3. Target Mission Pack: `missions/<mission_id>/mission.json` and `missions/<mission_id>/MISSION.md`
4. Current known dead ends: `views/DEAD_ENDS.md`

## 4-Layer Acyclic Kernel (`core/`)

Dependencies flow strictly downward (`L0 -> L1 -> L2 -> L3`). Never introduce upward or circular imports:
- **L0 (`core/contracts.py`)**: Fact v2 schema, canonical SHA-256 helpers, secret redaction/rejection regexes.
- **L1 (`core/snapshot.py`, `core/facts.py`)**: Committed-Git-snapshot reader (never reads uncommitted local drafts as truth) and append-only fact stream verifier/writer.
- **L2 (`core/lease.py`, `core/budget.py`, `core/verify_gate.py`, `core/views.py`)**: Atomic `refs/claims/*` CAS leases, 3-layer local budget & stall guard, 3-way writer/judge/evaluator separation gate, and pure-function view renderer.
- **L3 (`core/runner.py`, `core/cli.py`, `adapters/*`)**: Zero-daemon Pull Worker orchestrator and runtime adapters (`cli`, `mock`, optional `oar`).

## Non-Negotiable Boundaries

1. **Never edit frozen evaluators or guardrails during exploration**: `missions/*/evaluators/`, `core/budget.py`, `core/verify_gate.py`, `definitions/actors.json`, `definitions/scopes.json`, and `.github/` are maintainer-protected (`CODEOWNERS`).
2. **Never auto-open upstream PRs**: The runner prepares a human-review bundle (`prepare-pr`) and records manually opened PRs (`link-pr --confirm-human-reviewed`). Upstream submission requires human review and explicit contributor action.
3. **Never leak local host state or secrets**: Keep `.local/`, `worktrees/`, and `evidence/` untracked. Never write absolute personal home paths, API keys, or private credentials into any tracked file or fact.
4. **Honest verification & metering**: Never pass raw model aliases (`default`, `sonnet`, `pro`, etc.) to `verify_gate`; never add `cache_read` or `reasoning` on top of `total` tokens; never conflate `status=completed` with `deliverable_complete=true`.
5. **Cold-start recovery**: All shared state lives in `main`, `streams/*`, and `refs/claims/*`. A new agent session on any machine can recover context purely from committed Git state and `views/`.
