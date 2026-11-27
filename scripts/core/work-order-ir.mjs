import { createHash } from 'node:crypto';
import { closeSync, fstatSync, openSync, readSync, statSync } from 'node:fs';
import { resolve } from 'node:path';
import { canonicalJson, sha256CanonicalJson, validateColorPipelineContract } from './color-pipeline-contract.mjs';

export const WORK_ORDER_SCHEMA = 'creative-work-order/v1';
const HOSTS = ['photoshop', 'lightroom', 'resolve'];
const WORK_ORDER_FIELDS = ['schema', 'work_order_id', 'operation_key', 'host_app', 'precondition_revision',
  'color_contract', 'steps', 'verification_profile', 'delivery_targets'];
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value)
  && [null, Object.prototype].includes(Object.getPrototypeOf(value));
const nonempty = value => typeof value === 'string' && value.trim().length > 0;
const sha256 = value => typeof value === 'string' && value.length === 64 && /^[0-9a-f]+$/.test(value);
const pathKey = path => process.platform === 'win32' ? resolve(path).toLowerCase() : resolve(path);
const problem = (code, path, extra = {}) => ({ code, path, ...extra });
const result = violations => ({ passed: violations.length === 0, violations, warnings: [] });

function shape(value, required, optional, path, violations) {
  if (!isObject(value)) {
    violations.push(problem('OBJECT_REQUIRED', path));
    return false;
  }
  for (const key of required) {
    if (!Object.hasOwn(value, key)) violations.push(problem('FIELD_REQUIRED', path + '.' + key));
  }
  for (const key of Object.keys(value)) {
    if (!required.includes(key) && !optional.includes(key)) {
      violations.push(problem('UNKNOWN_FIELD', path + '.' + key));
    }
  }
  return true;
}

function checkText(value, path, violations) {
  if (!nonempty(value)) violations.push(problem('NONEMPTY_STRING_REQUIRED', path));
}

const NATIVE_PAYLOADS = {
  photoshop: {
    jsx: { required: { script: nonempty }, optional: { shared_engine_safe: value => typeof value === 'boolean' } },
    action_manager: { required: { event: nonempty, descriptor: isObject } },
    uxp_batch_play: { required: { commands: value => Array.isArray(value) && value.length > 0
      && value.every(entry => isObject(entry) && nonempty(entry._obj)) } },
  },
  lightroom: {
    lr_sdk: { required: { module: nonempty, method: nonempty, args: Array.isArray },
      optional: { photo_ids: value => Array.isArray(value) && value.every(id => nonempty(id) || Number.isSafeInteger(id)) } },
  },
  resolve: {
    resolve_api: { required: { object_type: nonempty, method: nonempty, args: Array.isArray } },
  },
};

function checkStep(step, path, host, violations) {
  if (!shape(step, ['host_app', 'payload'], ['step_id'], path, violations)) return;
  if (!HOSTS.includes(step.host_app) || (host !== 'cross_app' && step.host_app !== host)) {
    violations.push(problem('STEP_HOST_MISMATCH', path + '.host_app'));
    return;
  }
  if (Object.hasOwn(step, 'step_id')) checkText(step.step_id, path + '.step_id', violations);
  const payloadPath = path + '.payload';
  const native = NATIVE_PAYLOADS[step.host_app];
  if (!isObject(step.payload) || !Object.hasOwn(native, step.payload.kind)) {
    violations.push(problem('NATIVE_PAYLOAD_KIND_REQUIRED', payloadPath + '.kind', { allowed: Object.keys(native) }));
    return;
  }
  const { required, optional = {} } = native[step.payload.kind];
  shape(step.payload, ['kind', ...Object.keys(required)], Object.keys(optional), payloadPath, violations);
  for (const [key, validate] of Object.entries({ ...required, ...optional })) {
    if (Object.hasOwn(step.payload, key) && !validate(step.payload[key])) {
      violations.push(problem('INVALID_NATIVE_PAYLOAD_FIELD', payloadPath + '.' + key));
    }
  }
}

