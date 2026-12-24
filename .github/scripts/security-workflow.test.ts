import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { parse } from 'yaml';

function tools(context: TestContext, stubs: Record<string, string>) {
  const dir = mkdtempSync(join(tmpdir(), 'weekly-scan-'));
  context.after(() => rmSync(dir, { recursive: true }));
  for (const [name, body] of Object.entries(stubs)) {
    writeFileSync(join(dir, name), `#!/usr/bin/env bash\nset -euo pipefail\n${body}\n`, {
      mode: 0o700,
    });
  }
  return (script: string) => {
    const output = join(dir, 'output');
    const result = spawnSync('bash', [join(import.meta.dirname, script)], {
      encoding: 'utf8',
      env: {
        GITHUB_REPOSITORY: 'example/broadcaster',
        PATH: `${dir}:${process.env['PATH']}`,
        RUNNER_TEMP: dir,
        GITHUB_OUTPUT: output,
        SCAN_BASE: '1'.repeat(40),
        SCAN_HEAD: '2'.repeat(40),
      },
    });
    return {
      status: result.status,
      output: existsSync(output) ? readFileSync(output, 'utf8') : '',
      log: result.stdout + result.stderr,
    };
  };
}

const log = '2 commits scanned.';
const clean = '{"runs":[{"results":[]}]}';
for (const [name, shallow, message, sarif, code] of [
  ['shallow checkout', true, log, clean, 0],
  ['no commits', false, '0 commits scanned.', clean, 0],
  ['upstream error', false, `${log} stderr is not empty`, clean, 0],
  ['invalid JSON', false, log, '{', 0],
  ['missing result', false, log, '{"runs":[{}]}', 0],
  ['empty report', false, log, '{"runs":[]}', 0],
  ['scanner failure', false, log, clean, 1],
] as const) {
  test(`history scan treats ${name} as an incomplete scan`, (context) => {
    const run = tools(context, {
      git: `echo ${shallow}`,
      gitleaks: `echo '${message}'; echo '${sarif}' > "$RUNNER_TEMP/gitleaks.sarif"; exit ${code}`,
    });
    const result = run('scan-history.sh');
    assert.equal(result.status, 2, result.log);
    assert.equal(result.output, '');
  });
}

for (const count of [0, 2]) {
  test(`history scan reports ${count} findings without printing the report`, (context) => {
    const results = Array.from({ length: count }, () => ({ message: 'private finding' }));
    const sarif = JSON.stringify({ runs: [{ results }] });
    const run = tools(context, {
      git: 'echo false',
      gitleaks: `echo '${log}'; echo '${sarif}' > "$RUNNER_TEMP/gitleaks.sarif"`,
    });
    const result = run('scan-history.sh');
    assert.equal(result.status, 0, result.log);
    assert.equal(result.output, `findings=${count}\n`);
    assert.doesNotMatch(result.log, /private finding/u);
  });
}

test('Dependabot reports the oldest open pull request in days', (context) => {
  const run = tools(context, {
    date: 'echo 864000',
    gh: `echo '[{"createdAt":"1970-01-06T00:00:00Z"},{"createdAt":"1970-01-02T00:00:00Z"}]'`,
  });
  const result = run('dependabot-queue.sh');
  assert.equal(result.status, 0, result.log);
  assert.match(result.output, /open<<[^\n]+\n2\n/u);
  assert.match(result.output, /oldest_days<<[^\n]+\n9\n/u);
});

test('an empty Dependabot queue has no oldest date', (context) => {
  const result = tools(context, { gh: "echo '[]'" })('dependabot-queue.sh');
  assert.equal(result.status, 0, result.log);
  assert.match(result.output, /open<<[^\n]+\n0\n/u);
  assert.match(result.output, /oldest_days<<[^\n]+\n\n/u);
});

for (const command of ['exit 1', "echo '{}'", "echo '[{}]'"]) {
  test(`an unavailable queue leaves counts unset when gh runs ${command}`, (context) => {
    const result = tools(context, { gh: command })('dependabot-queue.sh');
    assert.notEqual(result.status, 0);
    assert.equal(result.output, '');
  });
}

