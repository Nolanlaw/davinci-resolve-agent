import { readFileSync, realpathSync, statSync } from 'node:fs';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const SCORECARD_PATH = fileURLToPath(new URL('./scorecard-48.json', import.meta.url));
const WORKSPACE = fileURLToPath(new URL('../../', import.meta.url));
export const STATUSES = Object.freeze(['verified_mcp', 'verified_cli', 'spiked_live', 'scaffolded_offline', 'planned']);
const TIERS = ['T1', 'T2', 'T3', 'T4'];
const EXPECTED_IDS = Object.entries({ P: 16, L: 14, R: 18 }).flatMap(([prefix, count]) =>
  Array.from({ length: count }, (_, index) => prefix + String(index + 1).padStart(2, '0')));
const nonempty = value => typeof value === 'string' && value.trim().length > 0;
const milliseconds = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;

export function loadScorecard() {
  return JSON.parse(readFileSync(SCORECARD_PATH, 'utf8'));
}

function evidenceExists(root, path) {
  if (typeof path !== 'string' || !/^(?:evidence|runs|tests)\//.test(path) || path.includes('\\') ||
      path.includes(':') || path.split('/').some(part => part === '.' || part === '..' || part === '')) return false;
  try {
    const file = realpathSync(join(root, path));
    const within = relative(root, file);
    return within !== '..' && !within.startsWith('..' + sep) && !isAbsolute(within) && statSync(file).isFile();
  } catch {
    return false;
  }
}

function percentile(samples, p) {
  const sorted = samples.toSorted((left, right) => left - right);
  const index = (sorted.length - 1) * p;
  const low = Math.floor(index);
  const exact = sorted[low] + (index - low) * (sorted[Math.ceil(index)] - sorted[low]);
  return Math.round((exact + Number.EPSILON) * 1000) / 1000;
}

export function validateScorecard(scorecard = loadScorecard(), { workspace = WORKSPACE } = {}) {
  const violations = [];
  const add = (code, details = {}) => violations.push({ code, ...details });
  const idSet = new Set();
  const statusCounts = Object.fromEntries(STATUSES.map(status => [status, 0]));
  const rows = scorecard?.work_orders;
  if (scorecard?.schema !== 'creative-scorecard/v1' || !nonempty(scorecard?.source)) add('INVALID_SCORECARD_HEADER');
  if (!Array.isArray(rows) || rows.length !== EXPECTED_IDS.length) {
    add('INVALID_ROW_COUNT', { actual: Array.isArray(rows) ? rows.length : null, expected: EXPECTED_IDS.length });
  }
  const root = realpathSync(workspace);
  for (const row of Array.isArray(rows) ? rows : []) {
    const id = row?.id ?? null;
    if (!EXPECTED_IDS.includes(id)) add('INVALID_WORK_ORDER_ID', { id });
    if (idSet.has(id)) add('DUPLICATE_WORK_ORDER_ID', { id });
    idSet.add(id);
    if (!STATUSES.includes(row?.status)) add('INVALID_STATUS', { id });
    else statusCounts[row.status]++;
    if (!nonempty(row?.title) || !nonempty(row?.oracle) || !nonempty(row?.verification_scope)) {
      add('MISSING_WORK_ORDER_DEFINITION', { id });
    }
    if (!Array.isArray(row?.tiers) || !row.tiers.length || new Set(row.tiers).size !== row.tiers.length ||
        row.tiers.some(tier => !TIERS.includes(tier))) add('INVALID_TARGET_TIERS', { id });
    const namedEvidence = new Set();
    if (!Array.isArray(row?.evidence)) {
      add('INVALID_EVIDENCE_LIST', { id });
    } else {
      for (const evidence of row.evidence) {
        const path = evidence?.path;
        if (namedEvidence.has(path) || !nonempty(evidence?.coverage) || !evidenceExists(root, path)) {
          add('INVALID_EVIDENCE_FILE', { id, path: path ?? null });
        }
        namedEvidence.add(path);
      }
    }
    if (row?.latency === null) {
      if (row.p50_ms !== null || row.p95_ms !== null) add('LATENCY_NEEDS_PROVENANCE', { id });
    } else {
      const { samples_ms: samples, method, evidence, scope } = row?.latency ?? {};
      if (!Array.isArray(samples) || samples.length < 2 || !samples.every(milliseconds) ||
          method !== 'linear_interpolation' || !nonempty(scope) || !namedEvidence.has(evidence)) {
        add('INVALID_LATENCY_PROVENANCE', { id });
      } else if (row.p50_ms !== percentile(samples, 0.5) || row.p95_ms !== percentile(samples, 0.95)) {
        add('LATENCY_PERCENTILES_INCORRECT', { id });
      }
    }
  }
  for (const id of EXPECTED_IDS) if (!idSet.has(id)) add('WORK_ORDER_MISSING', { id });
  return { passed: !violations.length, total: Array.isArray(rows) ? rows.length : 0,
    status_counts: statusCounts, violations };
}

export function scorecardJson(scorecard = loadScorecard(), options) {
  return { ...scorecard, validation: validateScorecard(scorecard, options) };
}

export function scorecardMarkdown(scorecard = loadScorecard(), options) {
  const validation = validateScorecard(scorecard, options);
  if (!validation.passed) throw Object.assign(new Error('Scorecard validation failed'), { validation });
  const cell = value => String(value ?? '—').replaceAll('|', '\\|').replace(/\r?\n/g, ' ');
  return [
    '# 48 条工单记分卡', '', scorecard.source, '',
    STATUSES.map(status => status + ' ' + validation.status_counts[status]).join(' · '), '',
    '| ID | 工单 | 分级 | 状态 | 验收 Oracle | 覆盖范围 | P50 (ms) | P95 (ms) | 证据 |',
    '| --- | --- | --- | --- | --- | --- | ---: | ---: | --- |',
    ...scorecard.work_orders.map(row => '| ' + [
      row.id, row.title, row.tiers.join('+'), row.status, row.oracle, row.verification_scope,
      row.p50_ms, row.p95_ms, row.evidence.map(item => item.path + ' (' + item.coverage + ')').join(' · ') || null,
    ].map(cell).join(' | ') + ' |'),
    '',
  ].join('\n');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [format = '--validate', ...extra] = process.argv.slice(2);
  if (extra.length || !['--validate', '--json', '--markdown'].includes(format)) {
    process.stderr.write('Usage: node scripts/core/scorecard-48.mjs [--validate|--json|--markdown]\n');
    process.exitCode = 2;
  } else {
    const scorecard = loadScorecard();
    const validation = validateScorecard(scorecard);
    if (!validation.passed) process.exitCode = 1;
    const report = format === '--json' ? { ...scorecard, validation } : validation;
    process.stdout.write(format === '--markdown' && validation.passed ? scorecardMarkdown(scorecard) : JSON.stringify(report) + '\n');
  }
}
