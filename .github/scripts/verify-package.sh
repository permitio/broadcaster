#!/usr/bin/env bash
set -euo pipefail

cd "$RUNNER_TEMP/candidate"
printf '%s  SHA256SUMS\n' "$DIGEST" | sha256sum -c -
sha256sum -c SHA256SUMS

project=permit-broadcaster
number='(0|[1-9][0-9]*)'
[[ $VERSION =~ ^$number\.$number\.$number((a|b|rc)$number)?$ ]]

# PyPI's index and integrity records may lag an accepted upload.
fetch() {
  curl --proto '=https' --fail --silent --show-error --retry 10 --retry-delay 10 \
    --retry-all-errors --max-time 20 --retry-max-time 180 "$1" --output "$2"
}

fetch "https://pypi.org/pypi/$project/$VERSION/json" release.json
for file in dist/*.whl dist/*.tar.gz; do
  identity=(--repo "$GITHUB_REPOSITORY" --source-digest "$GITHUB_SHA"
    --signer-workflow "$GITHUB_REPOSITORY/.github/workflows/release.yml")
  gh attestation verify "$file" "${identity[@]}"
  gh attestation verify "$file" "${identity[@]}" --predicate-type https://cyclonedx.org/bom
  url=$(jq -er --arg filename "${file##*/}" --arg version "$VERSION" --arg name "$project" '
    select((.info.name | ascii_downcase | gsub("_"; "-")) == $name and .info.version == $version)
    | select(.urls | length == 2)
    | [.urls[] | select(.filename == $filename and .yanked == false)]
    | select(length == 1) | .[0].url
    | select(startswith("https://files.pythonhosted.org/packages/"))
  ' release.json)
  fetch "$url" downloaded
  if ! cmp -s "$file" downloaded; then
    echo "::error::PyPI bytes differ for $file. Investigate before publishing again." >&2
    exit 1
  fi
  fetch "https://pypi.org/integrity/$project/$VERSION/${file##*/}/provenance" provenance.json
  if ! jq -e --arg repo "$GITHUB_REPOSITORY" '
    any(.attestation_bundles[];
      (.attestations | length > 0) and .publisher.kind == "GitHub"
      and .publisher.repository == $repo and .publisher.workflow == "release.yml"
      and .publisher.environment == "release")
  ' provenance.json >/dev/null; then
    echo "::error::No PyPI attestation for $file from the release workflow." >&2
    exit 1
  fi
done
