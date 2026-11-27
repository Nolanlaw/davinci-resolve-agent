import { createHash, randomUUID } from 'node:crypto';
import {
  closeSync, copyFileSync, existsSync, fsyncSync, fstatSync, mkdirSync, openSync, readdirSync,
  readSync, renameSync, rmSync, writeFileSync,
} from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { canonicalJson, sha256CanonicalJson } from './color-pipeline-contract.mjs';

export const ARTIFACT_KINDS = Object.freeze(['transcript', 'matte', 'feature', 'proxy', 'contact_sheet', 'scope_stats']);
const KEY = /^[0-9a-f]{64}$/;
const isHash = value => typeof value === 'string' && value.length === 64 && KEY.test(value);
const cacheError = (code, message) => Object.assign(new Error(message), { code });

export function computeCacheKey({ artifactKind, inputHashes, algorithmVersion, modelVersion = null,
  decoderVersion = null, frameRange = null, colorContractHash = null, cropBox = null, extraParams = null } = {}) {
  if (!ARTIFACT_KINDS.includes(artifactKind)) throw new TypeError('Unsupported cache artifact kind');
  if (!Array.isArray(inputHashes) || !inputHashes.length || Array.from(inputHashes).some(hash => !isHash(hash))) {
    throw new TypeError('Cache inputHashes must be an ordered, non-empty list of SHA-256 hashes');
  }
  if (typeof algorithmVersion !== 'string' || !algorithmVersion.trim() ||
      [modelVersion, decoderVersion].some(version => version !== null && (typeof version !== 'string' || !version.trim()))) {
    throw new TypeError('Invalid cache algorithm, model, or decoder version');
  }
  if (colorContractHash !== null && !isHash(colorContractHash)) throw new TypeError('Invalid color contract hash');
  return sha256CanonicalJson({ schema: 'creative-artifact-cache/v1', artifactKind, inputHashes, algorithmVersion,
    modelVersion, decoderVersion, frameRange, colorContractHash, cropBox, extraParams });
}

function digestFile(path) {
  const fd = openSync(path, 'r');
  try {
    const initial = fstatSync(fd, { bigint: true });
    if (!initial.isFile()) throw new Error('Cache object is not a regular file');
    const hash = createHash('sha256');
    const chunk = Buffer.allocUnsafe(1024 * 1024);
    let size = 0;
    for (let length; (length = readSync(fd, chunk, 0, chunk.length, null)) > 0;) {
      size += length;
      hash.update(chunk.subarray(0, length));
    }
    const final = fstatSync(fd, { bigint: true });
    if (initial.size !== BigInt(size) || initial.size !== final.size ||
        initial.mtimeNs !== final.mtimeNs || initial.ctimeNs !== final.ctimeNs) {
      throw new Error('Cache object changed during verification');
    }
    return { bytes: size, sha256: hash.digest('hex') };
  } finally {
    closeSync(fd);
  }
}

function matches(path, entry) {
  try {
    const readback = digestFile(path);
    return readback.bytes === entry.bytes && readback.sha256 === entry.sha256;
  } catch (error) {
    if (error.code === 'ENOENT') return false;
    throw error;
  }
}

export class IncrementalCache {
  #db;
  #objects;
  #maxBytes;

