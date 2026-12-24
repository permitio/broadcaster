#!/usr/bin/env bash
set -euo pipefail

tool=${1:?Expected gitleaks or trivy}
case "$tool" in
gitleaks)
  version=8.30.1
  sha256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
  repo=gitleaks/gitleaks
  asset="gitleaks_${version}_linux_x64.tar.gz"
  ;;
trivy)
  version=0.77.0
  sha256=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
  repo=aquasecurity/trivy
  asset="trivy_${version}_Linux-64bit.tar.gz"
  ;;
*)
  echo 'Unknown scanner. Pass gitleaks or trivy.' >&2
  exit 2
  ;;
esac
archive="$RUNNER_TEMP/$tool.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --retry 3 \
  --output "$archive" "https://github.com/$repo/releases/download/v$version/$asset"
echo "$sha256  $archive" | sha256sum --check -
mkdir -p "$RUNNER_TEMP/bin"
tar -xzf "$archive" -C "$RUNNER_TEMP/bin" "$tool"
echo "$RUNNER_TEMP/bin" >>"$GITHUB_PATH"
