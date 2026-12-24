#!/usr/bin/env bash
set -euo pipefail

# Exit 2 for an incomplete scan, 1 for fixable high or critical findings.
trap 'echo "Trivy could not finish the dependency scan." >&2; exit 2' ERR
report="${1:?Pass the path for the Trivy JSON report}"
scan=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/locks.XXXXXXXX")
cp uv.lock pyproject.toml pnpm-lock.yaml package.json "$scan/"
# Consumers don't install uv.lock or inherit this repository's package age limit.
for resolution in lowest-direct highest; do
  if [[ $resolution == lowest-direct ]]; then
    python=3.11
  else
    python=3.14
  fi
  mkdir "$scan/$resolution"
  uv pip compile --quiet --no-annotate --no-sources --exclude-newer false \
    --extra redis --extra postgres --extra kafka --extra pulsar \
    --resolution "$resolution" --python-version "$python" pyproject.toml \
    -o "$scan/$resolution/requirements.txt"
done
trivy fs --scanners vuln --pkg-types library --list-all-pkgs --include-dev-deps \
  --format json --output "$report" --ignorefile /dev/null --ignore-unfixed=false "$scan"

# An incomplete scan has status 2. Preserve the report parser's distinct finding status.
trap - ERR
node .github/scripts/trivy-report.ts "$report"
