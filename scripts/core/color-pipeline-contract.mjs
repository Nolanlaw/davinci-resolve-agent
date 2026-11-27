import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { extname, resolve } from 'node:path';

// Python reads this single JSON definition from the sibling module.
const CONTRACT_SPEC = JSON.parse(String.raw`
{
  "schema": {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "ColorPipelineContract",
    "type": "object",
    "required": ["reference_domain", "primaries", "white_point", "transfer_function", "matrix_coefficients",
      "code_range", "bit_depth", "chroma_subsampling", "alpha_mode", "icc_profile_sha256",
      "ocio_config_sha256", "input_transform", "output_transform", "luts"],
    "additionalProperties": false,
    "properties": {
      "reference_domain": { "enum": ["scene_referred", "display_referred"] },
      "primaries": { "type": "string", "minLength": 1 },
      "white_point": { "type": "string", "minLength": 1 },
      "transfer_function": { "type": "string", "minLength": 1 },
      "matrix_coefficients": { "type": "string", "minLength": 1 },
      "code_range": { "enum": ["full", "legal"] },
      "bit_depth": { "enum": [8, 10, 12, 16, 32] },
      "chroma_subsampling": { "enum": ["4:4:4", "4:2:2", "4:2:0", "rgb"] },
      "alpha_mode": { "enum": ["none", "straight", "premultiplied"] },
      "icc_profile_sha256": { "$ref": "#/$defs/optional_hash" },
      "ocio_config_sha256": { "$ref": "#/$defs/optional_hash" },
      "input_transform": { "$ref": "#/$defs/transform" },
      "output_transform": { "$ref": "#/$defs/transform" },
      "luts": { "type": "array", "items": { "$ref": "#/$defs/lut" } }
    },
    "$defs": {
      "optional_hash": { "type": ["string", "null"], "pattern": "^[0-9a-f]{64}$" },
      "transform": {
        "type": ["object", "null"], "required": ["type", "input_space", "output_space"], "additionalProperties": false,
        "properties": {
          "type": { "enum": ["identity", "cst", "icc", "ocio", "lut", "native"] },
          "input_space": { "type": "string", "minLength": 1 },
          "output_space": { "type": "string", "minLength": 1 },
          "name": { "type": "string", "minLength": 1 },
          "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
          "parameters": { "type": "object" }
        }
      },
      "lut": {
        "type": "object", "required": ["path", "sha256", "input_space", "output_space"], "additionalProperties": false,
        "properties": {
          "path": { "type": "string", "minLength": 1 },
          "sha256": { "type": "string", "pattern": "^[0-9a-f]{64}$" },
          "input_space": { "type": "string", "minLength": 1 },
          "output_space": { "type": "string", "minLength": 1 }
        }
      }
    }
  },
  "aliases": {
    "primaries": { "rec709": "bt709", "rec.709": "bt709", "srgb": "bt709", "rec2020": "bt2020",
      "rec.2020": "bt2020", "smpte431": "p3_dci", "smpte432": "p3_d65", "display-p3": "p3_d65" },
    "transfer_function": { "rec709": "bt709", "rec.709": "bt709", "iec61966-2-1": "srgb",
      "smpte2084": "pq", "st2084": "pq", "arib-std-b67": "hlg", "bt2020_10": "bt2020-10", "bt2020_12": "bt2020-12" },
    "matrix_coefficients": { "gbr": "rgb", "identity": "rgb", "rec709": "bt709", "rec.709": "bt709",
      "bt2020_ncl": "bt2020nc", "bt2020_cl": "bt2020c" },
    "code_range": { "tv": "legal", "mpeg": "legal", "limited": "legal", "pc": "full", "jpeg": "full" }
  },
  "cicp": {
    "primaries": { "1": "bt709", "4": "bt470m", "5": "bt470bg", "6": "smpte170m", "7": "smpte240m",
      "8": "film", "9": "bt2020", "10": "smpte428", "11": "p3_dci", "12": "p3_d65", "22": "jedec-p22" },
    "transfer_function": { "1": "bt709", "4": "gamma22", "5": "gamma28", "6": "smpte170m", "7": "smpte240m",
      "8": "linear", "9": "log", "10": "log_sqrt", "11": "iec61966-2-4", "12": "bt1361e", "13": "srgb",
      "14": "bt2020-10", "15": "bt2020-12", "16": "pq", "17": "smpte428", "18": "hlg" },
    "matrix_coefficients": { "0": "rgb", "1": "bt709", "4": "fcc", "5": "bt470bg", "6": "smpte170m",
      "7": "smpte240m", "8": "ycgco", "9": "bt2020nc", "10": "bt2020c", "11": "smpte2085",
      "12": "chroma-derived-nc", "13": "chroma-derived-c", "14": "ictcp" },
    "code_range": { "0": "legal", "1": "full" }
  },
  "ffprobe_fields": {
    "primaries": "color_primaries", "transfer_function": "color_transfer",
    "matrix_coefficients": "color_space", "code_range": "color_range"
  },
  "white_points": { "bt709": "d65", "bt2020": "d65", "p3_d65": "d65", "p3_dci": "dci",
    "aces_ap0": "d60", "aces_ap1": "d60", "adobe_rgb": "d65", "prophoto_rgb": "d50" },
  "profiles": {
    "print-cmyk": { "reference_domain": "display_referred", "primaries": "icc", "white_point": "d50",
      "transfer_function": "icc", "matrix_coefficients": "cmyk", "code_range": "full",
      "bit_depth": [8, 16], "chroma_subsampling": "4:4:4", "alpha_mode": "none" },
    "web-srgb": { "reference_domain": "display_referred", "primaries": "bt709", "white_point": "d65",
      "transfer_function": "srgb", "matrix_coefficients": "rgb", "code_range": "full",
      "bit_depth": [8, 16], "chroma_subsampling": "rgb" },
    "broadcast-rec709": { "reference_domain": "display_referred", "primaries": "bt709", "white_point": "d65",
      "transfer_function": "bt709", "matrix_coefficients": "bt709", "code_range": "legal",
      "bit_depth": [8, 10], "chroma_subsampling": ["4:2:0", "4:2:2", "4:4:4"] },
    "streaming-lufs14": { "reference_domain": "display_referred", "primaries": "bt709", "white_point": "d65",
      "transfer_function": "bt709", "matrix_coefficients": "bt709", "code_range": "legal",
      "bit_depth": [8, 10], "chroma_subsampling": ["4:2:0", "4:2:2", "4:4:4"] },
    "hdr10-pq": { "reference_domain": "display_referred", "primaries": "bt2020", "white_point": "d65",
      "transfer_function": "pq", "matrix_coefficients": "bt2020nc", "code_range": "legal",
      "bit_depth": 10, "chroma_subsampling": "4:2:0", "alpha_mode": "none" },
    "hdr-hlg": { "reference_domain": "scene_referred", "primaries": "bt2020", "white_point": "d65",
      "transfer_function": "hlg", "matrix_coefficients": "bt2020nc", "code_range": "legal",
      "bit_depth": 10, "chroma_subsampling": "4:2:0", "alpha_mode": "none" }
  }
}
`);

