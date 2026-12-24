# Contributing to Broadcaster

Start with the [in-memory example](README.md#try-it-in-memory) and read the
[code of conduct](CODE_OF_CONDUCT.md). Report vulnerabilities privately using the
[security policy](SECURITY.md). Leave connection strings, private keys and access tokens
out of reports, fixtures and logs.

## Local setup

Use [uv](https://docs.astral.sh/uv/) with the Python version in `.python-version`.
Run commands from the repository root. The first install creates `.venv` and installs
all broker drivers and development tools from `uv.lock`.

```bash
scripts/install
scripts/check
scripts/test
scripts/coverage
scripts/build
```

`scripts/check` verifies the lockfile, Ruff lint and formatting, ty types and spelling.
`scripts/lint` applies Ruff fixes and formatting. Review its diff and rerun `scripts/check`.
`scripts/build` writes a wheel and source distribution to `dist/`. To try the app locally,
follow the [WebSocket walkthrough](example/README.md).

## Workflow tools and hooks

Use the Node.js and pnpm versions in `package.json` for the workflow scripts. These tools
are only for contributors. Install dependencies before enabling hooks.

```bash
pnpm audit --audit-level=moderate
pnpm install --frozen-lockfile --ignore-scripts
pnpm run check
pnpm test
uv run --locked --all-extras prek install
uv run --locked --all-extras prek run --all-files
```

Keep dependency metadata and lockfiles in sync. For an intentional Python dependency
change, update `pyproject.toml`, run `uv lock`, inspect `uv.lock` and rerun `scripts/install`.

## Slack messages

[`permitio/actions/slack-notify`](https://github.com/permitio/actions/tree/main/slack-notify)
builds and posts every Slack message. The job that posts holds the whole message in the
`config` of its step `post`.

| Workflow | Message | Secret with the webhook |
| --- | --- | --- |
| `release.yml` | The result of a release | `PERMITIO_RND_SLACK_WEBHOOK_URL` |
| `tests.yml` | CI did not pass on `master` | `PERMITIO_RND_SLACK_WEBHOOK_URL` |
| `weekly.yml` | A weekly scan with findings or without a full result | `PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL` |

To change a message, edit its `config` and run `pnpm test`. To try it without posting,
add `dry-run: true` to the step. The output `payload` then holds the message. Logs are
public, so leave the message of `weekly.yml` out of them.

## Test with brokers

`scripts/test` runs the unit tests without brokers. For integration tests, use Docker
Compose and a dedicated project. These fixtures use disposable local data. Avoid pointing
the tests at shared services.

```bash
export COMPOSE_PROJECT_NAME=broadcaster-integration
scripts/start
scripts/test -m integration
docker compose down --volumes
```

The last command removes the test containers and volumes. Run it in the same shell even
if a test fails. To run all tests in one pass, use `scripts/test -m ''` while the brokers
are running, then `scripts/coverage`.

To focus on one service, start it by name, for example `scripts/start redis`. Run
`scripts/test -m 'integration and redis'`. If a host port is taken, change both the Compose
port and test URL **before** starting the service. For example, set
`BROADCASTER_REDIS_PORT=16379` and `BROADCASTER_REDIS_URL=redis://127.0.0.1:16379` in the
environment. The other service names are `KAFKA`, `POSTGRES` and `PULSAR`. The PostgreSQL URL
needs the user, password and database in `docker-compose.yaml`.

The Redis tests also start and remove containers of their own, and make certificates with the
`openssl` command.

## Submit a change

Use a branch based on `master` and open a pull request against `permitio/broadcaster`.
Describe the observable behavior, the checks you ran and any compatibility changes.
Add regression tests for bugs. Keep [upgrade notes](MIGRATION.md) and examples current.
Request review once CI passes.

## Publish a release

Publishing is a separate maintainer action. A merge alone does not publish a package.

1. Before publishing, have a PyPI project owner configure a Trusted Publisher for
   `permit-broadcaster` with repository `permitio/broadcaster`, workflow `release.yml` and
   environment `release`. Restrict that environment to release tags and require review.
2. In a reviewed PR, align `project.version` in `pyproject.toml` and `__version__` in
   `broadcaster/__init__.py`. Refresh the lockfile and [changelog](CHANGELOG.md). Run
   the tests and build. Merge after review and passing checks.
3. Wait until CI passes on `master`, because a published release and its tag cannot be
   replaced. Then publish a GitHub Release at the merged commit and let GitHub create the tag,
   for example with `gh release create X.Y.Z --target <commit>`. Never push tags from a checkout:
   one that fetched `encode/broadcaster` holds other tags of the same names. Match the tag to
   the package version, with an optional `v` prefix. Use `X.Y.Z` for stable versions and mark
   `aN`, `bN` or `rcN` suffixes as prereleases.
4. The [release workflow](.github/workflows/release.yml) reruns validation and security
   checks. Review the commit and results before approving the `release` deployment.
   The workflow attests the validated artifacts and publishes to PyPI over OIDC.
5. Check that the verification job passed. It compares the PyPI downloads with the built
   files and checks provenance and software bill of materials attestations.

If publishing or verification fails, inspect the workflow and PyPI package state before
retrying. If the commit is good, correct the cause and re-run the failed jobs. If the fix needs
a new commit, release it as the next version. While PyPI has no file of the version, the other
form of the tag (`vX.Y.Z` instead of `X.Y.Z`) can publish it from the new commit. Keep long-lived
upload credentials out of this process.
