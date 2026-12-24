#!/usr/bin/env bash
set -euo pipefail

uv export --locked --all-extras --no-extra test --no-dev --format cyclonedx1.5 \
  -o sbom.cdx.json --quiet
jq -e '[.components[].name] | index("redis") and (index("pytest") | not)' sbom.cdx.json
sha256sum dist/*.whl dist/*.tar.gz sbom.cdx.json >SHA256SUMS
version=$(uv version --short --locked --no-sync)
digest=$(sha256sum SHA256SUMS | cut -d' ' -f1)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]]
delimiter=$(openssl rand -hex 32)
{
  printf 'version<<%s\n%s\n%s\n' "$delimiter" "$version" "$delimiter"
  printf 'digest<<%s\n%s\n%s\n' "$delimiter" "$digest" "$delimiter"
} >>"$GITHUB_OUTPUT"