const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value)
  && [null, Object.prototype].includes(Object.getPrototypeOf(value));
const scalarTypes = {
  object: isObject, string: value => typeof value === 'string', array: Array.isArray, null: value => value === null,
};
const issue = (code, path, extra = {}) => ({ code, path, ...extra });
const report = violations => ({ passed: violations.length === 0, violations, warnings: [] });

function deepFreeze(value) {
  if (value && typeof value === 'object') {
    for (const child of Object.values(value)) deepFreeze(child);
    Object.freeze(value);
  }
  return value;
}

deepFreeze(CONTRACT_SPEC);
export const COLOR_PIPELINE_SCHEMA = CONTRACT_SPEC.schema;
export const DELIVERY_PROFILES = CONTRACT_SPEC.profiles;

export function canonicalJson(value) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean' || Number.isFinite(value)) {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return '[' + Array.from(value, canonicalJson).join(',') + ']';
  if (isObject(value)) {
    return '{' + Object.keys(value).sort().map(key => JSON.stringify(key) + ':' + canonicalJson(value[key])).join(',') + '}';
  }
  throw new TypeError('A finite JSON value is required');
}

export function sha256CanonicalJson(value) {
  return createHash('sha256').update(canonicalJson(value), 'utf8').digest('hex');
}

function checkSchema(value, schema, path, violations) {
  if (schema.$ref) schema = COLOR_PIPELINE_SCHEMA.$defs[schema.$ref.split('/').at(-1)];
  if (schema.enum && !schema.enum.includes(value)) {
    violations.push(issue('SCHEMA_ENUM', path, { expected: schema.enum }));
  }
  if (schema.type && ![schema.type].flat().some(type => scalarTypes[type](value))) {
    violations.push(issue('SCHEMA_TYPE', path, { expected: schema.type }));
    return;
  }
  if (typeof value === 'string') {
    if (schema.minLength && !value.trim()) violations.push(issue('SCHEMA_EMPTY', path));
    if (schema.pattern && !new RegExp(schema.pattern).test(value)) violations.push(issue('SCHEMA_PATTERN', path));
  } else if (isObject(value) && schema.properties) {
    for (const key of schema.required ?? []) {
      if (!Object.hasOwn(value, key)) violations.push(issue('SCHEMA_REQUIRED', path + '.' + key));
    }
    for (const [key, child] of Object.entries(value)) {
      if (Object.hasOwn(schema.properties, key)) checkSchema(child, schema.properties[key], path + '.' + key, violations);
      else if (schema.additionalProperties === false) violations.push(issue('SCHEMA_UNKNOWN_FIELD', path + '.' + key));
    }
  } else if (Array.isArray(value) && schema.items) {
    for (const [index, child] of value.entries()) checkSchema(child, schema.items, path + '[' + index + ']', violations);
  }
}

