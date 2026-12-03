# open-autoresearch

A decentralized, Git-native multi-contributor **auto-research** framework. Pool idle model quotas with friends without sharing API keys, coordinate via atomic Git-ref leases and append-only fact streams, enforce hard local token caps, and generalize to any research goal via declarative **Mission Packs**.

[Views: Showcase](views/SHOWCASE.md) · [Leaderboard](views/LEADERBOARD.md) · [Dead Ends](views/DEAD_ENDS.md) · [Friend Setup Guide](SETUP.md)

## Why Git-Native Pull Workers?

1. **No Token Proxy / No Shared API Keys**: Every contributor runs a zero-daemon Pull Worker (`bin/autoresearch run`) on their own machine using their own CLI/API quota (`codex`, `claude`, `kimi`, or optional `@botiverse/oar`).
2. **Hard Local Budget Caps**: `core/budget.py` enforces pre-flight quota floors, daily/per-run token & USD caps, outer trial caps, and a **2-round identical-blocker stall breaker** in code—never relying on prompts alone.
3. **Zero-Server Atomic Task Claims**: `refs/claims/<mission>/<topic>` Git-ref CAS leases prevent duplicate exploration, while `views/DEAD_ENDS.md` stops contributors from re-burning tokens on already-falsified hypotheses.
4. **Fair Attribution & Human PR Gate**: Whoever claims and produces a verified candidate holds a 72-hour first-right-of-refusal to review and open the upstream PR under **their own GitHub account**. Explorers, cross-vendor verifiers, PR authors, and dead-end falsifiers all receive credit in [views/LEADERBOARD.md](views/LEADERBOARD.md).
5. **Generalize Beyond Bug-Hunting**: The 4-layer acyclic kernel (`core/`) has zero domain logic. Drop in a new `missions/<name>/` pack (`mission.json`, `MISSION.md`, and frozen `evaluators/`) to target anything from open-source bug fixing to metric optimization.

## Built-In Mission Packs

| Mission Pack | Kind | Frozen Evaluator | Purpose |
| --- | --- | --- | --- |
| [`oss-bug-hunter`](missions/oss-bug-hunter/MISSION.md) | `oss_pr` | `evaluators/check_candidate.py` | Reproduce, minimally fix, deduplicate, and prepare human-reviewed upstream PRs (e.g., `sgl-project/sglang`, `vllm-project/vllm`). |
| [`benchmark-optimizer`](missions/benchmark-optimizer/MISSION.md) | `metric_opt` | `evaluators/eval_metric.py` | Karpathy-style autonomous optimization against deterministic dev + sealed holdout checks. |

## 5-Minute Quickstart

```bash
git clone https://github.com/wangwu-30/open-autoresearch.git
cd open-autoresearch
./bin/autoresearch init-profile
# Edit .local/profile.json with your GitHub handle, resolved model ID, and hard token/USD limits
./bin/autoresearch doctor
./bin/autoresearch missions
./bin/autoresearch run --mission oss-bug-hunter --topic my-topic-slug
```

See [SETUP.md](SETUP.md) for the interactive agent-guided onboarding checklist.
