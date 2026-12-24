import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { InputError } from '#ci/input-error.ts';
import { parseTrivy } from '#ci/trivy-report.ts';
import { parse } from 'yaml';

interface Step {
  id?: string;
  name?: string;
  uses?: string;
  if?: string;
  run?: string;
  env?: Record<string, string>;
  with?: Record<string, string>;
  'continue-on-error'?: boolean;
}

interface Job {
  needs?: string | string[];
  permissions?: Record<string, string>;
  steps?: Step[];
  'continue-on-error'?: boolean;
}

const folder = '.github/workflows';

function jobs(file: string): Record<string, Job> {
  return (parse(readFileSync(join(folder, file), 'utf8')) as { jobs: Record<string, Job> }).jobs;
}

const team = 'PERMITIO_RND_SLACK_WEBHOOK_URL';
const posts = [
  {
    file: 'release.yml',
    job: 'notify',
    message: 'release',
    webhook: team,
    text:
      ':rotating_light: The release of permitio/broadcaster could not post its results. ' +
      'Check the run and PyPI before retrying.',
  },
  {
    file: 'tests.yml',
    job: 'alert',
    message: 'checks',
    webhook: team,
    text: ':rotating_light: permitio/broadcaster CI did not pass on master.',
  },
  {
    file: 'weekly.yml',
    job: 'notify',
    message: 'security-scan',
    webhook: 'PERMITIO_SECURITY_ALERTS_SLACK_WEBHOOK_URL',
    text:
      ':rotating_light: Security alert: the weekly security scan of permitio/broadcaster ' +
      "could not post its results, so nothing is known about this week's scan.",
  },
];
type Post = (typeof posts)[number];

function stepsOf({ file, job }: Pick<Post, 'file' | 'job'>) {
  const steps = jobs(file)[job]?.steps ?? [];
  const post = steps.find(({ id }) => id === 'post');
  const last = steps.at(-1);
  assert.ok(post?.with && last?.env && last.run, `${file} does not post`);
  return { steps, post: { ...post, with: post.with }, env: last.env, run: last.run, last };
}

function configOf(file: string, job: string): unknown {
  return JSON.parse(stepsOf({ file, job }).post.with['config'] ?? '');
}

test('only the jobs that post read a Slack webhook', () => {
  for (const file of readdirSync(folder)) {
    const post = posts.find((candidate) => candidate.file === file);
    const text = readFileSync(join(folder, file), 'utf8');
    const reads = text.match(/(?<=secrets\.)\w*SLACK\w*/gu) ?? [];
    assert.deepEqual(reads, post ? [post.webhook, post.webhook] : [], file);
  }
});

for (const post of posts) {
  test(`${post.file} posts to its channel and fails when it cannot`, () => {
    const { post: step, last, run } = stepsOf(post);
    const job = jobs(post.file)[post.job];
    assert.match(step.uses ?? '', /^permitio\/actions\/slack-notify@[a-f0-9]{40}$/u);
    const { message, needs, 'webhook-url': webhook, config, steps, ...options } = step.with;
    assert.equal(webhook, `\${{ secrets.${post.webhook} }}`);
    assert.equal(message, post.message);
    assert.equal(needs, '${{ toJSON(needs) }}');
    assert.equal(steps, config?.includes('steps.') ? '${{ toJSON(steps) }}' : undefined);
    assert.deepEqual(options, { 'if-no-webhook': 'warn' });

    const check = stepsOf(post).steps.at(-2);
    assert.equal(
      check?.if,
      "${{ always() && steps.post.outputs.outcome == 'not-configured' && " +
        "github.repository == 'permitio/broadcaster' }}",
    );
    assert.equal(check?.run, `echo '::error::${post.webhook} is not set.'\nexit 1\n`);

    assert.equal(last.name, 'Post that the message was not posted');
    assert.equal(last.if, "${{ always() && steps.post.outputs.outcome == '' }}");
    assert.equal(last.env?.['WEBHOOK'], webhook);
    assert.equal(run, stepsOf(posts[0] as Post).run);
    for (const item of [job, step, check, last]) {
      assert.equal(item?.['continue-on-error'], undefined);
    }
  });
}

// Records its arguments, the file of --config and the message instead of posting.
const curl = `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" >arguments
cat "\${@: -1}" >config
cat >message
exit "$CURL_STATUS"
`;
const webhook = ['https://hooks.slack.com', 'services', 'fixture'].join('/');
// Nothing escapes the text, so a branch, a tag or a title has no place in it.
const values: Record<string, string> = {
  'github.repository': 'permitio/broadcaster',
  'github.run_id': '42',
  'github.server_url': 'https://github.com',
};

