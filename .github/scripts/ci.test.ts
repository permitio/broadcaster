import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test, type TestContext } from 'node:test';
import { parse } from 'yaml';

interface Step {
  if?: string;
  uses?: string;
  run?: string;
  with?: Record<string, unknown>;
}

interface Job {
  name?: string;
  uses?: string;
  if?: string;
  needs: string | string[];
  environment?: { name: string };
  permissions?: Record<string, string>;
  'runs-on': string;
  'timeout-minutes': number;
  strategy?: { matrix: { python: string[]; include: { python: string; resolution: string }[] } };
  steps: Step[];
}

interface Workflow {
  on: { pull_request: null; push: { branches: string[] } };
  jobs: Record<string, Job> & {
    candidate: Job;
    gate: Job & { needs: string[] };
    alert: Job;
    security: Job;
    'advisory-comment': Job;
    'dependency-review': Job;
  };
}

function workflow(name: string): Workflow {
  return parse(readFileSync(`.github/workflows/${name}.yml`, 'utf8')) as Workflow;
}

const ci = workflow('tests');
const validation = workflow('validate');

test('CI runs on all PRs and checks every job that can run on them', () => {
  assert.equal(ci.on.pull_request, null);
  assert.deepEqual(ci.on.push.branches, ['master']);
  const { gate, alert, ...jobs } = ci.jobs;
  assert.equal(gate.name, 'CI');
  assert.equal(gate.if, 'always()');
  assert.equal(alert.needs, 'gate');
  assert.match(alert.if ?? '', /github\.event_name == 'push'/u);
  assert.equal(jobs.candidate.uses, './.github/workflows/validate.yml');
  assert.equal(jobs.security.uses, './.github/workflows/security.yml');
  const review = jobs['dependency-review'];
  assert.equal(review.steps[0]?.with?.['fail-on-severity'], 'high');
  assert.equal(review.if, "github.event_name == 'pull_request'");
  const comment = jobs['advisory-comment'];
  assert.equal(comment.needs, 'security');
  assert.deepEqual(comment.permissions, { 'pull-requests': 'write' });
  assert.match(comment.if ?? '', /head\.repo\.full_name == github\.repository/u);
  assert.ok(comment.steps.every((step) => !step.uses));

  assert.deepEqual(gate.needs.toSorted(), Object.keys(jobs).toSorted());
});

