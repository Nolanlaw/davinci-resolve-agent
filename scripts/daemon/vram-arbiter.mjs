import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { promisify } from 'node:util';

const exec = promisify(execFile);
export const DEFAULT_SAFETY_MARGIN_MIB = 768;
const DEFAULT_TTL_MS = 30_000;
const MAX_TIMER_MS = 2_147_483_647;

function validMemory({ totalMiB, usedMiB, freeMiB }) {
  return [totalMiB, usedMiB, freeMiB].every(value => Number.isSafeInteger(value) && value >= 0) &&
    totalMiB > 0 && usedMiB <= totalMiB && freeMiB <= totalMiB;
}

export async function probeGpuMemory() {
  const { stdout } = await exec('nvidia-smi', [
    '--query-gpu=memory.total,memory.used,memory.free', '--format=csv,noheader,nounits',
  ], { windowsHide: true, timeout: 2_000, maxBuffer: 16_384 });
  const row = stdout.trim().split(/\r?\n/, 1)[0];
  if (!/^\d+,\s*\d+,\s*\d+$/.test(row)) throw new Error('Invalid GPU memory sample');
  const [totalMiB, usedMiB, freeMiB] = row.split(',').map(Number);
  const memory = { totalMiB, usedMiB, freeMiB };
  if (!validMemory(memory)) throw new Error('Invalid GPU memory sample');
  return memory;
}

function leaseError(status, code, message) {
  return Object.assign(new Error(message), { status, code });
}

export class VramArbiter {
  #probe;
  #probeIntervalMs;
  #queueTtlMs;
  #saveLease;
  #entries = new Map();
  #active = null;
  #reconciling = new Set();
  #memory = null;
  #probeStatus = 'not_sampled';
  #sampling = null;
  #pumping = null;
  #timer;
  #closed = false;

  constructor({
    probeGpuMemory: probe = probeGpuMemory, probeIntervalMs = 1_000, queueTtlMs = 60_000, leaseStore,
  } = {}) {
    this.#probe = probe;
    this.#probeIntervalMs = probeIntervalMs;
    this.#queueTtlMs = queueTtlMs;
    this.#saveLease = leaseStore?.save;
    const restored = leaseStore?.load();
    if (restored?.deadline > Date.now()) {
      this.#active = restored;
      this.#entries.set(restored.leaseId, restored);
      this.#arm();
    }
  }