export function validateWorkOrder(value, options) {
  const violations = [];
  if (!shape(value, WORK_ORDER_FIELDS, [], '$', violations)) return result(violations);
  if (value.schema !== WORK_ORDER_SCHEMA) violations.push(problem('WORK_ORDER_SCHEMA_MISMATCH', '$.schema'));
  for (const field of ['work_order_id', 'operation_key', 'precondition_revision', 'verification_profile']) {
    checkText(value[field], '$.' + field, violations);
  }
  if (![...HOSTS, 'cross_app'].includes(value.host_app)) violations.push(problem('HOST_APP_INVALID', '$.host_app'));
  for (const item of validateColorPipelineContract(value.color_contract, options).violations) {
    violations.push({ ...item, path: '$.color_contract' + item.path.slice(1) });
  }
  if (!Array.isArray(value.steps) || !value.steps.length) {
    violations.push(problem('NONEMPTY_STEPS_REQUIRED', '$.steps'));
  } else {
    const seen = new Set();
    for (const [index, step] of value.steps.entries()) {
      const path = '$.steps[' + index + ']';
      checkStep(step, path, value.host_app, violations);
      if (nonempty(step?.step_id)) {
        if (seen.has(step.step_id)) violations.push(problem('DUPLICATE_STEP_ID', path + '.step_id'));
        seen.add(step.step_id);
      }
    }
  }
  if (!Array.isArray(value.delivery_targets)) {
    violations.push(problem('DELIVERY_TARGETS_ARRAY_REQUIRED', '$.delivery_targets'));
  } else {
    const seen = new Set();
    for (const [index, target] of value.delivery_targets.entries()) {
      const path = '$.delivery_targets[' + index + ']';
      if (!shape(target, ['path', 'profile'], [], path, violations)) continue;
      checkText(target.path, path + '.path', violations);
      checkText(target.profile, path + '.profile', violations);
      if (nonempty(target.path)) {
        const key = pathKey(target.path);
        if (seen.has(key)) violations.push(problem('DUPLICATE_DELIVERY_TARGET', path + '.path'));
        seen.add(key);
      }
    }
  }
  if (!violations.length) {
    try { canonicalJson(value); } catch { violations.push(problem('INVALID_JSON_VALUE', '$')); }
  }
  return result(violations);
}

function immutableJson(value) {
  const freeze = object => {
    if (object && typeof object === 'object') {
      for (const child of Object.values(object)) freeze(child);
      Object.freeze(object);
    }
    return object;
  };
  return freeze(JSON.parse(canonicalJson(value)));
}

function assertValid(report) {
  if (!report.passed) {
    const first = report.violations[0];
    throw Object.assign(new Error(first.code + ' at ' + first.path), { code: first.code, report });
  }
}

export class WorkOrderIR {
  constructor(value, options) {
    assertValid(validateWorkOrder(value, options));
    this.value = immutableJson(value);
    this.digest = sha256CanonicalJson(this.value);
    Object.freeze(this);
  }

  static validate(value, options) { return validateWorkOrder(value, options); }
}

