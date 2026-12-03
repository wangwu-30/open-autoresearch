# Fact Format v2 (`open-autoresearch`)

Each line in a `.jsonl` fact file is one UTF-8 JSON object followed by `\n`.

## Schema Fields

| Field | Required | Contract |
| --- | --- | --- |
| `schema_version` | Yes | Integer `2` |
| `id` | Yes | Globally unique UUID string |
| `timestamp` | Yes | UTC ISO-8601 with `+00:00` suffix; date must match `YYYY/MM/DD.jsonl` |
| `actor` | Yes | `human:<id>`, `contributor:<handle>`, `agent:<id>`, or `system:<id>` registered in `definitions/actors.json` |
| `kind` | Yes | `observation`, `decision`, or `definition` (`decision` allowed for `human:*` only) |
| `type` | Yes | Event type (see standard types below) |
| `scope` | Yes | Registered key in `definitions/scopes.json` |
| `summary` | Yes | Concise single-sentence description |
| `data` | Yes | Structured JSON object (never contains API keys, tokens, or secrets) |
| `occurred_at` | No | Event UTC timestamp if distinct from `timestamp` |
| `subject` | No | Primary subject key (e.g. `oss-bug-hunter/sglang-epd-batch`) |
| `basis` | No | List of referenced fact IDs |
| `evidence` | No | List of `{"sha256": "<64-hex>", "size": <int>, "media_type": <str>, "label": <str>}` |
| `supersedes` | No | Prior fact ID replaced by this correction |
| `run_id` | No | Local worker run identifier |
| `legacy_refs` | No | Optional external/prior references |

## Standard Research Fact Types

| `type` | Emitted By | Key `data` Fields |
| --- | --- | --- |
| `project_charter` | Maintainer (`decision`) | `statement` |
| `claim_started` | Pull Worker | `mission_id`, `topic_id`, `lease_commit`, `ttl_seconds` |
| `dead_end_recorded` | Pull Worker | `mission_id`, `topic_id`, `hypothesis`, `reason`, `revisit_conditions`, `tokens_used` |
| `candidate_produced` | Pull Worker | `mission_id`, `topic_id`, `candidate_id`, `owner_github`, `owner_exclusive_until`, `artifact_sha256`, `vendor`, `resolved_model`, `evaluator_passed`, `tokens_used`, `metric_name?`, `baseline_score?`, `candidate_score?` |
| `verification_recorded` | Independent Verifier | `mission_id`, `topic_id`, `candidate_id`, `artifact_sha256`, `verdict` (`passed`/`rejected`), `author_github`, `verifier_github`, `author_vendor`, `verifier_vendor`, `verifier_model`, `tokens_used`, `notes` |
| `upstream_pr_linked` | Contributor / Maintainer | `mission_id`, `repo`, `pr_number`, `pr_url`, `pr_title`, `pr_state` (`open`/`merged`/`closed`), `pr_author`, `explorers`, `verifiers`, `candidate_id?` |
| `budget_stopped` | Budget Guard | `mission_id`, `topic_id`, `stop_reason`, `tokens_used`, `usd_used` |

## Enforcement Rules

1. `facts/**/*.jsonl` is strictly append-only; rewriting or deleting prior lines fails CI (`core/facts.py check-diff`).
2. `streams/<handle>` branches may ONLY write under `facts/contributors/<handle>/` and are judged against `origin/main` so streams cannot widen their own permissions.
3. `main` and PRs may only write `facts/human/**` under `facts/`.
4. Secrets matching API key / token patterns are rejected at schema validation and CI time.
