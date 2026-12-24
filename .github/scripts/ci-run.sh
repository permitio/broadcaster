#!/usr/bin/env bash
set -euo pipefail

# Test output and package install logs can contain workflow commands.
token=$(openssl rand -hex 32)
printf '::stop-commands::%s\n' "$token"
trap 'printf "\n::%s::\n" "$token"' EXIT
"$@"
