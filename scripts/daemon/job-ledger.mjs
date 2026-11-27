import { randomUUID } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';

const transitions = {
  Queued: ['Dispatched', 'Failed', 'Cancelled', 'Conflict'],
  Dispatched: ['Unknown', 'Landed', 'Failed', 'Cancelled', 'Conflict'],
  Unknown: ['Landed', 'Failed'],
  Landed: ['ReopenVerified'],
  ReopenVerified: [],
  Failed: [],
  Cancelled: [],
  Conflict: [],
};

export const JOB_STATES = Object.freeze(Object.keys(transitions));

const now = () => new Date().toISOString();
const json = value => JSON.stringify(value ?? null);

function jobFromRow(row) {
  if (!row) return null;
  return {
    id: row.id,
    operation_key: row.operation_key,
    state: row.state,
    spec: JSON.parse(row.spec_json),
    receipt: JSON.parse(row.receipt_json),
    result: JSON.parse(row.result_json),
    error: JSON.parse(row.error_json),
    scheduling: JSON.parse(row.scheduling_json),
    queueWaitMs: row.queue_wait_ms,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
  };
}

function ledgerError(status, code, message) {
  return Object.assign(new Error(message), { status, code });
}

export class JobLedger {
  #db;

  constructor(dbPath) {
    this.#db = new DatabaseSync(dbPath);
    try {
      this.#db.exec(
        'PRAGMA busy_timeout = 5000; PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL; PRAGMA foreign_keys = ON;',
      );
      this.#db.exec(`
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY NOT NULL,
          operation_key TEXT NOT NULL UNIQUE,
          state TEXT NOT NULL CHECK (state IN ('Queued', 'Dispatched', 'Unknown', 'Landed', 'ReopenVerified', 'Failed', 'Cancelled', 'Conflict')),
          spec_json TEXT NOT NULL,
          receipt_json TEXT NOT NULL DEFAULT 'null',
          result_json TEXT NOT NULL DEFAULT 'null',
          error_json TEXT NOT NULL DEFAULT 'null',
          scheduling_json TEXT NOT NULL DEFAULT 'null',
          queue_wait_ms INTEGER,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_events (
          event_id INTEGER PRIMARY KEY,
          job_id TEXT NOT NULL REFERENCES jobs(id),
          from_state TEXT,
          to_state TEXT NOT NULL,
          reason TEXT NOT NULL,
          detail_json TEXT NOT NULL,
          at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS job_events_job ON job_events(job_id, event_id);
        CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
        CREATE TABLE IF NOT EXISTS vram_lease (
          slot INTEGER PRIMARY KEY CHECK (slot = 1),
          lease_json TEXT NOT NULL
        );
      `);
    } catch (error) {
      this.#db.close();
      throw error;
    }
  }

  #transaction(run) {
    this.#db.exec('BEGIN IMMEDIATE');
    try {
      const result = run();
      this.#db.exec('COMMIT');
      return result;
    } catch (error) {
      this.#db.exec('ROLLBACK');
      throw error;
    }
  }

  #row(id) {
    return this.#db.prepare('SELECT * FROM jobs WHERE id = ?').get(id);
  }

  #requireRow(id) {
    const row = this.#row(id);
    if (!row) throw ledgerError(404, 'JOB_NOT_FOUND', 'Job not found');
    return row;
  }

  #event(id, from, to, reason, detail, at) {
    this.#db.prepare(
      'INSERT INTO job_events (job_id, from_state, to_state, reason, detail_json, at) VALUES (?, ?, ?, ?, ?, ?)',
    ).run(id, from, to, reason, json(detail), at);
  }

  claim(spec, receipt) {
    return this.#transaction(() => {
      const original = this.getByOperationKey(spec.operation_key);
      if (original) return { job: original, reclaimed: true };
      const id = randomUUID();
      const at = now();
      this.#db.prepare(
        'INSERT INTO jobs (id, operation_key, state, spec_json, receipt_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
      ).run(id, spec.operation_key, 'Queued', json(spec), json(receipt), at, at);
      this.#event(id, null, 'Queued', 'submitted', receipt === undefined ? null : { receipt }, at);
      return { job: this.get(id), reclaimed: false };
    });
  }

  get(id) {
    return jobFromRow(this.#row(id));
  }

  getByOperationKey(key) {
    return jobFromRow(this.#db.prepare('SELECT * FROM jobs WHERE operation_key = ?').get(key));
  }

  events(id) {
    return this.#db.prepare(
      'SELECT from_state, to_state, reason, detail_json, at FROM job_events WHERE job_id = ? ORDER BY event_id',
    ).all(id).map(({ detail_json, ...event }) => ({ ...event, detail: JSON.parse(detail_json) }));
  }

  inState(state) {
    return this.#db.prepare('SELECT * FROM jobs WHERE state = ? ORDER BY rowid').all(state).map(jobFromRow);
  }

  stats() {
    const counts = Object.fromEntries(JOB_STATES.map(state => [state, 0]));
    for (const { state, count } of this.#db.prepare('SELECT state, count(*) AS count FROM jobs GROUP BY state').all()) {
      counts[state] = count;
    }
    return counts;
  }

  #apply(row, to, changes) {
    const from = row.state;
    if (!transitions[from].includes(to)) {
      throw ledgerError(409, 'INVALID_JOB_TRANSITION', 'Invalid job transition from ' + from + ' to ' + to);
    }
    const at = now();
    this.#db.prepare(
      'UPDATE jobs SET state = ?, receipt_json = ?, result_json = ?, error_json = ?, queue_wait_ms = ?, updated_at = ? WHERE id = ?',
    ).run(
      to,
      Object.hasOwn(changes, 'receipt') ? json(changes.receipt) : row.receipt_json,
      Object.hasOwn(changes, 'result') ? json(changes.result) : row.result_json,
      Object.hasOwn(changes, 'error') ? json(changes.error) : row.error_json,
      changes.queueWaitMs ?? row.queue_wait_ms,
      at,
      row.id,
    );
    const detail = {};
    for (const field of ['detail', 'receipt', 'result', 'error', 'queueWaitMs']) {
      if (Object.hasOwn(changes, field)) detail[field] = changes[field];
    }
    this.#event(row.id, from, to, changes.reason ?? 'transition', Object.keys(detail).length ? detail : null, at);
    return this.get(row.id);
  }

  transition(id, to, changes = {}) {
    return this.#transaction(() => this.#apply(this.#requireRow(id), to, changes));
  }

  recordReceipt(id, receipt, { reason = 'host_receipt_recorded', detail } = {}) {
    return this.#transaction(() => {
      const row = this.#requireRow(id);
      if (!['Dispatched', 'Unknown', 'Landed'].includes(row.state)) {
        throw ledgerError(409, 'INVALID_JOB_TRANSITION', 'The job is not accepting host receipts');
      }
      const at = now();
      this.#db.prepare('UPDATE jobs SET receipt_json = ?, updated_at = ? WHERE id = ?').run(json(receipt), at, id);
      this.#event(id, row.state, row.state, reason, { receipt, ...(detail === undefined ? {} : { detail }) }, at);
      return this.get(id);
    });
  }

  noteScheduling(id, decision) {
    const encoded = json(decision);
    this.#db.prepare(
      "UPDATE jobs SET scheduling_json = ?, updated_at = ? WHERE id = ? AND state = 'Queued' AND scheduling_json <> ?",
    ).run(encoded, now(), id, encoded);
  }

  recoverDispatched(reason = 'daemon_restart') {
    return this.#transaction(() => {
      const pending = this.#db.prepare("SELECT * FROM jobs WHERE state = 'Dispatched' ORDER BY rowid").all();
      return pending.map(row => this.#apply(row, 'Unknown', { reason }));
    });
  }

  loadVramLease() {
    const stored = this.#db.prepare('SELECT lease_json FROM vram_lease WHERE slot = 1').get();
    return stored ? JSON.parse(stored.lease_json) : null;
  }

  saveVramLease(lease) {
    if (lease) {
      this.#db.prepare('INSERT OR REPLACE INTO vram_lease (slot, lease_json) VALUES (1, ?)').run(json(lease));
    } else {
      this.#db.exec('DELETE FROM vram_lease WHERE slot = 1');
    }
  }

  close() {
    this.#db.close();
  }
}