for (const [name, message, code, expected] of [
  ['clean', log, 0, 0],
  ['finding', log, 12, 1],
  ['invalid range', 'stderr is not empty', 0, 2],
  ['tool failure', log, 1, 2],
] as const) {
  test(`commit scan handles ${name} without exposing tool output`, (context) => {
    const run = tools(context, {
      git: 'if [[ $1 == rev-parse ]]; then echo false; else echo 2; fi',
      gitleaks: `echo "private finding"; echo "${message}"; exit ${code}`,
    });
    const result = run('scan-commits.sh');
    assert.equal(result.status, expected, result.log);
    assert.doesNotMatch(result.log, /private finding/u);
  });
}

function yaml(file: string) {
  return parse(readFileSync(join(import.meta.dirname, '..', file), 'utf8'));
}

test('Dependabot covers all ecosystems and leaves non-Actions files outside .github', () => {
  const config = yaml('dependabot.yml') as {
    updates: {
      'package-ecosystem': string;
      directory: string;
      cooldown: { 'default-days': number };
    }[];
  };
  assert.deepEqual(config.updates.map((entry) => entry['package-ecosystem']).toSorted(), [
    'docker-compose',
    'github-actions',
    'npm',
    'pre-commit',
    'uv',
  ]);
  for (const entry of config.updates) {
    assert.equal(entry.directory, '/');
    assert.ok(entry.cooldown['default-days'] >= 7);
  }
  const manifests =
    /(^|\/)(?:package(?:-lock)?\.json|pnpm-(?:lock|workspace)\.yaml|pyproject\.toml|uv\.lock)$/u;
  const files = readdirSync(join(import.meta.dirname, '..'), { recursive: true, encoding: 'utf8' });
  assert.deepEqual(
    files.filter((file) => manifests.test(file)),
    [],
  );
});

interface Job {
  uses?: string;
  if?: string;
  needs?: string[];
  with?: { weekly?: boolean };
  permissions?: Record<string, string>;
  steps: {
    uses?: string;
    with?: Record<string, unknown>;
    env?: Record<string, string>;
    run?: string;
  }[];
}

interface Workflow {
  on: {
    workflow_call?: { inputs: { weekly: { default: boolean } } };
    schedule?: { cron: string }[];
    workflow_dispatch?: object;
  };
  permissions: Record<string, string>;
  jobs: Record<string, Job>;
}

const security = yaml('workflows/security.yml') as Workflow;
const weekly = yaml('workflows/weekly.yml') as Workflow;

test('only scheduled and manually dispatched checks can run in notification mode', () => {
  assert.equal(security.on.workflow_call?.inputs.weekly.default, false);
  for (const name of ['tests', 'release']) {
    const caller = yaml(`workflows/${name}.yml`) as Workflow;
    const job = caller.jobs['security'];
    assert.equal(job?.uses, './.github/workflows/security.yml');
    assert.equal(job?.with?.weekly, undefined);
  }
  assert.ok(weekly.on.schedule?.[0]?.cron);
  assert.deepEqual(weekly.on.workflow_dispatch, {});
  const { checks } = weekly.jobs;
  assert.equal(checks?.with?.weekly, true);
  assert.equal(checks?.if, "github.ref == 'refs/heads/master'");
  assert.deepEqual(weekly.jobs['notify']?.needs, ['checks', 'gitleaks']);
  assert.equal(weekly.jobs['gitleaks']?.permissions?.['security-events'], 'write');
});

test('scanner jobs use read-only checkouts and no Slack secrets', () => {
  for (const workflow of [weekly, security]) {
    assert.deepEqual(workflow.permissions, { contents: 'read' });
    for (const [name, job] of Object.entries(workflow.jobs)) {
      if (job.uses) continue;
      if (workflow === security) assert.equal(job.permissions, undefined);
      if (name !== 'notify') assert.doesNotMatch(JSON.stringify(job), /secrets\./u);
      for (const step of job.steps) {
        if (step.uses) assert.match(step.uses, /@[a-f0-9]{40}$/u);
        if (!step.uses?.startsWith('actions/checkout@')) continue;
        assert.equal(step.with?.['persist-credentials'], false);
        if (name === 'gitleaks' || name === 'secrets') {
          assert.equal(step.with?.['fetch-depth'], 0);
        }
      }
    }
  }
});
