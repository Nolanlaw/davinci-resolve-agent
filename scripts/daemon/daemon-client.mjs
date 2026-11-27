import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import { join, resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { DEFAULT_STATE_DIR, PROTOCOL_VERSION } from './creative-host-daemon.mjs';

const daemonScript = fileURLToPath(new URL('./creative-host-daemon.mjs', import.meta.url));
const defaultStateDir = () => process.env.CREATIVE_HOST_DAEMON_STATE_DIR ?? DEFAULT_STATE_DIR;
const stoppedStates = ['Unknown', 'Landed', 'ReopenVerified', 'Failed', 'Cancelled', 'Conflict'];
const jobPath = id => '/jobs/' + encodeURIComponent(id);
const leasePath = id => '/vram/leases/' + encodeURIComponent(id);

function alive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code !== 'ESRCH' && error.code !== 'EPERM') throw error;
    return error.code === 'EPERM';
  }
}

function validConnection(state) {
  return state && Number.isInteger(state.port) && state.port > 0 && state.port <= 65_535 &&
    typeof state.token === 'string' && /^[a-f0-9]{64}$/.test(state.token);
}

export function readDaemonState(stateDir = defaultStateDir()) {
  let state;
  try {
    state = JSON.parse(readFileSync(join(stateDir, 'daemon.json'), 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT' || error instanceof SyntaxError) return null;
    throw error;
  }
  return validConnection(state) && state.protocolVersion === PROTOCOL_VERSION &&
    Number.isSafeInteger(state.pid) && state.pid > 0 && typeof state.startedAt === 'string' &&
    Number.isFinite(Date.parse(state.startedAt)) && typeof state.dbPath === 'string'
    ? state : null;
}

export class DaemonHttpError extends Error {
  constructor(status, body) {
    super(body?.message ?? body?.code ?? 'Daemon request failed with HTTP ' + status);
    this.name = 'DaemonHttpError';
    this.status = status;
    this.code = body?.code;
    this.body = body;
  }
}

export class DaemonClient {
  #port;
  #token;
  #timeoutMs;

  constructor(state, { timeoutMs = 10_000 } = {}) {
    if (!validConnection(state)) throw new TypeError('A valid loopback daemon connection is required');
    this.#port = state.port;
    this.#token = state.token;
    this.#timeoutMs = timeoutMs;
  }

  #request(method, path, body, { timeoutMs = this.#timeoutMs, signal } = {}) {
    const payload = body === undefined ? undefined : JSON.stringify(body);
    const watchdog = AbortSignal.timeout(timeoutMs);
    const headers = { Authorization: 'Bearer ' + this.#token };
    if (payload !== undefined) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = Buffer.byteLength(payload);
    }
    return new Promise((done, reject) => {
      const request = httpRequest({
        hostname: '127.0.0.1', port: this.#port, method, path, headers, agent: false,
        signal: signal ? AbortSignal.any([signal, watchdog]) : watchdog,
      }, response => {
        const chunks = [];
        response.on('data', chunk => chunks.push(chunk));
        response.once('error', reject);
        response.once('end', () => {
          try {
            const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            if (response.statusCode >= 200 && response.statusCode < 300) return done(parsed);
            reject(new DaemonHttpError(response.statusCode, parsed));
          } catch (error) {
            reject(error);
          }
        });
      });
      request.once('error', reject);
      request.end(payload);
    });
  }

  health(options) {
    return this.#request('GET', '/health', undefined, options);
  }

  submitOrReclaimJob(job, { waitForDispatch, ...options } = {}) {
    const wait = waitForDispatch === undefined ? '' : '?wait=' + (waitForDispatch ? 'dispatch' : 'none');
    return this.#request('POST', '/jobs' + wait, job, options);
  }

  async getJob(id, options) {
    return (await this.#request('GET', jobPath(id), undefined, options)).job;
  }

  async getJobByKey(key, options) {
    return (await this.#request('GET', '/jobs/by-key/' + encodeURIComponent(key), undefined, options)).job;
  }

  async waitForJob(id, { states = stoppedStates, timeoutMs = 30_000, pollIntervalMs = 30, signal } = {}) {
    const expires = Date.now() + timeoutMs;
    let job;
    while (Date.now() < expires) {
      job = await this.getJob(id, { timeoutMs: Math.max(1, Math.min(this.#timeoutMs, expires - Date.now())), signal });
      if (states.includes(job.state)) return job;
      await delay(Math.max(1, Math.min(pollIntervalMs, expires - Date.now())), undefined, { signal });
    }
    throw Object.assign(new Error('The job did not reach a requested state before the wait expired'), {
      code: 'JOB_WAIT_TIMEOUT', job,
    });
  }

  async transitionJob(id, transition, options) {
    return (await this.#request('POST', jobPath(id) + '/transition', transition, options)).job;
  }

  async cancelJob(id, options) {
    return (await this.#request('POST', jobPath(id) + '/cancel', {}, options)).job;
  }

  requestVramLease(budget, options) {
    return this.#request('POST', '/vram/leases', budget, options);
  }

  heartbeatVramLease(id, options) {
    return this.#request('POST', leasePath(id) + '/heartbeat', {}, options);
  }

  releaseVramLease(id, options) {
    return this.#request('DELETE', leasePath(id), undefined, options);
  }

  // The callback receives its lease and an AbortSignal for a lost lease or caller cancellation.
  // A budget recommendation or an expired queue wait is returned without invoking the callback.
  async withVramLease(budget, run, { waitTimeoutMs = 60_000, pollIntervalMs = 150, signal } = {}) {
    const deadline = Date.now() + waitTimeoutMs;
    let status = await this.requestVramLease(budget, { signal });
    const id = status.leaseId;
    try {
      while (status.decision === 'queued_for_vram' && Date.now() < deadline) {
        await delay(Math.min(pollIntervalMs, deadline - Date.now()), undefined, { signal });
        status = await this.requestVramLease({ leaseId: id }, { signal });
      }
      if (status.decision !== 'granted') return status;
      const stopped = new AbortController();
      const workSignal = signal ? AbortSignal.any([signal, stopped.signal]) : stopped.signal;
      const period = Math.max(1, Math.floor(status.lease.ttlMs / 3));
      const heartbeat = (async () => {
        try {
          while (!workSignal.aborted) {
            await delay(period, undefined, { signal: workSignal });
            await this.heartbeatVramLease(id, { timeoutMs: period, signal: workSignal });
          }
        } catch (error) {
          if (!workSignal.aborted) stopped.abort(error);
        }
      })();
      try {
        workSignal.throwIfAborted();
        const result = await run(status.lease, workSignal);
        workSignal.throwIfAborted();
        return result;
      } finally {
        stopped.abort();
        await heartbeat;
      }
    } finally {
      await this.releaseVramLease(id).catch(error => {
        if (error.status !== 404) throw error;
      });
    }
  }

  shutdown(options) {
    return this.#request('POST', '/shutdown', {}, options);
  }
}

async function connected(stateDir, timeoutMs) {
  const state = readDaemonState(stateDir);
  if (!state || !alive(state.pid)) return null;
  const client = new DaemonClient(state);
  try {
    const health = await client.health({ timeoutMs });
    return health.pid === state.pid && health.startedAt === state.startedAt &&
      health.protocolVersion === state.protocolVersion ? client : null;
  } catch {
    return null;
  }
}

export async function ensureDaemonRunning({ stateDir = defaultStateDir(), timeoutMs = 12_000 } = {}) {
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1) throw new TypeError('A positive startup timeout is required');
  const directory = resolve(stateDir);
  const deadline = Date.now() + timeoutMs;
  const client = await connected(directory, Math.min(timeoutMs, 2_500));
  if (client) return client;
  if (Date.now() >= deadline) throw new Error('Creative host daemon health check timed out');

  const child = spawn(process.execPath, [daemonScript, '--state-dir', directory], {
    detached: true, windowsHide: true, stdio: 'ignore',
  });
  let spawnError;
  child.once('error', error => { spawnError = error; });
  child.unref();

  while (Date.now() < deadline) {
    const healthy = await connected(directory, Math.max(1, Math.min(2_500, deadline - Date.now())));
    if (healthy) return healthy;
    if (spawnError) throw spawnError;
    await delay(Math.max(1, Math.min(75, deadline - Date.now())));
  }
  throw new Error('Creative host daemon did not publish a healthy local endpoint within the startup timeout');
}
