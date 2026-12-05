# Contributor Setup (`SETUP.md`)

> If you are setting this up with a coding agent, ask it:
> *"Read `SETUP.md` and configure my local `open-autoresearch` Pull Worker one question at a time."*

## Onboarding Questions (Ask One at a Time)

1. **GitHub Handle**: What is your GitHub username? (Used for `streams/<handle>` and PR/Leaderboard attribution; must be registered in `definitions/actors.json` by a maintainer PR.)
2. **CLI & Resolved Model**: Which local CLI/model do you want to burn idle quota from (`codex`, `claude`, `kimi`, or `oar`)? Always configure an exact resolved model ID (e.g., `gpt-6-astra`, `claude-sonnet-4-6`), never raw aliases like `default` or `pro`.
3. **Hard Budget Caps**: What are your hard limits for `.local/profile.json`?
   - Recommended defaults: `daily_max_tokens: 500000`, `daily_max_usd: 10.0`, `run_max_tokens: 120000`, `subscription_min_remaining_pct: 15.0`.
4. **Preferred Mission & Role**: Do you want to explore candidates (`run`) or act as a cross-vendor independent verifier (`verify`) for `oss-bug-hunter` or `benchmark-optimizer`?

## Local Bootstrap Steps

1. Initialize `.local/profile.json` (gitignored, never committed):
   ```bash
   ./bin/autoresearch init-profile
   ```
2. Update `.local/profile.json` with the contributor's answers.
3. Verify local environment and zero-leak readiness:
   ```bash
   ./bin/autoresearch doctor
   python3 scripts/check_cleanliness.py
   ```
4. Start continuous autonomous research (auto-discovers topics, explores, verifies, loops until budget limit):
   ```bash
   ./bin/autoresearch loop --mission oss-bug-hunter --max-nodes 20
   ```
   Or dedicate idle tokens exclusively to cross-vendor verification of peers' candidates:
   ```bash
   ./bin/autoresearch loop --mission oss-bug-hunter --mode verify
   ```
   Inspect, pause, resume, or recover the graph at any time:
   ```bash
   ./bin/autoresearch graph status --mission oss-bug-hunter
   ./bin/autoresearch graph pause --mission oss-bug-hunter
   ./bin/autoresearch graph recover --mission oss-bug-hunter --reason "investigated error"
   ```
5. (Optional manual override) Run a single targeted topic or verify one specific candidate:
   ```bash
   ./bin/autoresearch run --mission oss-bug-hunter --topic <topic-slug>
   ./bin/autoresearch verify --candidate-id <cand-id> --vendor <other-vendor> --model <resolved-model>
   ```
6. After verification passes, inspect the bundle and submit your upstream PR manually:
   ```bash
   ./bin/autoresearch prepare-pr --candidate-id <cand-id>
   # Review diff line-by-line, open the PR under your own GitHub account, then link it:
   ./bin/autoresearch link-pr --mission oss-bug-hunter --upstream-repo <org/repo> --pr-number <N> --pr-url <url> --pr-title "<title>" --candidate-id <cand-id> --confirm-human-reviewed
   ```

## Multiple Machines Under One GitHub Account

You can run Pull Workers concurrently on multiple machines using the **same** `github_handle`:
- By default, `worker_id` resolves to `<github_handle>@<hostname>` (override via `"worker_id"` in `.local/profile.json` or `--worker-id`), so two machines will not hijack each other's active `refs/claims/*` leases.
- Concurrent writes to `streams/<github_handle>` automatically fetch, rebase onto the latest remote tip, and retry up to 4 times. Optionally register per-machine actors (e.g. `contributor:handle-box2`) in `definitions/actors.json` mapped to `"github": "<github_handle>"` to aggregate all machines under one leaderboard entry.
