# Design Principles (`open-autoresearch`)

This repository is a decentralized, Git-native coordination blackboard and runner for multi-contributor autonomous research.

## Core Invariant

There is only one authority in this repository: **immutable, append-only facts**. Everything else is either a deterministic **view** computed from facts (`views/*.md`) or disposable local **cache** (`.local/`, `worktrees/`, `evidence/`).

## Eight Principles

1. **Single Remote Authority.** `main` plus registered `streams/<handle>` branches form the canonical fact store. Any local checkout can be wiped and rebuilt from Git.
2. **Append-Only Facts.** Facts are immutable JSONL lines. Corrections append a new fact with `supersedes`; historical records are never edited or deleted.
3. **Facts Record Events, Not Opinions.** Three kinds exist: `observation` (what happened), `decision` (who approved what, restricted to `human:*`), and `definition` (mission/rule/evaluator specs). Rankings and showcases are views.
4. **Content-Addressed Artifacts.** Large candidate artifacts, raw session logs, and patches are referenced by SHA-256 digest (`evidence` field); private credentials and local raw session dumps never enter the repository.
5. **Views Are Pure Functions.** `views/SHOWCASE.md`, `views/LEADERBOARD.md`, and `views/DEAD_ENDS.md` are deterministically rendered solely from committed Git snapshots (`facts/human/**` + `streams/*`), never from uncommitted local files.
6. **Single Writer Per Stream & Atomic Claims.** Each contributor writes only to their own `streams/<handle>` branch (`facts/contributors/<handle>/YYYY/MM/DD.jsonl`). Concurrent work claiming uses atomic Git-ref CAS leases (`refs/claims/<mission>/<topic>`) with strict fast-forward pushes and TTL expiry.
7. **Tokens & Compute Stay Local.** Contributors run Pull Workers on their own machines using their own API/subscription quotas under hard local budget caps (`core/budget.py`). The repository never collects API keys or proxies tokens.
8. **Human Gate Before External Side Effects.** Autonomous loops explore, falsify dead ends, produce verified candidates, and draft PR bundles. Publishing an upstream PR is physically excluded from the automated runner and requires explicit human review and submission by the contributor's own GitHub account.

## Writer / Judge / Evaluator Separation

- **Frozen Evaluators (`missions/*/evaluators/`)**: Read-only deterministic scripts pinned on `main`. Exploration agents are forbidden from modifying evaluators or budget gates.
- **Cross-Vendor Independent Verification**: Candidate verification (`core/verify_gate.py`) rejects raw model aliases (`default`, `sonnet`, `pro`, etc.), enforces a distinct model vendor from the author, and checks SHA-256 manifest invariance to prevent TOCTOU tampering.
- **Owner First-Right-of-Refusal**: A contributor who claims and produces a verified OSS PR candidate holds an exclusive publication window (default 72 hours) to submit the upstream PR under their own GitHub handle; both the explorer, independent verifier, and PR author receive attribution in the views.

## Compromise Layer Registry

Every temporary architectural compromise must declare its `premise` and `deletion_condition`:

- **Git-ref CAS Leases (`refs/claims/*`)**:
  - *Premise*: Collaborating within a trusted circle of contributors (roughly 3–15 peers) who hold collaborator push access constrained by GitHub Rulesets.
  - *Deletion Condition*: When opening topic claiming to untrusted public contributors who cannot be granted branch/ref push access, replace `core/lease.py`'s direct ref-push transport with a thin stateless GitHub App / Issue-claim bot or external lease gateway while keeping the `acquire_claim` / `inspect_claim` contract intact.