function postLast(context: TestContext, post: Post, status: number) {
  const cwd = mkdtempSync(join(tmpdir(), 'broadcaster-slack-'));
  context.after(() => rmSync(cwd, { recursive: true }));
  writeFileSync(join(cwd, 'curl'), curl, { mode: 0o700 });
  const { env, run } = stepsOf(post);
  const resolved = Object.entries({ ...env, WEBHOOK: webhook }).map(([name, text]) => [
    name,
    text.replaceAll(/\$\{\{ (.+?) \}\}/gu, (_, key: string) => {
      assert.ok(Object.hasOwn(values, key), `${key} may not be in ${name}`);
      return values[key] ?? '';
    }),
  ]);
  const result = spawnSync('bash', ['--noprofile', '--norc', '-euo', 'pipefail', '-c', run], {
    cwd,
    encoding: 'utf8',
    env: {
      ...Object.fromEntries(resolved),
      PATH: `${cwd}:${process.env['PATH']}`,
      CURL_STATUS: String(status),
    },
  });
  const read = (name: string) => readFileSync(join(cwd, name), 'utf8');
  return { status: result.status, output: result.stdout + result.stderr, read };
}

for (const post of posts) {
  test(`${post.file} posts a text when the action did not start`, (context) => {
    const { status, output, read } = postLast(context, post, 0);
    assert.equal(status, 0, output);
    const link = '<https://github.com/permitio/broadcaster/actions/runs/42|View the run>';
    assert.deepEqual(JSON.parse(read('message')), { text: `${post.text} ${link}` });
    assert.equal(read('config'), `url = "${webhook}"\n`);
    assert.doesNotMatch(read('arguments'), /hooks\.slack\.com/u);
    assert.match(read('arguments'), /^--fail$/mu);
  });
}

test('the last step fails when Slack refuses its text and does not print the webhook', (context) => {
  const { status, output } = postLast(context, posts[0] as Post, 22);
  assert.equal(status, 22);
  assert.doesNotMatch(output, /hooks\.slack\.com/u);
});

test('the release message covers every job without the code of the tag', () => {
  const { notify } = jobs('release.yml');
  const config = configOf('release.yml', 'notify') as {
    'publish-job': string;
    jobs: { job: string }[];
  };
  assert.deepEqual(
    config.jobs.map(({ job }) => job),
    notify?.needs,
  );
  assert.equal(config['publish-job'], 'publish');
  assert.deepEqual(notify?.permissions, {});
  assert.ok(notify?.steps?.every(({ uses }) => !uses?.startsWith('actions/checkout@')));
});

interface Part {
  type: string;
  step?: string | string[];
  job?: string;
  count?: string;
  file?: string;
  targets?: Record<string, string>;
  packages?: Record<string, string[]>;
}

const { parts } = configOf('weekly.yml', 'notify') as { parts: Part[] };

test('the weekly message covers every scan and reads the reports that the scans save', () => {
  const { steps } = stepsOf({ file: 'weekly.yml', job: 'notify' });
  const scans = Object.entries(jobs('security.yml')).filter(([name]) => name !== 'secrets');
  const saved = scans.map(([name, scan]) => {
    const upload = scan.steps?.find(({ uses }) => uses?.startsWith('actions/upload-artifact@'));
    const download = steps.find(({ id }) => id === `download-${name}`);
    assert.equal(download?.with?.['name'], upload?.with?.['name']);
    assert.equal(download?.['continue-on-error'], true);
    const report = upload?.with?.['path']?.replace('${{ runner.temp }}/', '');
    const directory = download?.with?.['path']?.replace('${{ runner.temp }}', '');
    return [
      `{env.RUNNER_TEMP}${directory}/${report}`,
      [`needs.checks.outputs.${name}`, `download-${name}`],
    ];
  });
  const reports = parts.filter(({ type }) => type === 'report');
  assert.deepEqual(
    Object.fromEntries(reports.map(({ file, step }) => [file, step])),
    Object.fromEntries(saved),
  );
  const others = parts.filter(({ type }) => type !== 'report');
  assert.deepEqual(
    others.map(({ type, job, step, count }) => ({ type, source: job ?? step, count })),
    [
      { type: 'gitleaks', source: 'gitleaks', count: '{needs.gitleaks.outputs.findings}' },
      { type: 'dependabot-queue', source: 'queue', count: undefined },
    ],
  );
  for (const step of steps) assert.match(step.if ?? '', /^\$\{\{ always\(\)/u, step.name);
});

test('the weekly message expects the dependency trees that the Trivy scan requires', () => {
  const { targets = {}, packages = {} } = parts.find((part) => part.targets) ?? {};
  const trees = Object.entries(targets).map(([Target, Type]) => ({
    Target,
    Type,
    Packages: (packages[Type] ?? []).map((Name) => ({ Name })),
  }));
  const report = (Results: typeof trees) => ({ SchemaVersion: 2, Results });
  assert.deepEqual(parseTrivy(report(trees)), []);
  for (const [index, tree] of trees.entries()) {
    assert.throws(() => parseTrivy(report(trees.toSpliced(index, 1))), InputError);
    for (const dependency of tree.Packages) {
      const rest = tree.Packages.filter((entry) => entry !== dependency);
      const incomplete = trees.with(index, { ...tree, Packages: rest });
      assert.throws(() => parseTrivy(report(incomplete)), InputError, dependency.Name);
    }
  }
});
