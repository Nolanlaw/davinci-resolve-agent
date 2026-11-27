import { isDeepStrictEqual } from 'node:util';

export function hostIdentity({ windowsSession, hostApp, hostInstanceKey }) {
  return { windowsSession, hostApp, hostInstanceKey };
}

function difference(expected, observed) {
  const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  if (!record(expected) || !record(observed)) return [{ field: null, expected, observed }];
  const diff = [];
  for (const field of new Set([...Object.keys(expected), ...Object.keys(observed)])) {
    const hasExpected = Object.hasOwn(expected, field);
    const hasObserved = Object.hasOwn(observed, field);
    if (hasExpected && hasObserved && isDeepStrictEqual(expected[field], observed[field])) continue;
    const entry = { field };
    if (hasExpected) entry.expected = expected[field];
    if (hasObserved) entry.observed = observed[field];
    diff.push(entry);
  }
  return diff;
}

export class TargetConflictError extends Error {
  constructor(expected, observed) {
    super('The host target changed before dispatch');
    this.code = 'TARGET_CONFLICT';
    this.detail = { code: this.code, expected, observed, diff: difference(expected, observed), action: 'reconcile_or_work_copy' };
  }
}

export async function assertTargetFingerprint(expected, readTargetFingerprint) {
  const observed = await readTargetFingerprint();
  if (observed === undefined) {
    throw Object.assign(new Error('The executor returned no target fingerprint'), { code: 'FINGERPRINT_UNAVAILABLE' });
  }
  if (!isDeepStrictEqual(expected, observed)) throw new TargetConflictError(expected, observed);
}

export class HostActor {
  #queue = [];
  #active = new Map();
  #writer = false;

  constructor(identity) {
    this.identity = identity;
  }

  enqueue(id, mode, run) {
    const { promise, resolve, reject } = Promise.withResolvers();
    this.#queue.push({ id, mode, run, resolve, reject });
    this.#drain();
    return promise;
  }

  removeQueued(id) {
    const index = this.#queue.findIndex(entry => entry.id === id);
    if (index < 0) return;
    const [entry] = this.#queue.splice(index, 1);
    entry.resolve();
    this.#drain();
  }

  #drain() {
    while (!this.#writer && this.#queue.length) {
      const { mode } = this.#queue[0];
      if (mode === 'write' && this.#active.size) return;
      const entry = this.#queue.shift();
      this.#active.set(entry.id, mode);
      this.#writer = mode === 'write';
      void this.#run(entry);
    }
  }

  async #run(entry) {
    try {
      await Promise.resolve().then(entry.run);
      entry.resolve();
    } catch (error) {
      entry.reject(error);
    } finally {
      this.#active.delete(entry.id);
      if (entry.mode === 'write') this.#writer = false;
      this.#drain();
    }
  }

  get idle() {
    return !this.#queue.length && !this.#active.size;
  }

  snapshot() {
    return {
      ...this.identity,
      queued: this.#queue.map(({ id, mode }) => ({ id, mode })),
      active: Array.from(this.#active, ([id, mode]) => ({ id, mode })),
    };
  }
}
