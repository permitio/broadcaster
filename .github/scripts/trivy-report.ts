import { readFileSync } from 'node:fs';
import { InputError } from '#ci/input-error.ts';

const levels = {
  CRITICAL: 'critical',
  HIGH: 'high',
  MEDIUM: 'moderate',
  LOW: 'low',
  UNKNOWN: 'unknown',
} as const;

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    throw new InputError('Invalid Trivy report structure.');
  }
  return value as Record<string, unknown>;
}

const runtime = ['aiokafka', 'anyio', 'asyncpg', 'pulsar-client', 'redis'];
const required = {
  pip: runtime,
  uv: [...runtime, 'pytest'],
  pnpm: ['typescript'],
};

function finding(value: unknown) {
  const { PkgName: name, VulnerabilityID: id, Severity: level, FixedVersion: fix } = object(value);
  if (
    typeof name !== 'string' ||
    !name.trim() ||
    typeof id !== 'string' ||
    !id.trim() ||
    typeof level !== 'string' ||
    !Object.hasOwn(levels, level) ||
    (fix !== undefined && typeof fix !== 'string')
  ) {
    throw new InputError('Invalid Trivy finding.');
  }
  return { name, id, severity: levels[level as keyof typeof levels], fix: fix?.trim() };
}

/** Require locked and consumer dependency trees even when Trivy finds no vulnerabilities. */
export function parseTrivy(value: unknown) {
  const { SchemaVersion: version, Results: results } = object(value);
  if (version !== 2 || !Array.isArray(results)) {
    throw new InputError('Expected a complete Trivy v2 report.');
  }
  const targets = new Map<string, keyof typeof required>([
    ['uv.lock', 'uv'],
    ['lowest-direct/requirements.txt', 'pip'],
    ['highest/requirements.txt', 'pip'],
    ['pnpm-lock.yaml', 'pnpm'],
  ]);
  const findings: ReturnType<typeof finding>[] = [];
  for (const item of results) {
    const {
      Target: target,
      Type: type,
      Packages: packages,
      Vulnerabilities: records,
    } = object(item);
    if (
      typeof target !== 'string' ||
      typeof type !== 'string' ||
      targets.get(target) !== type ||
      !Array.isArray(packages) ||
      packages.length === 0
    ) {
      throw new InputError('Invalid Trivy dependency tree.');
    }
    const names = new Set(packages.map((entry: unknown) => object(entry)['Name']));
    if (!required[type as keyof typeof required].every((name) => names.has(name))) {
      throw new InputError('Trivy did not scan every required dependency.');
    }
    targets.delete(target);
    if (records == null) continue;
    if (!Array.isArray(records)) throw new InputError('Expected Trivy advisories.');
    findings.push(...records.map((record) => finding(record)));
  }
  if (targets.size > 0) throw new InputError('Missing Trivy dependency tree.');
  return findings;
}

if (import.meta.main) {
  try {
    const [path] = process.argv.slice(2);
    if (!path) throw new InputError('Provide the Trivy report path.');
    const findings = parseTrivy(JSON.parse(readFileSync(path, 'utf8')));
    const blocked = findings.filter(
      ({ severity, fix }) => fix && (severity === 'critical' || severity === 'high'),
    );
    console.log(`Scanned both locks and both consumer trees. Found ${findings.length} advisories.`);
    if (blocked.length > 0) {
      console.error('::error::Fixable high or critical vulnerabilities found.');
      for (const advisory of blocked) console.error(JSON.stringify(advisory));
      process.exitCode = 1;
    }
  } catch (error) {
    console.error(error instanceof InputError ? error.message : 'Cannot read Trivy report.');
    process.exitCode = 2;
  }
}
