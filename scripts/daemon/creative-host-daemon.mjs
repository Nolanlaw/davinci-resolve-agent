import { createHash, randomBytes, randomUUID, timingSafeEqual } from 'node:crypto';
import { createReadStream, mkdirSync, realpathSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { assertSafeNewOutput, writeNewFileExclusive } from './file-guard.mjs';
import { assertTargetFingerprint, HostActor, hostIdentity, TargetConflictError } from './host-actor.mjs';
import { JobLedger, JOB_STATES } from './job-ledger.mjs';
import { VramArbiter } from './vram-arbiter.mjs';

export const PROTOCOL_VERSION = 1;
export const DEFAULT_STATE_DIR = fileURLToPath(new URL('../../runtime/daemon', import.meta.url));
const LOOPBACK = '127.0.0.1';
const MAX_BODY_BYTES = 128 * 1024;
const MAX_TIMER_MS = 2_147_483_647;
const DISPATCH_WAIT_MS = 5_000;

function apiError(status, code, message) {
  return Object.assign(new Error(message), { status, code });
}

const invalid = message => apiError(400, 'INVALID_REQUEST', message);
const string = (maxLength = 512) => ({ type: 'string', minLength: 1, maxLength });
const integer = (minimum, maximum = Number.MAX_SAFE_INTEGER) => ({ type: 'integer', minimum, maximum });
const shape = (properties, required = []) => ({ type: 'object', properties, required, additionalProperties: false });
const pathList = { type: 'array', maxItems: 256, items: string(32_767) };
const budgetProperties = {
  estimatedVramMiB: integer(1),
  safetyMarginMiB: integer(0),
  onInsufficient: { enum: ['queue', 'recommend_proxy_first'] },
};
const jobSchema = shape({
  operation_key: string(), executor: string(), mode: { enum: ['read', 'write'] },
  windowsSession: { anyOf: [string(), integer(0)] }, hostApp: string(), hostInstanceKey: string(),
  gpuTier: { enum: ['none', 'light', 'heavy'] }, ...budgetProperties,
  expectedTargetFingerprint: {}, targetPath: string(32_767), sourcePaths: pathList,
  outputPath: string(32_767), allowedOutputRoots: { ...pathList, minItems: 1 },
  timeoutMs: integer(1, MAX_TIMER_MS), payload: { type: 'object' }, receipt: {},
}, ['operation_key']);
const transitionSchema = shape({
  state: { enum: JOB_STATES }, reason: string(), receipt: {}, detail: {}, result: {},
});
const newLeaseSchema = shape({
  ...budgetProperties, ownerId: string(), ttlMs: integer(1, MAX_TIMER_MS),
}, ['estimatedVramMiB']);
const pollLeaseSchema = shape({ leaseId: string() }, ['leaseId']);
const emptySchema = shape({});

// This validator implements the JSON Schema keywords used by the local protocol.
function validate(value, schema, field = 'body') {
  if (schema.anyOf) {
    if (schema.anyOf.some(candidate => {
      try { validate(value, candidate, field); return true; } catch { return false; }
    })) return;
    throw invalid(field + ' has an unsupported value');
  }
  if (schema.enum && !schema.enum.includes(value)) throw invalid(field + ' has an unsupported value');
  if (schema.type === 'object') {
    if (value === null || typeof value !== 'object' || Array.isArray(value)) {
      throw invalid(field + ' must be a JSON object');
    }
    for (const key of schema.required ?? []) {
      if (!Object.hasOwn(value, key)) throw invalid(field + '.' + key + ' is required');
    }
    for (const key of Object.keys(value)) {
      if (schema.properties && Object.hasOwn(schema.properties, key)) {
        validate(value[key], schema.properties[key], field + '.' + key);
      } else if (schema.additionalProperties === false) {
        throw invalid(field + ' has an unsupported property');
      }
    }
  } else if (schema.type === 'array') {
    if (!Array.isArray(value) || value.length < (schema.minItems ?? 0) || value.length > schema.maxItems) {
      throw invalid(field + ' has an invalid array length or type');
    }
    value.forEach((item, index) => validate(item, schema.items, field + '[' + index + ']'));
  } else if (schema.type === 'string') {
    if (typeof value !== 'string' || value.length < schema.minLength || value.length > schema.maxLength ||
        value.includes('\0') || !value.isWellFormed()) {
      throw invalid(field + ' must be a valid string within the allowed length');
    }
  } else if (schema.type === 'integer') {
    if (!Number.isSafeInteger(value) || value < schema.minimum || value > schema.maximum) {
      throw invalid(field + ' must be an integer within the allowed range');
    }
  }
}

async function readJson(request, schema, { allowEmpty = false } = {}) {
  if (Number(request.headers['content-length']) > MAX_BODY_BYTES) {
    throw apiError(413, 'BODY_TOO_LARGE', 'JSON body exceeds the local request limit');
  }
  let length = 0;
  const chunks = [];
  for await (const chunk of request.iterator({ destroyOnReturn: false })) {
    length += chunk.length;
    if (length > MAX_BODY_BYTES) throw apiError(413, 'BODY_TOO_LARGE', 'JSON body exceeds the local request limit');
    chunks.push(chunk);
  }
  if (!length && allowEmpty) return {};
  if (request.headers['content-type']?.split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
    throw apiError(415, 'JSON_REQUIRED', 'Content-Type must be application/json');
  }
  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)), (_key, value) => {
      if (typeof value === 'number' && !Number.isFinite(value)) throw invalid('A JSON number is out of range');
      return value;
    });
  } catch {
    throw invalid('Malformed JSON body');
  }
  if (schema) validate(parsed, schema);
  return parsed;
}