export function validateAssetLineageManifest(value, { baseDir = process.cwd() } = {}) {
  const violations = [];
  const fields = ['source_hashes', 'work_order_digest', 'derived_hashes', 'host_revision'];
  if (!shape(value, fields, [], '$', violations)) return result(violations);
  if (!sha256(value.work_order_digest)) violations.push(problem('INVALID_SHA256', '$.work_order_digest'));
  const paths = new Set();
  const fileIdentities = new Set();
  for (const field of ['source_hashes', 'derived_hashes']) {
    if (!isObject(value[field])) {
      violations.push(problem('HASH_MAP_REQUIRED', '$.' + field));
      continue;
    }
    for (const [path, hash] of Object.entries(value[field])) {
      const at = '$.' + field + '[' + JSON.stringify(path) + ']';
      if (!nonempty(path) || path.includes('\0')) {
        violations.push(problem('INVALID_ASSET_PATH', at));
      } else {
        const absolute = resolve(baseDir, path);
        const key = pathKey(absolute);
        let physicalKey;
        try {
          const stat = statSync(absolute, { bigint: true });
          if (stat.ino !== 0n) physicalKey = String(stat.dev) + ':' + String(stat.ino);
        } catch (error) {
          if (error.code !== 'ENOENT' && error.code !== 'ENOTDIR') {
            violations.push(problem('ASSET_PATH_UNREADABLE', at, { reason: error.code }));
          }
        }
        if (paths.has(key) || (physicalKey && fileIdentities.has(physicalKey))) {
          violations.push(problem('ASSET_PATH_REUSED', at));
        }
        paths.add(key);
        if (physicalKey) fileIdentities.add(physicalKey);
      }
      if (!sha256(hash)) violations.push(problem('INVALID_SHA256', at));
    }
  }
  const revisionFields = ['host_app', 'software_version', 'plugin_fingerprint', 'patch_fingerprint', 'host_uid'];
  if (shape(value.host_revision, revisionFields, [], '$.host_revision', violations)) {
    if (!HOSTS.includes(value.host_revision.host_app)) violations.push(problem('HOST_APP_INVALID', '$.host_revision.host_app'));
    for (const field of ['software_version', 'host_uid']) {
      checkText(value.host_revision[field], '$.host_revision.' + field, violations);
    }
    for (const field of ['plugin_fingerprint', 'patch_fingerprint']) {
      if (!sha256(value.host_revision[field])) violations.push(problem('INVALID_SHA256', '$.host_revision.' + field));
    }
  }
  return result(violations);
}

export class AssetLineageManifest {
  constructor(value, options) {
    assertValid(validateAssetLineageManifest(value, options));
    this.value = immutableJson(value);
    Object.freeze(this);
  }

  static validate(value, options) { return validateAssetLineageManifest(value, options); }
}

function hashSource(path) {
  const file = openSync(path, 'r');
  try {
    const before = fstatSync(file, { bigint: true });
    if (!before.isFile()) throw new Error('Source is not a regular file');
    const buffer = Buffer.allocUnsafe(1024 * 1024);
    const hash = createHash('sha256');
    for (let count; (count = readSync(file, buffer, 0, buffer.length, null)) > 0;) {
      hash.update(buffer.subarray(0, count));
    }
    const after = statSync(path, { bigint: true });
    if (['dev', 'ino', 'size', 'mtimeNs', 'ctimeNs'].some(field => before[field] !== after[field])) {
      throw new Error('Source changed during hashing');
    }
    return hash.digest('hex');
  } finally {
    closeSync(file);
  }
}

export function verifySourceImmutability(manifest, { baseDir = process.cwd() } = {}) {
  const value = manifest instanceof AssetLineageManifest ? manifest.value : manifest;
  const validation = validateAssetLineageManifest(value, { baseDir });
  if (!validation.passed) return validation;
  const violations = [];
  for (const [path, expected] of Object.entries(value.source_hashes)) {
    let actual;
    try { actual = hashSource(resolve(baseDir, path)); }
    catch (error) {
      violations.push(problem('SOURCE_UNREADABLE', path, { reason: error.code ?? error.message }));
      continue;
    }
    if (actual !== expected) violations.push(problem('SOURCE_HASH_MISMATCH', path, { expected, actual }));
  }
  return result(violations);
}

export function buildWorkCopyDiff(beforeSnapshot, afterSnapshot) {
  const before = immutableJson(beforeSnapshot);
  const after = immutableJson(afterSnapshot);
  const changes = [];
  function compare(left, right, path) {
    if (isObject(left) && isObject(right)) {
      const keys = [...new Set([...Object.keys(left), ...Object.keys(right)])].sort();
      for (const key of keys) {
        const child = path + '/' + key.replaceAll('~', '~0').replaceAll('/', '~1');
        if (!Object.hasOwn(left, key)) changes.push({ op: 'add', path: child, value: right[key] });
        else if (!Object.hasOwn(right, key)) changes.push({ op: 'remove', path: child, before: left[key] });
        else compare(left[key], right[key], child);
      }
    } else if (canonicalJson(left) !== canonicalJson(right)) {
      changes.push({ op: 'replace', path, before: left, value: right });
    }
  }
  compare(before, after, '');
  return { before_digest: sha256CanonicalJson(before), after_digest: sha256CanonicalJson(after), changes };
}