  sampleMemory() {
    if (!this.#sampling) {
      this.#sampling = Promise.resolve().then(this.#probe).then(memory => {
        if (!validMemory(memory)) throw new Error('Invalid GPU memory sample');
        const { totalMiB, usedMiB, freeMiB } = memory;
        this.#memory = { totalMiB, usedMiB, freeMiB };
        this.#probeStatus = 'available';
      }).catch(() => {
        this.#memory = null;
        this.#probeStatus = 'unavailable';
      }).finally(() => {
        this.#sampling = null;
      });
    }
    return this.#sampling;
  }

  #waiting() {
    return Array.from(this.#entries.values()).filter(entry => entry.decision === 'queued_for_vram');
  }

  #reap() {
    const now = Date.now();
    for (const entry of this.#entries.values()) {
      if (entry.deadline > now) continue;
      this.#entries.delete(entry.leaseId);
      if (this.#active === entry) this.#active = null;
    }
  }

  #arm() {
    clearTimeout(this.#timer);
    if (this.#closed) return;
    let next = Infinity;
    for (const { deadline } of this.#entries.values()) next = Math.min(next, deadline);
    if (!this.#active && !this.#reconciling.size && !this.#pumping && this.#waiting().length) {
      next = Math.min(next, Date.now() + this.#probeIntervalMs);
    }
    if (Number.isFinite(next)) {
      this.#timer = setTimeout(() => { void this.#pump(); }, Math.max(1, next - Date.now()));
      this.#timer.unref();
    }
  }

  #pump() {
    this.#reap();
    if (this.#pumping) return this.#pumping;
    if (this.#closed || this.#active || this.#reconciling.size || !this.#waiting().length) {
      this.#arm();
      return Promise.resolve();
    }
    this.#pumping = this.sampleMemory().then(() => {
      this.#reap();
      if (this.#closed || this.#reconciling.size) return;
      for (const entry of this.#waiting()) {
        const availableMiB = this.#memory?.freeMiB ?? null;
        if (availableMiB !== null && availableMiB >= entry.requiredMiB) {
          const grantedAt = Date.now();
          const grant = {
            ...entry, decision: 'granted', grantedAt, warning: null,
            deadline: entry.managed ? Infinity : grantedAt + entry.ttlMs,
          };
          if (!entry.managed) this.#saveLease?.(grant);
          Object.assign(entry, grant);
          this.#active = entry;
          break;
        }
        entry.warning = {
          code: availableMiB === null ? 'GPU_PROBE_UNAVAILABLE' : 'VRAM_BUDGET_EXCEEDED',
          requiredMiB: entry.requiredMiB,
          availableMiB,
          message: availableMiB === null
            ? 'GPU memory is unavailable for measurement'
            : 'The memory estimate plus the safety margin exceeds available GPU memory',
        };
        if (availableMiB !== null && (entry.onInsufficient === 'recommend_proxy_first' ||
            entry.requiredMiB > this.#memory.totalMiB)) {
          entry.decision = 'recommend_proxy_first';
          continue;
        }
        break;
      }
    }).finally(() => {
      this.#pumping = null;
      this.#arm();
    });
    return this.#pumping;
  }

  #lookup(leaseId) {
    this.#reap();
    const entry = this.#entries.get(leaseId);
    if (!entry) throw leaseError(404, 'LEASE_NOT_FOUND', 'GPU lease or queue ticket expired or was released');
    return entry;
  }

  #view(entry) {
    const { leaseId, ownerId, estimatedVramMiB, safetyMarginMiB, requiredMiB, decision, warning } = entry;
    return {
      leaseId,
      decision,
      queueWaitMs: (entry.grantedAt ?? Date.now()) - entry.queuedAt,
      budget: { estimatedVramMiB, safetyMarginMiB, requiredMiB },
      memory: this.#memory,
      warning,
      ...(decision === 'granted' ? {
        lease: {
          leaseId, ownerId, ttlMs: entry.ttlMs, grantedAt: entry.grantedAt,
          expiresAt: entry.managed ? null : entry.deadline,
        },
      } : {}),
    };
  }

  async requestLease({
    ownerId = null, estimatedVramMiB, safetyMarginMiB = DEFAULT_SAFETY_MARGIN_MIB,
    ttlMs = DEFAULT_TTL_MS, onInsufficient = 'queue', managed = false,
  }) {
    if (this.#closed) throw leaseError(503, 'DAEMON_CLOSING', 'GPU arbitration is closing');
    const requiredMiB = estimatedVramMiB + safetyMarginMiB;
    if (!Number.isSafeInteger(estimatedVramMiB) || estimatedVramMiB < 1 ||
        !Number.isSafeInteger(safetyMarginMiB) || safetyMarginMiB < 0 || !Number.isSafeInteger(requiredMiB) ||
        !Number.isSafeInteger(ttlMs) || ttlMs < 1 || ttlMs > MAX_TIMER_MS ||
        !['queue', 'recommend_proxy_first'].includes(onInsufficient)) {
      throw leaseError(400, 'INVALID_VRAM_BUDGET', 'Invalid GPU memory estimate, safety margin, or lease policy');
    }
    const leaseId = randomUUID();
    const queuedAt = Date.now();
    this.#entries.set(leaseId, {
      leaseId, ownerId, estimatedVramMiB, safetyMarginMiB, requiredMiB, ttlMs, onInsufficient,
      managed, queuedAt, deadline: managed ? Infinity : queuedAt + this.#queueTtlMs,
      decision: 'queued_for_vram', warning: null,
    });
    await this.#pump();
    return this.#view(this.#lookup(leaseId));
  }

  async pollLease(leaseId) {
    const entry = this.#lookup(leaseId);
    if (!entry.managed && entry !== this.#active) entry.deadline = Date.now() + this.#queueTtlMs;
    await this.#pump();
    return this.#view(this.#lookup(leaseId));
  }

  heartbeat(leaseId) {
    const entry = this.#lookup(leaseId);
    if (entry !== this.#active) throw leaseError(409, 'LEASE_NOT_ACTIVE', 'GPU lease has not been granted');
    if (!entry.managed) {
      const deadline = Date.now() + entry.ttlMs;
      this.#saveLease?.({ ...entry, deadline });
      entry.deadline = deadline;
    }
    this.#arm();
    return this.#view(entry);
  }

  release(leaseId) {
    const entry = this.#lookup(leaseId);
    if (entry === this.#active && !entry.managed) this.#saveLease?.(null);
    this.#entries.delete(leaseId);
    if (entry === this.#active) this.#active = null;
    void this.#pump();
  }

  holdForReconciliation(jobId) {
    this.#reconciling.add(jobId);
    this.#arm();
  }

  releaseReconciliationHold(jobId) {
    this.#reconciling.delete(jobId);
    void this.#pump();
  }

  snapshot() {
    this.#reap();
    return {
      memory: this.#memory,
      probeStatus: this.#probeStatus,
      lease: this.#active ? this.#view(this.#active).lease : null,
      queued: this.#waiting().map(({ leaseId, ownerId, queuedAt }) => ({
        leaseId, ownerId, queueWaitMs: Date.now() - queuedAt,
      })),
      reconciliationHolds: [...this.#reconciling],
    };
  }

  close() {
    this.#closed = true;
    clearTimeout(this.#timer);
    this.#entries.clear();
    this.#active = null;
    this.#reconciling.clear();
  }
}
