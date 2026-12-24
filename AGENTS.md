# Broadcaster development

This repository maintains the Permit.io fork. Target `master` for pull requests. The
distribution is `permit-broadcaster` and the Python import is `broadcaster`.

## Where to work

- `broadcaster/_base.py` manages connections, subscribers and event delivery.
- `broadcaster/_backends/` contains the in-memory and network drivers. Keep optional
  driver imports lazy so the in-memory backend works without broker extras.
- `tests/` covers backend behavior. Mark tests requiring a broker with `integration`
  and the service name. Exercise cancellation, disconnect and cleanup paths.
- `example/` is the runnable WebSocket chat. Keep it usable offline with `memory://`.
- `.github/scripts/` contains workflow helpers. Never log credentials or private URLs.

## Commands

Run from the repository root. Use the versions in `.python-version` and `package.json`.

| Task | Command |
| --- | --- |
| Install Python dependencies | `scripts/install` |
| Fix lint and formatting | `scripts/lint` |
| Check lint, types, formatting and spelling | `scripts/check` |
| Unit tests and coverage report | `scripts/test && scripts/coverage` |
| Integration tests with the Compose services running | `scripts/test -m integration` |
| Build both distributions | `scripts/build` |
| Check and test workflow helpers | `pnpm run check && pnpm test` |
| Run hooks | `uv run --locked --all-extras prek run --all-files` |

See [CONTRIBUTING.md](CONTRIBUTING.md) for Node setup, hooks, broker startup and cleanup.

Keep dependency changes and lockfiles together. Update examples and migration notes for
user-visible changes. Preserve the BSD notice. Use a reviewed pull request for changes.
Keep version bumps, tags and publication separate from routine maintenance.
