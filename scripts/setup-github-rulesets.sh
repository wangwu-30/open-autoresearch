#!/usr/bin/env bash
set -euo pipefail

# Print or apply GitHub repository creation and Rulesets protecting main and streams/*.
# Defaults strictly to --dry-run (zero network/GitHub mutations).

OWNER="${GITHUB_OWNER:-wangwu-30}"
REPO="${GITHUB_REPO:-open-autoresearch}"
APPLY=0

for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    --dry-run) APPLY=0 ;;
    *)
      echo "Usage: $0 [--dry-run | --apply]" >&2
      exit 2
      ;;
  esac
done

MAIN_RULESET_JSON='{
  "name": "protect-main",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": { "include": ["refs/heads/main"], "exclude": [] }
  },
  "bypass_actors": [
    {
      "actor_id": 5,
      "actor_type": "RepositoryRole",
      "bypass_mode": "pull_request"
    }
  ],
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 1,
        "dismiss_stale_reviews_on_push": true,
        "require_code_owner_review": true,
        "require_last_push_approval": false,
        "required_review_thread_resolution": false,
        "allowed_merge_methods": ["merge", "squash", "rebase"]
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": false,
        "do_not_enforce_on_create": false,
        "required_status_checks": [{ "context": "verify" }]
      }
    }
  ]
}'

STREAMS_RULESET_JSON='{
  "name": "append-only-streams",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": { "include": ["refs/heads/streams/**"], "exclude": [] }
  },
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" }
  ]
}'

if [ "$APPLY" -eq 0 ]; then
  echo "[dry-run] Planned commands for ${OWNER}/${REPO} (pass --apply to execute):"
  echo "1) gh repo create ${OWNER}/${REPO} --public --source=. --remote=origin --push"
  echo "2) git push origin v0.1.0-m1"
  echo "3) gh api -X POST repos/${OWNER}/${REPO}/rulesets --input <(cat <<'EOF'"
  echo "${MAIN_RULESET_JSON}"
  echo "EOF"
  echo ")"
  echo "4) gh api -X POST repos/${OWNER}/${REPO}/rulesets --input <(cat <<'EOF'"
  echo "${STREAMS_RULESET_JSON}"
  echo "EOF"
  echo ")"
  exit 0
fi

if ! gh repo view "${OWNER}/${REPO}" >/dev/null 2>&1; then
  gh repo create "${OWNER}/${REPO}" --public --source=. --remote=origin --push
else
  git push origin main
fi
git push origin v0.1.0-m1
printf '%s\n' "${MAIN_RULESET_JSON}" | gh api -X POST "repos/${OWNER}/${REPO}/rulesets" --input -
printf '%s\n' "${STREAMS_RULESET_JSON}" | gh api -X POST "repos/${OWNER}/${REPO}/rulesets" --input -
echo "Applied GitHub repo and rulesets for ${OWNER}/${REPO}."
