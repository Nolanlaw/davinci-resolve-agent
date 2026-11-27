import { lstatSync, realpathSync, statSync, writeFileSync } from 'node:fs';
import { basename, dirname, isAbsolute, join, parse, resolve } from 'node:path';

const windows = process.platform === 'win32';
const normcase = path => windows ? path.toLowerCase() : path;

function statIfPresent(stat, path) {
  try {
    return stat(path, { bigint: true });
  } catch (error) {
    if (error.code !== 'ENOENT' && error.code !== 'ENOTDIR') throw error;
    return null;
  }
}

function guardError(code, message) {
  return Object.assign(new Error(message), { code });
}

export function sameFileIdentity(pathA, pathB) {
  const a = statIfPresent(statSync, pathA);
  const b = statIfPresent(statSync, pathB);
  if (!a || !b) return false;
  if (a.ino !== 0n && b.ino !== 0n) return a.dev === b.dev && a.ino === b.ino;
  return normcase(realpathSync.native(pathA)) === normcase(realpathSync.native(pathB));
}

function validateOutputPath(path) {
  if (typeof path !== 'string' || !path || path.includes('\0')) {
    throw guardError('UNSAFE_OUTPUT_PATH', 'A nonempty filesystem output path is required');
  }
  const parts = path.slice(parse(path).root.length).split(windows ? /[\\/]/ : '/');
  if (parts.includes('..')) {
    throw guardError('OUTPUT_TRAVERSAL', 'Output paths may not contain parent-directory segments');
  }
  if (windows && (
    /^[\\/]{2}[.?][\\/]/.test(path) ||
    (/^[a-z]:/i.test(path) && !isAbsolute(path)) ||
    parts.some(part => part && part !== '.' && (
      /[<>:"|?*\u0000-\u001f]|[ .]$/.test(part) ||
      /^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i.test(part)
    ))
  )) {
    throw guardError('UNSAFE_OUTPUT_PATH', 'Windows output paths must name ordinary files');
  }
}

function canonicalParent(directory) {
  const missing = [];
  while (!statIfPresent(lstatSync, directory)) {
    const parent = dirname(directory);
    if (parent === directory) throw guardError('UNSAFE_OUTPUT_PATH', 'The output volume does not exist');
    missing.unshift(basename(directory));
    directory = parent;
  }
  // Resolve the existing entry itself. A dangling symlink is not a missing directory.
  const existing = realpathSync.native(directory);
  if (!statSync(existing).isDirectory()) {
    throw guardError('UNSAFE_OUTPUT_PATH', 'The output parent must be a directory');
  }
  return { existing, directory: join(existing, ...missing) };
}

function isWithinRoot(existingParent, root) {
  const canonicalRoot = realpathSync.native(root);
  if (!statSync(canonicalRoot).isDirectory()) return false;
  for (let directory = existingParent; ; directory = dirname(directory)) {
    if (normcase(directory) === normcase(canonicalRoot)) return sameFileIdentity(directory, canonicalRoot);
    if (dirname(directory) === directory) return false;
  }
}

export function assertSafeNewOutput(sourcePaths, outputPath, { allowedOutputRoots } = {}) {
  validateOutputPath(outputPath);
  const absolute = resolve(outputPath);
  const existing = statIfPresent(lstatSync, absolute);
  for (const source of sourcePaths) {
    if (normcase(resolve(source)) === normcase(absolute) || (existing && sameFileIdentity(source, absolute))) {
      throw guardError('OUTPUT_ALIASES_SOURCE', 'The output resolves to a protected source');
    }
  }
  if (existing) throw guardError('OUTPUT_EXISTS', 'The output path already exists');
  const parent = canonicalParent(dirname(absolute));
  if (allowedOutputRoots !== undefined &&
      !allowedOutputRoots.some(root => isWithinRoot(parent.existing, resolve(root)))) {
    throw guardError('OUTPUT_OUTSIDE_ROOT', 'The resolved output parent is outside the allowed roots');
  }
  return join(parent.directory, basename(absolute));
}

export function writeNewFileExclusive(targetPath, data) {
  validateOutputPath(targetPath);
  writeFileSync(targetPath, data, { flag: 'wx' });
}
