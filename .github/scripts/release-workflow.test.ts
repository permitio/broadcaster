import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { parse } from 'yaml';

interface Job {
  uses?: string;
  needs?: string[];
  environment?: { name: string };
  permissions?: Record<string, string>;
  steps: { uses?: string; run?: string; with?: Record<string, unknown> }[];
}

const release = parse(readFileSync('.github/workflows/release.yml', 'utf8')) as {
  on: unknown;
  jobs: Record<'candidate' | 'security' | 'publish' | 'verify' | 'notify', Job>;
};

test('only an approved PyPI job may publish the tested distributions using OIDC', () => {
  assert.deepEqual(release.on, { release: { types: ['published'] } });
  assert.equal(release.jobs.candidate.uses, './.github/workflows/validate.yml');
  assert.equal(release.jobs.security.uses, './.github/workflows/security.yml');
  const { publish, verify, notify } = release.jobs;
  assert.deepEqual(publish.needs, ['candidate', 'security']);
  for (const job of Object.values(release.jobs)) {
    if (job !== publish) assert.equal(job.permissions?.['id-token'], undefined);
  }
  assert.equal(publish.environment?.name, 'release');
  assert.equal(publish.permissions?.['id-token'], 'write');
  assert.doesNotMatch(
    JSON.stringify(publish),
    /secrets\.|password|skip-existing|actions\/checkout/u,
  );
  const download = publish.steps.findIndex((step) =>
    step.uses?.startsWith('actions/download-artifact@'),
  );
  const check = publish.steps.findIndex((step) => step.run?.includes('sha256sum -c SHA256SUMS'));
  const upload = publish.steps.findIndex((step) =>
    step.uses?.startsWith('pypa/gh-action-pypi-publish@'),
  );
  assert.ok(download !== -1 && check > download && upload > check);
  assert.equal(
    publish.steps[download]?.with?.['artifact-ids'],
    '${{ needs.candidate.outputs.artifact }}',
  );
  assert.equal(publish.steps.filter((step) => step.uses?.startsWith('actions/attest@')).length, 2);
  assert.deepEqual(verify.needs, ['candidate', 'publish']);
  assert.ok(verify.steps.some((step) => step.run === 'bash .github/scripts/verify-package.sh'));
  assert.deepEqual(notify.needs, ['candidate', 'security', 'publish', 'verify']);
});

const digest = (content: string) => createHash('sha256').update(content).digest('hex');

function buildFixture(context: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), 'pypi-check-'));
  context.after(() => rmSync(directory, { recursive: true }));
  const candidate = join(directory, 'candidate');
  mkdirSync(join(candidate, 'dist'), { recursive: true });
  const files = ['dist/pkg.whl', 'dist/pkg.tar.gz', 'sbom.cdx.json'];
  const manifest = files
    .map((file) => {
      writeFileSync(join(candidate, file), 'tested');
      return `${digest('tested')}  ${file}\n`;
    })
    .join('');
  writeFileSync(join(candidate, 'SHA256SUMS'), manifest);
  writeFileSync(
    join(directory, 'gh'),
    `#!/usr/bin/env bash
set -euo pipefail
[[ $1 == attestation && $2 == verify ]]
[[ $* == *"--source-digest $GITHUB_SHA"* ]]
[[ $* == *"--signer-workflow $GITHUB_REPOSITORY/.github/workflows/release.yml"* ]]
if [[ $* == *--predicate-type* ]]; then exit "$SBOM_STATUS"; fi
exit "$GH_STATUS"
`,
    { mode: 0o700 },
  );
  writeFileSync(
    join(directory, 'curl'),
    `#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  *pypi.org/integrity/permit-broadcaster/*/provenance*) printf '%s' "$PROOF" > provenance.json ;;
  *pypi.org/pypi/permit-broadcaster/*/json*) printf '%s' "$METADATA" > release.json ;;
  *files.pythonhosted.org/packages/*) printf '%s' "$BYTES" > downloaded ;;
  *) exit 22 ;;
esac
`,
    { mode: 0o700 },
  );
  const publisher = {
    kind: 'GitHub',
    repository: 'permitio/broadcaster',
    workflow: 'release.yml',
    environment: 'release',
  };
  const metadata = {
    info: { name: 'permit_broadcaster', version: '1.2.3' },
    urls: ['pkg.whl', 'pkg.tar.gz'].map((filename) => ({
      filename,
      url: `https://files.pythonhosted.org/packages/${filename}`,
      yanked: false,
    })),
  };
  const env = {
    PATH: `${directory}:${process.env['PATH']}`,
    RUNNER_TEMP: directory,
    GITHUB_REPOSITORY: 'permitio/broadcaster',
    GITHUB_SHA: 'b'.repeat(40),
    VERSION: '1.2.3',
    DIGEST: digest(manifest),
    METADATA: JSON.stringify(metadata),
    BYTES: 'tested',
    GH_STATUS: '0',
    SBOM_STATUS: '0',
    PROOF: JSON.stringify({ attestation_bundles: [{ publisher, attestations: [{}] }] }),
  };
  return { candidate, env, metadata };
}

test('checksums reject tampering and extra distributions', (context) => {
  const { candidate, env } = buildFixture(context);
  const check = release.jobs.publish.steps.find((step) => step.run?.includes('SHA256SUMS'))?.run;
  assert.ok(check);
  const run = () =>
    spawnSync('bash', ['-euo', 'pipefail', '-c', check], { env, cwd: candidate }).status;
  assert.equal(run(), 0);
  writeFileSync(join(candidate, 'dist/pkg.whl'), 'other');
  assert.notEqual(run(), 0);
  writeFileSync(join(candidate, 'dist/pkg.whl'), 'tested');
  writeFileSync(join(candidate, 'dist/extra.whl'), 'extra');
  assert.notEqual(run(), 0);
});

test('verification requires matching PyPI downloads and valid attestations', (context) => {
  const { env, metadata } = buildFixture(context);
  const run = (overrides: Record<string, string>) =>
    spawnSync('bash', ['.github/scripts/verify-package.sh'], { env: { ...env, ...overrides } })
      .status;
  assert.equal(run({}), 0);
  assert.equal(
    run({ VERSION: '1.2.3rc1', METADATA: env.METADATA.replace('1.2.3', '1.2.3rc1') }),
    0,
  );
  assert.notEqual(run({ GH_STATUS: '1' }), 0);
  assert.notEqual(run({ SBOM_STATUS: '1' }), 0);
  assert.notEqual(run({ PROOF: env.PROOF.replace('release.yml', 'tests.yml') }), 0);
  assert.notEqual(run({ PROOF: '{}' }), 0);
  assert.notEqual(run({ BYTES: 'other' }), 0);
  assert.notEqual(run({ DIGEST: '0'.repeat(64) }), 0);
  assert.notEqual(run({ METADATA: JSON.stringify({ ...metadata, urls: [] }) }), 0);
  assert.notEqual(run({ METADATA: env.METADATA.replaceAll('pythonhosted.org', 'example.org') }), 0);
});