function normalized(field, value, cicp = false) {
  if (typeof value !== 'string' && typeof value !== 'number') return value;
  const text = String(value).trim().toLowerCase();
  const codes = CONTRACT_SPEC.cicp[field];
  if (cicp && codes && /^\d+$/.test(text)) return Object.hasOwn(codes, text) ? codes[text] : null;
  const aliases = CONTRACT_SPEC.aliases[field];
  return aliases && Object.hasOwn(aliases, text) ? aliases[text] : text;
}

function sameSpace(left, right) {
  return left.trim().toLowerCase() === right.trim().toLowerCase();
}

function cubeMetadata(bytes) {
  const metadata = { input_space: null, output_space: null };
  const conflicts = new Set();
  const header = bytes.subarray(0, 65_536).toString('utf8').replace(/^\uFEFF/, '');
  for (const line of header.split(/\r?\n/)) {
    if (/^\s*[+-]?(?:\d|\.\d)/.test(line)) break;
    const match = line.match(/^\s*#?\s*@?(INPUT|OUTPUT)[_\s-]+(?:COLOR[_\s-]*)?SPACE(?:\s*[:=]\s*|\s+)(.*?)\s*$/i);
    if (!match) continue;
    const key = match[1].toLowerCase() + '_space';
    const value = match[2].trim().replace(/^"(.*)"$/, '$1').replace(/^'(.*)'$/, '$1').trim();
    if (!value || /^(unknown(?:[ _-]space)?|unspecified|n\/a|none)$/i.test(value)) continue;
    if (metadata[key] && !sameSpace(metadata[key], value)) conflicts.add(key);
    metadata[key] = value;
  }
  for (const key of conflicts) metadata[key] = null;
  return { status: metadata.input_space && metadata.output_space ? 'ANNOTATED' : 'UNKNOWN_SPACE', ...metadata };
}

export function inspectCubeLut(path) {
  const bytes = readFileSync(path);
  return { ...cubeMetadata(bytes), sha256: createHash('sha256').update(bytes).digest('hex') };
}

function checkRelationships(contract, violations) {
  const primaries = normalized('primaries', contract.primaries);
  const transfer = normalized('transfer_function', contract.transfer_function);
  const matrix = normalized('matrix_coefficients', contract.matrix_coefficients);
  const white = normalized('white_point', contract.white_point);
  const hdr = ['pq', 'hlg'].includes(transfer);
  const matrixIs2020 = ['bt2020nc', 'bt2020c', 'ictcp'].includes(matrix);
  if ((matrix === 'bt709' && primaries !== 'bt709') || (matrixIs2020 && primaries !== 'bt2020') ||
      (primaries === 'bt2020' && !matrixIs2020 && matrix !== 'rgb') ||
      (primaries === 'bt709' && !['rgb', 'bt709'].includes(matrix)) ||
      (primaries === 'bt2020' && ['bt709', 'srgb'].includes(transfer)) ||
      (primaries === 'bt709' && (hdr || ['bt2020-10', 'bt2020-12'].includes(transfer))) ||
      (hdr && matrix !== 'rgb' && !matrixIs2020) || (matrix === 'ictcp' && !hdr) ||
      ((matrix === 'rgb') !== (contract.chroma_subsampling === 'rgb')) ||
      (matrix === 'cmyk' && (transfer !== 'icc' || primaries !== 'icc' || !contract.icc_profile_sha256))) {
    violations.push(issue('COLOR_ENCODING_MISMATCH', '$', { primaries, transfer_function: transfer, matrix_coefficients: matrix }));
  }
  if (Object.hasOwn(CONTRACT_SPEC.white_points, primaries) && white !== CONTRACT_SPEC.white_points[primaries]) {
    violations.push(issue('WHITE_POINT_MISMATCH', '$.white_point', { expected: CONTRACT_SPEC.white_points[primaries], actual: white }));
  }
  if (hdr && contract.bit_depth < 10) {
    violations.push(issue('HDR_BIT_DEPTH_INSUFFICIENT', '$.bit_depth', { expected_min: 10, actual: contract.bit_depth }));
  }
}

export function validateColorPipelineContract(contract, { baseDir = process.cwd(), checkLutFiles = true } = {}) {
  const violations = [];
  checkSchema(contract, COLOR_PIPELINE_SCHEMA, '$', violations);
  if (violations.length) return report(violations);
  checkRelationships(contract, violations);
  if (checkLutFiles) contract.luts.forEach((lut, index) => {
    const path = '$.luts[' + index + ']';
    const file = resolve(baseDir, lut.path);
    const isCube = extname(file).toLowerCase() === '.cube';
    let metadata;
    try {
      metadata = isCube ? inspectCubeLut(file) : { sha256: createHash('sha256').update(readFileSync(file)).digest('hex') };
    } catch {
      violations.push(issue('LUT_UNREADABLE', path, { file: lut.path }));
      return;
    }
    if (isCube && metadata.status === 'UNKNOWN_SPACE') {
      violations.push(issue('UNANNOTATED_LUT_FORBIDDEN', path, { status: 'UNKNOWN_SPACE', file: lut.path }));
    } else if (isCube && (!sameSpace(metadata.input_space, lut.input_space) || !sameSpace(metadata.output_space, lut.output_space))) {
      violations.push(issue('LUT_SPACE_MISMATCH', path, {
        input_space: metadata.input_space, output_space: metadata.output_space,
      }));
    }
    if (metadata.sha256 !== lut.sha256) {
      violations.push(issue('LUT_HASH_MISMATCH', path, { expected: lut.sha256, actual: metadata.sha256 }));
    }
  });
  return report(violations);
}

export class ColorPipelineContract {
  constructor(contract, options) {
    const validation = validateColorPipelineContract(contract, options);
    if (!validation.passed) {
      const first = validation.violations[0];
      throw Object.assign(new Error(first.code + ' at ' + first.path), { code: first.code, report: validation });
    }
    this.value = deepFreeze(JSON.parse(canonicalJson(contract)));
    this.sha256 = sha256CanonicalJson(this.value);
    Object.freeze(this);
  }

  static validate(contract, options) { return validateColorPipelineContract(contract, options); }
}

export function verifyDeliveryProfile(source, target, profileName, { authorization, ...options } = {}) {
  const violations = [];
  for (const [name, contract] of [['source', source], ['target', target]]) {
    for (const problem of validateColorPipelineContract(contract, options).violations) {
      violations.push({ ...problem, path: '$.' + name + problem.path.slice(1) });
    }
  }
  if (!Object.hasOwn(DELIVERY_PROFILES, profileName)) violations.push(issue('UNKNOWN_DELIVERY_PROFILE', '$.profile'));
  if (violations.length) return report(violations);
  for (const [field, expected] of Object.entries(DELIVERY_PROFILES[profileName])) {
    const actual = normalized(field, target[field]);
    if (![expected].flat().includes(field === 'bit_depth' ? target[field] : actual)) {
      violations.push(issue('DELIVERY_PROFILE_MISMATCH', '$.target.' + field, { expected, actual: target[field] }));
    }
  }
  const reason = typeof authorization?.reason === 'string' && authorization.reason.trim();
  if (target.bit_depth < source.bit_depth && !(reason && authorization.bit_depth_reduction === true)) {
    violations.push(issue('BIT_DEPTH_DOWNGRADE_FORBIDDEN', '$.target.bit_depth', { source: source.bit_depth, target: target.bit_depth }));
  }
  if (normalized('primaries', target.primaries) !== normalized('primaries', source.primaries) &&
      !(reason && authorization.gamut_conversion === true)) {
    violations.push(issue('GAMUT_CONVERSION_UNAUTHORIZED', '$.target.primaries', { source: source.primaries, target: target.primaries }));
  }
  return report(violations);
}

function pixelFormatDepth(format) {
  if (typeof format !== 'string') return null;
  const named = format.match(/^(?:yuva?[j]?\d{3}p|gbrap?|gray|nv20)(9|10|12|14|16)(?:le|be)?$/i)
    ?? format.match(/^p[024](10|12|16)(?:le|be)$/i);
  if (named) return Number(named[1]);
  if (/^(?:gbrap?|gray)f32(?:le|be)$/i.test(format)) return 32;
  if (/^(?:rgb48|bgr48|rgba64|bgra64|ya16)(?:le|be)$/i.test(format)) return 16;
  if (/^(?:yuva?j?\d{3}p|gbrap?|gray8?|ya8|rgb24|bgr24|rgba|bgra|argb|abgr|nv12|nv21|yuyv422|uyvy422)$/i.test(format)) return 8;
  return null;
}

export function verifyDeliverableColorTags(stream, contract) {
  const validation = validateColorPipelineContract(contract, { checkLutFiles: false });
  if (!validation.passed) return validation;
  if (!isObject(stream)) return report([issue('VIDEO_STREAM_MISSING', '$')]);
  const violations = [];
  for (const [targetField, probeField] of Object.entries(CONTRACT_SPEC.ffprobe_fields)) {
    const actual = normalized(targetField, stream[probeField], true);
    const expected = normalized(targetField, contract[targetField]);
    if (actual !== expected) {
      violations.push(issue(actual == null || ['', 'unknown', 'unspecified', 'reserved', 'n/a'].includes(actual)
        ? 'COLOR_TAG_MISSING' : 'COLOR_TAG_MISMATCH', '$.' + probeField, { expected, actual: actual ?? null }));
    }
  }
  const raw = [stream.bits_per_raw_sample, stream.bits_per_sample]
    .map(value => /^\d+$/.test(String(value)) ? Number(value) : null).find(value => value > 0);
  const pixelDepth = pixelFormatDepth(stream.pix_fmt);
  const actual = raw ?? pixelDepth;
  if (actual !== contract.bit_depth || (pixelDepth !== null && pixelDepth !== actual)) {
    violations.push(issue(actual == null ? 'COLOR_TAG_MISSING' : 'COLOR_BIT_DEPTH_MISMATCH', '$.bit_depth',
      { expected: contract.bit_depth, actual, pixel_format_depth: pixelDepth }));
  }
  return report(violations);
}