async function readFileFingerprint({ job, signal }) {
  const hash = createHash('sha256');
  const { targetPath, expectedTargetFingerprint } = job.spec;
  try {
    const before = statSync(targetPath, { bigint: true });
    if (!before.isFile()) throw invalid('A file fingerprint requires an ordinary file');
    for await (const chunk of createReadStream(targetPath, { signal })) hash.update(chunk);
    const after = statSync(targetPath, { bigint: true });
    if (['dev', 'ino', 'size', 'mtimeNs', 'ctimeNs'].some(field => before[field] !== after[field])) {
      throw new TargetConflictError(expectedTargetFingerprint, { changedDuringProbe: true });
    }
    return { sha256: hash.digest('hex') };
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
}

const builtInExecutors = new Map([
  ['noop', { execute: ({ job }) => job.spec.payload.result ?? { ok: true } }],
  ['delayed', {
    supportsCancellation: true,
    async execute({ job, signal, recordReceipt }) {
      recordReceipt({ executionId: randomUUID() }, 'executor_started');
      await delay(job.spec.payload.delayMs ?? 100, undefined, { signal });
      return job.spec.payload.result ?? { ok: true };
    },
  }],
  ['host_mock', {
    execute({ job, outputPath, recordReceipt }) {
      recordReceipt({ executionId: randomUUID() }, 'executor_started');
      if (outputPath) writeNewFileExclusive(outputPath, job.spec.payload.data ?? 'host_mock');
      return job.spec.payload.result ?? { outputPath: outputPath ?? null };
    },
  }],
  ['external', {}],
]);

class Jobs {
  #ledger;
  #vram;
  #executors;
  #actors = new Map();
  #entries = new Map();
  #closing = false;

  constructor(ledger, vram, executors) {
    this.#ledger = ledger;
    this.#vram = vram;
    this.#executors = new Map(builtInExecutors);
    for (const [name, executor] of Object.entries(executors)) {
      if (this.#executors.has(name) || typeof executor?.execute !== 'function') {
        throw new TypeError('Custom executors need a unique name and execute(context)');
      }
      this.#executors.set(name, executor);
    }
  }

  restore() {
    this.#ledger.recoverDispatched();
    for (const job of this.#ledger.inState('Unknown')) this.#schedule(job, true);
    for (const job of this.#ledger.inState('Queued')) this.#schedule(job);
  }

  #actor(spec) {
    const identity = hostIdentity(spec);
    const key = JSON.stringify(Object.values(identity));
    let actor = this.#actors.get(key);
    if (!actor) {
      actor = new HostActor(identity);
      this.#actors.set(key, actor);
    }
    return { actor, key };
  }

  #schedule(job, recovering = false) {
    const { actor, key } = this.#actor(job.spec);
    const entry = {
      actor, controller: new AbortController(), release: Promise.withResolvers(),
      reconciling: recovering || job.spec.executor === 'external', cancelRequested: false,
    };
    this.#entries.set(job.id, entry);
    if (recovering && job.spec.gpuTier === 'heavy') this.#vram.holdForReconciliation(job.id);
    actor.enqueue(job.id, job.spec.mode, () => recovering ? entry.release.promise : this.#run(job, entry))
      .catch(error => { process.stderr.write('Creative host job scheduling error: ' + error.code + '\n'); })
      .finally(() => {
        if (recovering && job.spec.gpuTier === 'heavy') this.#vram.releaseReconciliationHold(job.id);
        this.#entries.delete(job.id);
        if (actor.idle) this.#actors.delete(key);
      });
  }

  async #acquireVram(job, entry) {
    const { estimatedVramMiB, safetyMarginMiB, onInsufficient } = job.spec;
    let status = await this.#vram.requestLease({
      ownerId: job.id, estimatedVramMiB, safetyMarginMiB, onInsufficient, managed: true,
    });
    entry.leaseId = status.leaseId;
    while (status.decision === 'queued_for_vram') {
      if (entry.controller.signal.aborted) return status;
      const { decision, budget, warning } = status;
      this.#ledger.noteScheduling(job.id, { decision, budget, warning });
      await delay(150, undefined, { signal: entry.controller.signal });
      status = await this.#vram.pollLease(entry.leaseId);
    }
    return status;
  }

  async #run(job, entry) {
    const { spec, id } = job;
    const signal = entry.controller.signal;
    let deadline;
    try {
      if (signal.aborted) return;
      const executor = this.#executors.get(spec.executor);
      if (!executor) throw apiError(409, 'EXECUTOR_UNAVAILABLE', 'The registered executor is unavailable');
      let vram;
      if (spec.gpuTier === 'heavy') {
        vram = await this.#acquireVram(job, entry);
        if (signal.aborted) return;
        const { decision, budget, warning } = vram;
        this.#ledger.noteScheduling(id, { decision, budget, warning });
        if (decision !== 'granted') {
          this.#ledger.transition(id, 'Failed', {
            reason: decision, error: warning, queueWaitMs: vram.queueWaitMs,
          });
          return;
        }
      }
      const context = {
        job,
        signal,
        recordReceipt: (receipt, reason) => {
          if (!this.#closing) this.#ledger.recordReceipt(id, receipt, { reason });
        },
      };
      if (executor.prepare) context.prepared = await executor.prepare(context);
      if (signal.aborted) return;
      if (spec.outputPath) {
        context.outputPath = assertSafeNewOutput(spec.sourcePaths, spec.outputPath, spec);
      }
      if (Object.hasOwn(spec, 'expectedTargetFingerprint')) {
        const probe = executor.readTargetFingerprint ?? readFileFingerprint;
        await assertTargetFingerprint(spec.expectedTargetFingerprint, () => probe(context));
      }
      if (signal.aborted) return;
      this.#ledger.transition(id, 'Dispatched', {
        reason: 'executor_dispatched',
        ...(vram ? { queueWaitMs: vram.queueWaitMs } : {}),
      });
      deadline = setTimeout(() => {
        if (!this.#closing && this.#ledger.get(id).state === 'Dispatched') {
          this.#ledger.transition(id, 'Unknown', {
            reason: 'executor_timeout',
            error: { code: 'EXECUTOR_TIMEOUT', message: 'No confirmed execution result by the deadline' },
          });
        }
      }, spec.timeoutMs);
      if (spec.executor === 'external') {
        await entry.release.promise;
        return;
      }
      const completed = Promise.resolve(executor.execute(context)).then(result => ({ result }));
      const outcome = await Promise.race([completed, entry.release.promise]);
      if (this.#closing) return;
      const state = this.#ledger.get(id).state;
      this.#ledger.transition(id, 'Landed', {
        reason: state === 'Unknown' ? 'late_executor_receipt' : 'executor_completed',
        result: outcome.result, error: null,
      });
    } catch (thrown) {
      if (this.#closing) return;
      const error = thrown instanceof Error ? thrown : new Error('The executor threw a non-Error value');
      clearTimeout(deadline);
      const current = this.#ledger.get(id);
      if (current.state === 'Cancelled') return;
      if (current.state === 'Queued') {
        if (error.code === 'TARGET_CONFLICT') {
          this.#ledger.transition(id, 'Conflict', { reason: 'target_changed', error: error.detail });
        } else {
          this.#ledger.transition(id, 'Failed', {
            reason: 'pre_dispatch_check_failed',
            error: { code: error.code ?? 'PRE_DISPATCH_FAILED', message: error.message },
          });
        }
      } else if (entry.cancelRequested && error.name === 'AbortError') {
        this.#ledger.transition(id, 'Cancelled', { reason: 'executor_cancel_confirmed', error: null });
      } else {
        if (current.state === 'Dispatched') {
          this.#ledger.transition(id, 'Unknown', {
            reason: 'executor_result_unconfirmed',
            error: { code: 'EXECUTOR_RESULT_UNCONFIRMED', message: error.message },
          });
        }
        entry.reconciling = true;
        await entry.release.promise;
      }
    } finally {
      clearTimeout(deadline);
      if (entry.leaseId && !this.#closing) this.#vram.release(entry.leaseId);
    }
  }

  submit(input) {
    const original = this.#ledger.getByOperationKey(input.operation_key);
    if (original) return { job: original, reclaimed: true };
    const {
      receipt, executor = 'noop', mode = 'write', gpuTier = 'none', timeoutMs = 300_000, payload = {},
      windowsSession = 'current', hostApp = 'default', hostInstanceKey = 'default', sourcePaths = [],
      ...parameters
    } = input;
    const handler = this.#executors.get(executor);
    if (!handler) throw invalid('Unknown executor');
    if (gpuTier === 'heavy' && parameters.estimatedVramMiB === undefined) {
      throw invalid('estimatedVramMiB is required for a heavy job');
    }
    if (Object.hasOwn(parameters, 'expectedTargetFingerprint') &&
        (mode !== 'write' || !(handler.readTargetFingerprint || parameters.targetPath))) {
      throw invalid('An expected target fingerprint requires a write job and a target probe');
    }
    if (parameters.outputPath && mode !== 'write') throw invalid('An output path requires a write job');
    if (parameters.allowedOutputRoots && !parameters.outputPath) throw invalid('Output roots require an output path');
    if (executor === 'delayed' && Object.hasOwn(payload, 'delayMs')) {
      validate(payload.delayMs, integer(0, MAX_TIMER_MS), 'payload.delayMs');
    }
    if (executor === 'host_mock' && Object.hasOwn(payload, 'data') && typeof payload.data !== 'string') {
      throw invalid('payload.data must be a string');
    }
    const spec = {
      ...parameters, executor, mode, gpuTier, timeoutMs, payload, sourcePaths,
      windowsSession: String(windowsSession).toLowerCase(), hostApp: hostApp.toLowerCase(),
      hostInstanceKey: process.platform === 'win32' ? hostInstanceKey.toLowerCase() : hostInstanceKey,
    };
    const claim = this.#ledger.claim(spec, receipt);
    if (!claim.reclaimed) this.#schedule(claim.job);
    return claim;
  }

  get(jobId, byKey = false) {
    const job = byKey ? this.#ledger.getByOperationKey(jobId) : this.#ledger.get(jobId);
    if (!job) throw apiError(404, 'JOB_NOT_FOUND', 'Job not found');
    return { ...job, events: this.#ledger.events(job.id) };
  }

  transition(id, { state, receipt, reason = 'external_reconciliation', ...rest }) {
    const job = this.get(id);
    if (state === undefined) {
      if (receipt === undefined || receipt === null || Object.hasOwn(rest, 'result')) {
        throw invalid('A receipt or destination state is required');
      }
      this.#ledger.recordReceipt(id, receipt, { reason, detail: rest.detail });
      return this.get(id);
    }
    const entry = this.#entries.get(id);
    if (job.state !== 'Landed' && !entry?.reconciling) {
      throw apiError(409, 'JOB_NOT_RECONCILABLE', 'The job is not accepting external state transitions');
    }
    if (job.state === 'Queued' || ['Queued', 'Dispatched', 'Conflict'].includes(state)) {
      throw apiError(409, 'INVALID_JOB_TRANSITION', 'Execution state is controlled by the host scheduler');
    }
    if (state === 'Cancelled' && (receipt === undefined || receipt === null)) {
      throw invalid('A host cancellation receipt is required');
    }
    if (job.state === 'Unknown' && state !== 'Unknown' && receipt == null && rest.result == null) {
      throw invalid('Reconciling an unknown job requires a host receipt or result');
    }
    this.#ledger.transition(id, state, {
      ...rest, reason, ...(receipt === undefined ? {} : { receipt }),
      ...(['Landed', 'Cancelled'].includes(state) ? { error: null } : {}),
    });
    if (state !== 'Unknown') entry?.release.resolve();
    return this.get(id);
  }

  cancel(id) {
    const job = this.get(id);
    const entry = this.#entries.get(id);
    if (job.state === 'Cancelled') return { job };
    if (job.state === 'Queued') {
      this.#ledger.transition(id, 'Cancelled', { reason: 'cancelled_before_dispatch' });
      entry?.controller.abort();
      entry?.actor.removeQueued(id);
      return { job: this.get(id) };
    }
    if (job.state === 'Dispatched' && this.#executors.get(job.spec.executor)?.supportsCancellation && entry) {
      entry.cancelRequested = true;
      entry.controller.abort();
      return { job, cancellationRequested: true };
    }
    throw apiError(409, 'JOB_NOT_CANCELLABLE', 'Cancellation requires a queued job or an executor that can confirm it');
  }

  snapshot() {
    return {
      actors: Array.from(this.#actors.values(), actor => actor.snapshot()),
      jobs: this.#ledger.stats(),
    };
  }

  close() {
    this.#closing = true;
    try {
      this.#ledger.recoverDispatched('daemon_shutdown');
    } finally {
      for (const [id, entry] of this.#entries) {
        entry.controller.abort();
        entry.release.resolve();
        entry.actor.removeQueued(id);
      }
    }
  }
}

