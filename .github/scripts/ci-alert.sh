#!/usr/bin/env bash
set -euo pipefail

if [[ ! $WEBHOOK =~ ^https://hooks\.slack\.com/services/[A-Za-z0-9_/-]+$ ]]; then
  echo '::error::PERMITIO_RND_SLACK_WEBHOOK_URL is missing or invalid.'
  exit 1
fi
case "$RESULT" in
failure) ended="failed" ;;
cancelled) ended="was cancelled" ;;
*) ended="did not run" ;;
esac
url="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
jq -n --arg repo "$GITHUB_REPOSITORY" --arg ended "$ended" --arg url "$url" \
  '{text: ":rotating_light: \($repo) CI \($ended) on master. <\($url)|View run>"}' |
  curl --fail --silent --show-error --max-time 10 --proto '=https' \
    --header 'Content-Type: application/json' --data-binary @- \
    --config <(printf 'url = "%s"\n' "$WEBHOOK") >/dev/null