test('CI tests each Python against the brokers, and the oldest drivers', () => {
  const { strategy, steps } = validation.jobs['test'] ?? {};
  const declared = readFileSync('pyproject.toml', 'utf8').matchAll(/Python :: (3\.\d+)"/gu);
  assert.deepEqual(
    Array.from(declared, ([, version]) => version),
    ['3.11', '3.12', '3.13', '3.14', '3.15'],
  );
  assert.deepEqual(strategy?.matrix.python, ['3.11', '3.12', '3.13', '3.14', '3.15']);
  assert.deepEqual(strategy.matrix.include, [{ python: '3.11', resolution: 'lowest-direct' }]);
  const start = steps?.find((step) => step.run?.endsWith('scripts/start'));
  assert.ok(start);
  assert.equal(start.if, undefined);
});

test('a checkout uses an exact Python 3.14', () => {
  // For 3.14, uv can choose an installed free-threaded build, which some drivers do not support.
  assert.match(readFileSync('.python-version', 'utf8'), /^3\.14\.\d+\n$/u);
});

test('CI rejects failures, cancellations and unexpected skips', () => {
  const { gate } = ci.jobs;
  const script = gate.steps[0]?.run;
  assert.ok(script);
  for (const event of ['push', 'pull_request']) {
    const results = Object.fromEntries(
      gate.needs.map((key) => [
        key,
        {
          result:
            key === 'advisory-comment' || (key === 'dependency-review' && event === 'push')
              ? 'skipped'
              : 'success',
        },
      ]),
    );
    const check = (overrides: Record<string, { result: string }>): number | null =>
      spawnSync('bash', ['-euo', 'pipefail', '-c', script], {
        env: {
          PATH: process.env['PATH'],
          JOBS: JSON.stringify({ ...results, ...overrides }),
          GITHUB_EVENT_NAME: event,
        },
      }).status;
    assert.equal(check({}), 0);
    for (const key of gate.needs) {
      for (const result of ['skipped', 'cancelled', 'failure']) {
        if (result !== results[key]?.result) {
          assert.equal(check({ [key]: { result } }), 1, `${key} ${result} on ${event}`);
        }
      }
    }
  }
});

test('every action is pinned and no checked-out job gets publishing credentials', () => {
  for (const current of [ci, validation]) {
    for (const job of Object.values(current.jobs)) {
      if (job.uses) {
        assert.match(job.uses, /^\.\/\.github\/workflows\/(?:validate|security)\.yml$/u);
        continue;
      }
      assert.equal(job.permissions?.['id-token'], undefined);
      assert.equal(job['runs-on'], 'ubuntu-24.04');
      assert.ok(job['timeout-minutes'] > 0);
      for (const step of job.steps) {
        if (!step.uses) continue;
        assert.match(step.uses, /@[a-f0-9]{40}$/u);
        if (step.uses.startsWith('actions/checkout@')) {
          assert.equal(job.permissions?.['pull-requests'], undefined);
          assert.equal(step.with?.['persist-credentials'], false);
        }
      }
    }
  }
});

test('CI preserves tool failures and disables workflow commands in logs', () => {
  const result = spawnSync(
    'bash',
    ['.github/scripts/ci-run.sh', 'bash', '-c', 'echo ::notice::untrusted; exit 7'],
    { encoding: 'utf8' },
  );
  assert.equal(result.status, 7);
  assert.match(
    result.stdout,
    /^::stop-commands::([a-f0-9]{64})\n::notice::untrusted\n\n::\1::\n$/u,
  );
});

function fixture(context: TestContext): string {
  const cwd = mkdtempSync(join(tmpdir(), 'broadcaster-ci-'));
  context.after(() => rmSync(cwd, { recursive: true }));
  return cwd;
}

test('empty or skipped test suites turn CI red', (context) => {
  const cwd = fixture(context);
  const report = join(cwd, 'results.xml');
  const check = (tests: string): number | null => {
    writeFileSync(report, `<testsuite>${tests}</testsuite>`);
    return spawnSync('python3', ['.github/scripts/check-tests.py', report]).status;
  };
  assert.equal(check('<testcase/>'), 0);
  assert.equal(check(''), 1);
  assert.equal(check('<testcase/><testcase><skipped/></testcase>'), 1);
});

test('only Slack webhooks receive an actionable alert after a failed master run', (context) => {
  const cwd = fixture(context);
  const body = join(cwd, 'payload');
  writeFileSync(join(cwd, 'curl'), '#!/usr/bin/env bash\nset -euo pipefail\ncat >payload\n', {
    mode: 0o700,
  });
  const run = (webhook: string, result: string) =>
    spawnSync('bash', [resolve('.github/scripts/ci-alert.sh')], {
      cwd,
      env: {
        PATH: `${cwd}:${process.env['PATH']}`,
        GITHUB_SERVER_URL: 'https://github.com',
        GITHUB_REPOSITORY: 'permitio/broadcaster',
        GITHUB_RUN_ID: '42',
        WEBHOOK: webhook,
        RESULT: result,
      },
    });
  assert.equal(run('', 'failure').status, 1);
  assert.equal(run('https://example.com/services/test', 'failure').status, 1);
  for (const [result, message] of Object.entries({
    failure: 'failed',
    cancelled: 'was cancelled',
    skipped: 'did not run',
  })) {
    const webhook = ['https://hooks.slack.com', 'services', 'fixture'].join('/');
    assert.equal(run(webhook, result).status, 0);
    const payload = JSON.parse(readFileSync(body, 'utf8')) as { text: string };
    assert.ok(payload.text.includes(`permitio/broadcaster CI ${message} on master`));
    assert.match(payload.text, /permitio\/broadcaster\/actions\/runs\/42/u);
  }
});

test('release outputs bind the SBOM and both tested distributions', (context) => {
  const cwd = fixture(context);
  mkdirSync(join(cwd, 'dist'));
  const output = join(cwd, 'outputs');
  writeFileSync(
    join(cwd, 'uv'),
    `#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  version) echo 1.2.3rc1 ;;
  export) echo "$INVENTORY" >sbom.cdx.json ;;
  *) exit 2 ;;
esac
`,
    { mode: 0o700 },
  );
  const run = (components: string[]) =>
    spawnSync('bash', [resolve('.github/scripts/pack.sh')], {
      cwd,
      env: {
        PATH: `${cwd}:${process.env['PATH']}`,
        GITHUB_OUTPUT: output,
        INVENTORY: JSON.stringify({ components: components.map((name) => ({ name })) }),
      },
    });
  const wheel = join(cwd, 'dist/test.whl');
  writeFileSync(wheel, 'wheel');
  assert.notEqual(run(['redis']).status, 0);
  writeFileSync(join(cwd, 'dist/test.tar.gz'), 'sdist');
  assert.notEqual(run([]).status, 0);
  assert.notEqual(run(['redis', 'pytest']).status, 0);
  assert.equal(run(['redis']).status, 0);
  const outputs = readFileSync(output, 'utf8');
  assert.match(
    outputs,
    /^version<<([a-f0-9]{64})\n1\.2\.3rc1\n\1\ndigest<<\1\n[a-f0-9]{64}\n\1\n$/u,
  );
  const verify = () => spawnSync('sha256sum', ['-c', 'SHA256SUMS'], { cwd }).status;
  assert.equal(verify(), 0);
  writeFileSync(wheel, 'tampered');
  assert.notEqual(verify(), 0);
});

test('test fixtures wait for real broker health and reject unknown services', (context) => {
  const cwd = fixture(context);
  writeFileSync(join(cwd, 'docker'), '#!/usr/bin/env bash\nset -euo pipefail\necho "$@"\n', {
    mode: 0o700,
  });
  const start = (...services: string[]) =>
    spawnSync('bash', ['scripts/start', ...services], {
      env: { PATH: `${cwd}:${process.env['PATH']}` },
      encoding: 'utf8',
    });
  assert.equal(start('--detach').status, 2);
  assert.equal(start().stdout.trim(), 'compose up --wait --wait-timeout 240');
  assert.equal(
    start('redis', 'postgres').stdout.trim(),
    'compose up --wait --wait-timeout 240 redis postgres',
  );
  const compose = parse(readFileSync('docker-compose.yaml', 'utf8')) as {
    services: Record<string, { image: string; ports: string[]; healthcheck: { test: string[] } }>;
  };
  assert.deepEqual(Object.keys(compose.services).toSorted(), [
    'kafka',
    'postgres',
    'pulsar',
    'redis',
  ]);
  for (const service of Object.values(compose.services)) {
    assert.match(service.image, /@sha256:[a-f0-9]{64}$/u);
    assert.ok(service.ports.every((port) => port.startsWith('127.0.0.1:')));
    assert.ok(service.healthcheck.test.length > 1);
  }
});