  constructor({ rootDir, maxBytes = 2 * 1024 ** 3 } = {}) {
    if (typeof rootDir !== 'string' || !rootDir.trim()) throw new TypeError('Cache rootDir is required');
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 0) throw new RangeError('Invalid cache byte quota');
    const root = resolve(rootDir);
    this.#objects = join(root, 'objects');
    this.#maxBytes = maxBytes;
    mkdirSync(this.#objects, { recursive: true });
    this.#db = new DatabaseSync(join(root, 'index.sqlite'));
    try {
      this.#db.exec('PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL;');
      this.#db.exec(
        'CREATE TABLE IF NOT EXISTS entries (' +
          'key TEXT PRIMARY KEY, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, meta TEXT NOT NULL, at INTEGER NOT NULL);' +
        'CREATE TABLE IF NOT EXISTS pins (' +
          'key TEXT NOT NULL REFERENCES entries(key) ON DELETE CASCADE, job TEXT NOT NULL, PRIMARY KEY (key, job));' +
        'CREATE TABLE IF NOT EXISTS access_clock (id INTEGER PRIMARY KEY, tick INTEGER NOT NULL);' +
        'INSERT OR IGNORE INTO access_clock VALUES (1, 0);',
      );
      this.#transaction(journal => {
        this.#recover();
        for (const entry of this.#victims(0)) this.#retire(entry.key, journal);
      });
    } catch (error) {
      this.#db.close();
      throw error;
    }
  }

  #transaction(run) {
    const journal = { undo: [], commit: [] };
    this.#db.exec('BEGIN IMMEDIATE');
    let value;
    try {
      value = run(journal);
      this.#db.exec('COMMIT');
    } catch (error) {
      try {
        for (const action of journal.undo.reverse()) {
          try { action(); }
          catch (rollbackError) { error.rollbackError ??= rollbackError; }
        }
      } finally {
        this.#db.exec('ROLLBACK');
      }
      throw error;
    }
    for (const action of journal.commit) action();
    return value;
  }

  #path(key) {
    if (!isHash(key)) throw new TypeError('Cache key must be a lowercase SHA-256');
    return join(this.#objects, key.slice(0, 2), key.slice(2) + '.blob');
  }

  #recover() {
    // BEGIN IMMEDIATE excludes another writer while checking an interrupted publication.
    const entries = this.#db.prepare('SELECT * FROM entries').all();
    const indexed = new Map(entries.map(entry => [entry.key, entry]));
    for (const shard of readdirSync(this.#objects, { withFileTypes: true })) {
      if (!shard.isDirectory() || !/^[0-9a-f]{2}$/.test(shard.name)) continue;
      const directory = join(this.#objects, shard.name);
      for (const object of readdirSync(directory, { withFileTypes: true })) {
        if (!object.isFile()) continue;
        const parsed = /^([0-9a-f]{62})\.blob(?:\.([0-9a-f-]{36})\.(partial|retired))?$/.exec(object.name);
        if (!parsed) continue;
        const key = shard.name + parsed[1];
        const entry = indexed.get(key);
        const file = join(directory, object.name);
        if (parsed[3] === 'retired' && entry && existsSync(file)) {
          const destination = this.#path(key);
          if (!matches(destination, entry) && matches(file, entry)) {
            rmSync(destination, { force: true });
            renameSync(file, destination);
            continue;
          }
        }
        if (!entry || parsed[3]) rmSync(file, { force: true });
      }
    }
    const remove = this.#db.prepare('DELETE FROM entries WHERE key=?');
    for (const { key } of entries) {
      if (!existsSync(this.#path(key))) remove.run(key);
    }
  }

  #nextAccess() {
    return this.#db.prepare('UPDATE access_clock SET tick=tick+1 WHERE id=1 RETURNING tick').get().tick;
  }

  #retire(key, journal) {
    const path = this.#path(key);
    const retired = path + '.' + randomUUID() + '.retired';
    try {
      renameSync(path, retired);
      journal.undo.push(() => renameSync(retired, path));
      journal.commit.push(() => rmSync(retired, { force: true }));
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
    this.#db.prepare('DELETE FROM entries WHERE key=?').run(key);
  }

  #victims(incomingBytes) {
    const { used } = this.#db.prepare('SELECT COALESCE(SUM(bytes), 0) AS used FROM entries').get();
    let excess = used + incomingBytes - this.#maxBytes;
    if (excess <= 0) return [];
    const victims = [];
    const candidates = this.#db.prepare(
      'SELECT key, bytes FROM entries WHERE NOT EXISTS (SELECT 1 FROM pins WHERE pins.key=entries.key) ORDER BY at, key',
    );
    for (const entry of candidates.iterate()) {
      victims.push(entry);
      excess -= entry.bytes;
      if (excess <= 0) return victims;
    }
    throw cacheError('CACHE_QUOTA_PINNED', 'Cache quota cannot be met while the selected artifacts are pinned');
  }

  #record(entry) {
    return { key: entry.key, path: this.#path(entry.key), sha256: entry.sha256, bytes: entry.bytes, meta: JSON.parse(entry.meta) };
  }

  get(key) {
    const path = this.#path(key);
    return this.#transaction(journal => {
      const entry = this.#db.prepare('SELECT * FROM entries WHERE key=?').get(key);
      if (!entry) return null;
      if (!matches(path, entry)) {
        this.#retire(key, journal);
        return null;
      }
      this.#db.prepare('UPDATE entries SET at=? WHERE key=?').run(this.#nextAccess(), key);
      return this.#record(entry);
    });
  }

  put(key, dataOrFile, meta = {}) {
    const path = this.#path(key);
    const encoded = canonicalJson(meta);
    if (typeof dataOrFile !== 'string' && !(dataOrFile instanceof Uint8Array)) {
      throw new TypeError('Cache input must be bytes or a file path');
    }
    return this.#transaction(journal => {
      mkdirSync(dirname(path), { recursive: true });
      const staged = path + '.' + randomUUID() + '.partial';
      try {
        if (typeof dataOrFile === 'string') copyFileSync(dataOrFile, staged);
        else writeFileSync(staged, dataOrFile, { flag: 'wx' });
        const fd = openSync(staged, 'r+');
        try { fsyncSync(fd); } finally { closeSync(fd); }
        const next = digestFile(staged);
        if (next.bytes > this.#maxBytes) throw cacheError('CACHE_OBJECT_TOO_LARGE', 'Artifact exceeds the entire cache quota');
        const previous = this.#db.prepare('SELECT * FROM entries WHERE key=?').get(key);
        if (previous && matches(path, previous)) {
          if (previous.sha256 !== next.sha256 || previous.bytes !== next.bytes) {
            throw cacheError('CACHE_KEY_COLLISION', 'This content key already names different bytes');
          }
          this.#db.prepare('UPDATE entries SET at=? WHERE key=?').run(this.#nextAccess(), key);
          return this.#record(previous);
        }
        if (previous) this.#retire(key, journal);
        if (existsSync(path)) {
          // A failed index publication may leave a file without an entry.
          this.#retire(key, journal);
        }
        for (const victim of this.#victims(next.bytes)) this.#retire(victim.key, journal);
        renameSync(staged, path);
        journal.undo.push(() => rmSync(path, { force: true }));
        if (!matches(path, next)) throw cacheError('CACHE_WRITE_VERIFY_FAILED', 'Cache readback SHA-256 mismatch');
        this.#db.prepare('INSERT INTO entries(key, sha256, bytes, meta, at) VALUES (?, ?, ?, ?, ?)').run(
          key, next.sha256, next.bytes, encoded, this.#nextAccess(),
        );
        return this.#record({ key, ...next, meta: encoded });
      } finally {
        rmSync(staged, { force: true });
      }
    });
  }

  pin(key, jobId) {
    this.#path(key);
    if (typeof jobId !== 'string' || !jobId.trim()) throw new TypeError('Cache pin requires a jobId');
    return this.#transaction(() => {
      if (!this.#db.prepare('SELECT 1 FROM entries WHERE key=?').get(key)) return false;
      this.#db.prepare('INSERT OR IGNORE INTO pins VALUES (?, ?)').run(key, jobId);
      return true;
    });
  }

  unpin(key, jobId) {
    this.#path(key);
    if (typeof jobId !== 'string' || !jobId.trim()) throw new TypeError('Cache unpin requires a jobId');
    return this.#db.prepare('DELETE FROM pins WHERE key=? AND job=?').run(key, jobId).changes > 0;
  }

  close() { this.#db.close(); }
}
