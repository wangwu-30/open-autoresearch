# open-autoresearch

A decentralized, Git-native multi-contributor **auto-research** framework. Run an autonomous durable research graph (`discover → explore → verify → package → discover`), pool idle model quotas with friends without sharing API keys, coordinate via atomic Git-ref leases and append-only fact streams, enforce hard local token caps, and generalize to any research goal via declarative **Mission Packs**.

[Views: Showcase](views/SHOWCASE.md) · [Leaderboard](views/LEADERBOARD.md) · [Dead Ends](views/DEAD_ENDS.md) · [Friend Setup Guide](SETUP.md)

## How Autonomous Research Works

1. **Continuous Durable Graph (`./bin/autoresearch loop`)**: No manual topic picking needed. Each mission runs a SQLite-backed state machine (`discover → explore → verify → package → discover`) with `no_candidate` search-method pivoting, `verify failed → explore` back-edges, peer verification auto-handoff, and boundary crash recovery (`graph status/pause/resume/stop/recover`).
2. **No Token Proxy / No Shared API Keys**: Every contributor runs Pull Workers on their own machine using their own CLI/API quota (`codex`, `claude`, `kimi`, or optional `@botiverse/oar`), assigning different models to `discover`, `explore`, and `verify` in `.local/profile.json`.
3. **Hard Local Budget Caps**: `core/budget.py` enforces pre-flight quota floors, daily/per-run token & USD caps, outer trial caps, and a **2-round identical-blocker stall breaker** in code—halting the graph cleanly when a contributor's cap is reached.
4. **Zero-Server Atomic Task Claims**: `refs/claims/<mission>/<topic>` Git-ref CAS leases prevent duplicate exploration, while `views/DEAD_ENDS.md` stops contributors from re-burning tokens on already-falsified hypotheses.
5. **Fair Attribution & Human PR Gate**: Whoever claims and produces a verified candidate holds a 72-hour first-right-of-refusal to review `.local/ready-for-human/<cand_id>/bundle.json` and open the upstream PR under **their own GitHub account**. Explorers, cross-vendor verifiers, PR authors, and dead-end falsifiers all receive credit in [views/LEADERBOARD.md](views/LEADERBOARD.md).
6. **Generalize Beyond Bug-Hunting**: The 4-layer acyclic kernel (`core/`) has zero domain logic. Drop in a new `missions/<name>/` pack (`mission.json`, `MISSION.md`, and frozen `evaluators/`) to target anything from open-source bug fixing to metric optimization.

## Built-In Mission Packs

| Mission Pack | Kind | Frozen Evaluator | Purpose |
| --- | --- | --- | --- |
| [`oss-bug-hunter`](missions/oss-bug-hunter/MISSION.md) | `oss_pr` | `evaluators/check_candidate.py` | Autonomously discover, reproduce, minimally fix, cross-verify, and stage human-reviewed upstream PRs (e.g., `sgl-project/sglang`, `vllm-project/vllm`). |
| [`benchmark-optimizer`](missions/benchmark-optimizer/MISSION.md) | `metric_opt` | `evaluators/eval_metric.py` | Karpathy-style continuous optimization ratcheting against incumbent scores, deterministic dev, and sealed holdout checks. |

## 5-Minute Quickstart

```bash
git clone https://github.com/wangwu-30/open-autoresearch.git
cd open-autoresearch
./bin/autoresearch init-profile
# Edit .local/profile.json with your GitHub handle, role models (discover/explore/verify), and hard token/USD limits
./bin/autoresearch doctor
./bin/autoresearch missions

# Start continuous autonomous research (discovers topics, explores, verifies, loops until budget cap):
./bin/autoresearch loop --mission oss-bug-hunter --max-nodes 20

# Or dedicate a friend's idle tokens solely to independent peer verification:
./bin/autoresearch loop --mission oss-bug-hunter --mode verify

# Inspect / pause / recover the durable graph at any time:
./bin/autoresearch graph status --mission oss-bug-hunter
```

See [SETUP.md](SETUP.md) for the interactive agent-guided onboarding checklist and targeted single-topic overrides.
