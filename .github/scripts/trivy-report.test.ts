import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { InputError } from '#ci/input-error.ts';
import { parseTrivy } from '#ci/trivy-report.ts';

const runtime = ['asyncpg', 'aiokafka', 'redis', 'pulsar-client', 'anyio'].map((Name) => ({
  Name,
}));
const python = { Target: 'uv.lock', Type: 'uv', Packages: [...runtime, { Name: 'pytest' }] };
const consumers = ['lowest-direct', 'highest'].map((resolution) => ({
  Packages: runtime,
  Type: 'pip',
  Target: `${resolution}/requirements.txt`,
}));
const tools = {
  Target: 'pnpm-lock.yaml',
  Type: 'pnpm',
  Packages: [{ Name: 'typescript' }],
};
const finding = { PkgName: 'example', VulnerabilityID: 'CVE-2026-1111', Severity: 'MEDIUM' };

test('Trivy reports the lockfile severity even without an available fix', () => {
  assert.deepEqual(
    parseTrivy({
      SchemaVersion: 2,
      Results: [...consumers, tools, { ...python, Vulnerabilities: [finding] }],
    }),
    [{ name: 'example', severity: 'moderate', id: 'CVE-2026-1111', fix: undefined }],
  );
});

test('partial and unreadable reports cannot count as clean', () => {
  assert.throws(() => parseTrivy({ SchemaVersion: 2, Results: [python, tools] }), InputError);
  for (const results of [
    null,
    [python],
    [tools, tools],
    [tools, null],
    [tools, { ...python, Packages: [] }],
    [tools, { ...python, Packages: runtime }],
    [tools, { ...python, Packages: python.Packages.slice(1) }],
    [tools, { ...python, Vulnerabilities: [{ ...finding, FixedVersion: 42 }] }],
    [tools, { ...python, Vulnerabilities: 'invalid' }],
    [tools, { ...python, Vulnerabilities: [{ ...finding, Severity: 'urgent' }] }],
    [tools, { ...python, Vulnerabilities: [{ ...finding, VulnerabilityID: ' ' }] }],
  ]) {
    assert.throws(
      () => parseTrivy({ SchemaVersion: 2, Results: results && [...consumers, ...results] }),
      InputError,
    );
  }
});

for (const [severity, fix, expected] of [
  ['LOW', '2.0', 0],
  ['HIGH', '', 0],
  ['HIGH', '2.0', 1],
  ['CRITICAL', '2.0', 1],
  ['invalid', '2.0', 2],
] as const) {
  test(`Trivy gate reports ${severity} with fix "${fix}" as ${expected}`, (context) => {
    const dir = mkdtempSync(join(tmpdir(), 'trivy-'));
    context.after(() => rmSync(dir, { recursive: true }));
    const report = join(dir, 'trivy.json');
    const advisory = { ...finding, Severity: severity, FixedVersion: fix };
    const results = [tools, ...consumers, { ...python, Vulnerabilities: [advisory] }];
    writeFileSync(report, JSON.stringify({ SchemaVersion: 2, Results: results }));
    const result = spawnSync(
      process.execPath,
      [join(import.meta.dirname, 'trivy-report.ts'), report],
      {
        encoding: 'utf8',
      },
    );
    assert.equal(result.status, expected, result.stderr);
    if (expected === 1) assert.match(result.stderr, /::error::.*vulnerabilities/u);
  });
}