function send(response, status, value) {
  if (response.destroyed) return;
  const body = JSON.stringify(value);
  response.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
    'Cache-Control': 'no-store',
  });
  response.end(body);
}

function authenticate(request, state) {
  const [host, otherHost] = request.headersDistinct.host ?? [];
  if (otherHost !== undefined || (host !== LOOPBACK && host !== LOOPBACK + ':' + state.port)) {
    throw apiError(403, 'INVALID_HOST', 'The Host header must name the loopback daemon');
  }
  const [auth, otherAuth] = request.headersDistinct.authorization ?? [];
  const expected = 'Bearer ' + state.token;
  if (otherAuth !== undefined || typeof auth !== 'string' ||
      Buffer.byteLength(auth) !== expected.length || !timingSafeEqual(Buffer.from(auth), Buffer.from(expected))) {
    throw apiError(401, 'UNAUTHORIZED', 'A valid daemon Bearer token is required');
  }
}

function segment(encoded) {
  try { return decodeURIComponent(encoded); } catch { throw invalid('Invalid encoded route segment'); }
}

async function handle(request, response, service) {
  const { state, jobs, vram, close } = service;
  authenticate(request, state);
  const requireRunning = () => {
    if (service.closing) throw apiError(503, 'DAEMON_CLOSING', 'The daemon is shutting down');
  };
  const bodyJson = async (schema, options) => {
    const body = await readJson(request, schema, options);
    requireRunning();
    return body;
  };
  requireRunning();
  const delimiter = request.url.indexOf('?');
  const path = delimiter < 0 ? request.url : request.url.slice(0, delimiter);
  const query = new URLSearchParams(delimiter < 0 ? '' : request.url.slice(delimiter + 1));
  const method = request.method;
  if (method === 'GET' && path === '/health') {
    await vram.sampleMemory();
    requireRunning();
    return send(response, 200, {
      pid: state.pid, startedAt: state.startedAt, protocolVersion: state.protocolVersion,
      uptime: Math.max(0, (Date.now() - Date.parse(state.startedAt)) / 1_000),
      ...jobs.snapshot(), vram: vram.snapshot(),
    });
  }
  if (method === 'POST' && path === '/jobs') {
    const wait = query.get('wait');
    if (wait !== null && !['dispatch', 'none'].includes(wait)) throw invalid('Invalid submit wait mode');
    const input = await bodyJson(jobSchema);
    const { job, reclaimed } = jobs.submit(input);
    let current = jobs.get(job.id);
    const deadline = Date.now() + DISPATCH_WAIT_MS;
    if (wait === 'dispatch' || (wait === null && Object.hasOwn(current.spec, 'expectedTargetFingerprint'))) {
      while (current.state === 'Queued' && Date.now() < deadline && !service.closing && !response.destroyed) {
        await delay(20);
        if (!service.closing) current = jobs.get(job.id);
      }
    }
    if (current.state === 'Conflict') return send(response, 409, { ...current.error, job: current, reclaimed });
    return send(response, reclaimed ? 200 : 202, { job: current, reclaimed });
  }
  const byKey = /^\/jobs\/by-key\/([^/]+)$/.exec(path);
  if (method === 'GET' && byKey) return send(response, 200, { job: jobs.get(segment(byKey[1]), true) });
  const job = /^\/jobs\/([^/]+)(?:\/(transition|cancel))?$/.exec(path);
  if (job) {
    const id = segment(job[1]);
    if (method === 'GET' && !job[2]) return send(response, 200, { job: jobs.get(id) });
    if (method === 'POST' && job[2] === 'transition') {
      return send(response, 200, { job: jobs.transition(id, await bodyJson(transitionSchema)) });
    }
    if (method === 'POST' && job[2] === 'cancel') {
      await bodyJson(emptySchema, { allowEmpty: true });
      const cancelled = jobs.cancel(id);
      return send(response, cancelled.cancellationRequested ? 202 : 200, cancelled);
    }
  }
  if (method === 'POST' && path === '/vram/leases') {
    const body = await bodyJson();
    const polling = body && Object.hasOwn(body, 'leaseId');
    validate(body, polling ? pollLeaseSchema : newLeaseSchema);
    const status = polling ? await vram.pollLease(body.leaseId) : await vram.requestLease(body);
    return send(response, status.decision === 'queued_for_vram' ? 202 : 200, status);
  }
  const lease = /^\/vram\/leases\/([^/]+)(\/heartbeat)?$/.exec(path);
  if (lease) {
    const id = segment(lease[1]);
    if (method === 'POST' && lease[2]) {
      await bodyJson(emptySchema, { allowEmpty: true });
      return send(response, 200, vram.heartbeat(id));
    }
    if (method === 'DELETE' && !lease[2]) {
      vram.release(id);
      return send(response, 200, { released: true });
    }
  }
  if (method === 'POST' && path === '/shutdown') {
    await bodyJson(emptySchema, { allowEmpty: true });
    response.once('finish', () => { void close().catch(error => {
      process.stderr.write('Creative host shutdown error: ' + error.code + '\n');
      process.exitCode = 1;
    }); });
    return send(response, 202, { shuttingDown: true });
  }
  throw apiError(404, 'ROUTE_NOT_FOUND', 'Unknown daemon route');
}

function acquireSingleton(directory) {
  // A separate SQLite file gives us a kernel-released lock, including after SIGKILL.
  // Holding this transaction never blocks reads or writes in the job ledger.
  const lock = new DatabaseSync(join(directory, 'daemon.lock.sqlite'));
  try {
    lock.exec('PRAGMA busy_timeout = 0; BEGIN EXCLUSIVE;');
    return lock;
  } catch (error) {
    lock.close();
    if (error.errcode === 5) throw apiError(409, 'DAEMON_ALREADY_RUNNING', 'Daemon state directory is locked');
    throw error;
  }
}

function publishState(path, state) {
  const temporary = path + '.' + randomUUID() + '.new';
  try {
    writeFileSync(temporary, JSON.stringify(state) + '\n', { flag: 'wx', mode: 0o600 });
    renameSync(temporary, path);
  } finally {
    rmSync(temporary, { force: true });
  }
}

export async function startCreativeHostDaemon({
  stateDir = process.env.CREATIVE_HOST_DAEMON_STATE_DIR ?? DEFAULT_STATE_DIR,
  port = 0, host = LOOPBACK, executors = {}, probeGpuMemory, probeIntervalMs,
} = {}) {
  if (host !== LOOPBACK) throw invalid('The daemon can only bind to 127.0.0.1');
  validate(port, integer(0, 65_535), 'port');
  mkdirSync(stateDir, { recursive: true, mode: 0o700 });
  const directory = realpathSync.native(stateDir);
  const statePath = join(directory, 'daemon.json');
  const lock = acquireSingleton(directory);
  const state = {
    pid: process.pid, port, token: randomBytes(32).toString('hex'), startedAt: new Date().toISOString(),
    protocolVersion: PROTOCOL_VERSION, dbPath: join(directory, 'jobs.sqlite'),
  };
  let ledger;
  let vram;
  let jobs;
  let server;
  let published = false;
  let closePromise;
  const service = { state, closing: false, close };

  function close() {
    if (closePromise) return closePromise;
    service.closing = true;
    closePromise = (async () => {
      try {
        jobs?.close();
      } finally {
        try {
          vram?.close();
          if (server?.listening) {
            const deadline = setTimeout(() => server.closeAllConnections(), 2_500);
            try { await new Promise((done, reject) => server.close(error => error ? reject(error) : done())); }
            finally { clearTimeout(deadline); }
          }
        } finally {
          try {
            if (published) rmSync(statePath, { force: true });
          } finally {
            try { ledger?.close(); } finally { lock.close(); }
          }
        }
      }
    })();
    return closePromise;
  }

  try {
    ledger = new JobLedger(state.dbPath);
    vram = new VramArbiter({
      probeGpuMemory, probeIntervalMs,
      leaseStore: { load: () => ledger.loadVramLease(), save: lease => ledger.saveVramLease(lease) },
    });
    jobs = new Jobs(ledger, vram, executors);
    Object.assign(service, { jobs, vram });
    server = createServer({ requestTimeout: 15_000, headersTimeout: 5_000 }, (request, response) => {
      void handle(request, response, service).catch(error => {
        request.resume();
        if (response.headersSent) return response.destroy();
        send(response, error.status ?? 500, {
          code: error.status ? error.code : 'INTERNAL_ERROR',
          message: error.status ? error.message : 'The daemon could not complete the request',
        });
      });
    });
    await new Promise((done, reject) => {
      server.once('error', reject);
      server.listen(port, host, () => { server.removeListener('error', reject); done(); });
    });
    state.port = server.address().port;
    jobs.restore();
    publishState(statePath, state);
    published = true;
    return { state, close };
  } catch (error) {
    await close();
    throw error;
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const { values } = parseArgs({
      options: { 'state-dir': { type: 'string' }, port: { type: 'string' }, host: { type: 'string' } },
    });
    if (values.port !== undefined && !/^\d+$/.test(values.port)) throw invalid('Invalid daemon port');
    const daemon = await startCreativeHostDaemon({
      stateDir: values['state-dir'], port: values.port === undefined ? 0 : Number(values.port), host: values.host,
    });
    for (const signal of ['SIGINT', 'SIGTERM']) {
      process.once(signal, () => { void daemon.close().catch(error => {
        process.stderr.write('Creative host shutdown error: ' + error.code + '\n');
        process.exitCode = 1;
      }); });
    }
  } catch (error) {
    process.stderr.write('Creative host daemon: ' + error.message + '\n');
    process.exitCode = 1;
  }
}
