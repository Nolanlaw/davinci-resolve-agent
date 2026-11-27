import { execFile } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { constants, copyFileSync, createReadStream, lstatSync, mkdtempSync, readFileSync,
  realpathSync, statSync, unlinkSync } from 'node:fs';
import { homedir } from 'node:os';
import { extname, isAbsolute, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { ColorPipelineContract, sha256CanonicalJson, verifyDeliveryProfile } from './color-pipeline-contract.mjs';
import { computeCacheKey } from './incremental-cache.mjs';
import { AssetLineageManifest, verifySourceImmutability, WorkOrderIR } from './work-order-ir.mjs';
import { assertSafeNewOutput, sameFileIdentity, writeNewFileExclusive } from '../daemon/file-guard.mjs';

const exec = promisify(execFile);
const root = fileURLToPath(new URL('../../', import.meta.url));
const supported = {
  lrc_to_ps_to_lrc: { inlet: 'exportLightroomTiff', edit: 'refineInPhotoshop', extension: '.tif', host: 'lightroom' },
  resolve_to_ps_fusion: { inlet: 'exportResolveStill', edit: 'buildGraphics', extension: '.png', host: 'resolve' },
};
const rawTiff = /\.(?:3fr|arw|cr2|cr3|dng|erf|fff|iiq|mos|mrw|nef|nrw|orf|pef|raf|raw|rw2|sr2|srw|tiff?|x3f)$/i;
const image = /\.(?:tiff?|png|jpe?g|webp|exr|bmp)$/i;
const stages = ['handoff', 'delivery', 'return'];

const verifier = String.raw`
import json
from numbers import Rational
import sys
from scripts.core.verify_engine import verify_deliverable_physical, verify_project_structure, verify_reopen_state

def encode(value):
    if isinstance(value, Rational):
        return float(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")

request = json.load(sys.stdin)
receipt = {}
if "composition" in request:
    native = request["composition"]
    receipt["structure"] = verify_project_structure(native["before"], native.get("policy"))
    receipt["reopen"] = verify_reopen_state(native["before"], native["after"])
receipt["deliverable"] = verify_deliverable_physical(request["path"], request["policy"], request["contract"])
print(json.dumps(receipt, default=encode, allow_nan=False))
`;

function fault(code, message, report) {
  return Object.assign(new Error(message), { code, ...(report ? { report } : {}) });
}

function absolute(value, label) {
  if (typeof value !== 'string' || !isAbsolute(value) || value.includes('\0') || value.split(/[\\/]/).includes('..')) {
    throw new TypeError(label + ' must be an absolute path');
  }
  return value;
}

function within(path, directory) {
  const relation = relative(directory, path);
  return relation && !isAbsolute(relation) && relation !== '..' && !/^\.\.[\\/]/.test(relation);
}

async function hashFile(path, protectedPaths = []) {
  const before = lstatSync(path, { bigint: true });
  if (!before.isFile() || protectedPaths.some(source => sameFileIdentity(source, path))) {
    throw fault('UNSAFE_ASSET', 'Expected a regular file distinct from protected inputs');
  }
  const hash = createHash('sha256');
  for await (const chunk of createReadStream(path)) hash.update(chunk);
  const after = lstatSync(path, { bigint: true });
  if (['dev', 'ino', 'size', 'mtimeNs', 'ctimeNs'].some(key => before[key] !== after[key])) {
    throw fault('ASSET_CHANGED_DURING_READ', 'Asset changed while hashing');
  }
  return hash.digest('hex');
}

function splitSteps(steps, host) {
  const graphical = step => step.host_app === 'photoshop' ||
    (host === 'resolve' && step.host_app === 'resolve' && /^Fusion/i.test(step.payload.object_type));
  const firstEdit = steps.findIndex(graphical);
  const lastEdit = steps.findLastIndex(graphical);
  if (firstEdit < 0 || steps.some(step => step.host_app !== host && step.host_app !== 'photoshop') ||
      steps.slice(firstEdit, lastEdit + 1).some(step => !graphical(step)) ||
      steps.some(step => step.host_app === 'photoshop' && step.payload.kind === 'jsx')) {
    throw fault('PIPELINE_STEP_ORDER', 'Use inlet steps, contiguous typed Photoshop or Fusion steps and return steps');
  }
  return { inlet: steps.slice(0, firstEdit), edit: steps.slice(firstEdit, lastEdit + 1), return: steps.slice(lastEdit + 1) };
}

function defaultPython() {
  return process.platform === 'win32' ? join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'),
    'Programs', 'Python', 'Python312', 'python.exe') : 'python3.12';
}

async function verify(python, path, policy, contract, signal, composition) {
  const child = exec(python, ['-B', '-X', 'utf8', '-c', verifier], {
    cwd: root, windowsHide: true, encoding: 'utf8', timeout: 240000, signal, maxBuffer: 4 * 1024 * 1024,
  });
  child.child.stdin?.on('error', () => {});
  child.child.stdin?.end(JSON.stringify({ path, policy, contract, composition }));
  const { stdout } = await child;
  const reports = JSON.parse(stdout);
  if (Object.values(reports).some(report => report.passed !== true)) {
    throw fault('PIPELINE_VERIFICATION_FAILED', 'One or more verification layers failed', reports);
  }
  return reports;
}

function compositionReceipt(value) {
  if (!value?.before || !value?.after || ![value.before, value.after].every(snapshot =>
    ['nodes', 'tracks', 'layers'].some(key => Array.isArray(snapshot[key]) && snapshot[key].length))) {
    throw fault('COMPOSITION_READBACK_REQUIRED', 'Supply nonempty inventories from the saved and reopened composition');
  }
  return value;
}

/**
 * Execute a standard offline-or-native pipeline through caller-owned adapters.
 * Adapters write to the new outputPath provided in their context and must write only
 * the requested work copy. buildGraphics returns {before, after, policy?} native
 * inventories. A Resolve timeline is {id, frame, timecode?}. An optional initialized
 * IncrementalCache stores verified handoffs under source-, order- and color-bound keys.
 * Resume from the returned checkpoint_path after correcting the failed stage.
 */
export async function runCrossAppPipeline({
  pipeline, workOrder, sourcePaths, outputDir, hostRevision, adapters,
  handoffContract, conversionAuthorization, timeline, lightroomPhotoId = null, cache,
  resumePath, pythonBin = defaultPython(), signal,
} = {}) {
  if (!Object.hasOwn(supported, pipeline)) throw new TypeError('Choose a supported cross-app pipeline');
  const spec = supported[pipeline];
  const fromLightroom = spec.host === 'lightroom';
  const directory = realpathSync.native(absolute(outputDir, 'outputDir'));
  if (!statSync(directory).isDirectory()) throw new TypeError('outputDir must be an existing directory');
  const order = new WorkOrderIR(workOrder, { baseDir: directory });
  if (order.value.host_app !== 'cross_app' || order.value.delivery_targets.length !== 1) {
    throw fault('PIPELINE_WORK_ORDER_REQUIRED', 'Supply a cross_app work order with one delivery target');
  }
  const steps = splitSteps(order.value.steps, spec.host);
  if (typeof adapters?.[spec.inlet] !== 'function' || typeof adapters?.[spec.edit] !== 'function') {
    throw new TypeError('Supply the inlet and edit adapters for ' + pipeline);
  }
  if (!fromLightroom && (typeof timeline?.id !== 'string' || !timeline.id.trim() ||
      !Number.isSafeInteger(timeline.frame) || timeline.frame < 0 ||
      (timeline.timecode !== undefined &&
        (typeof timeline.timecode !== 'string' || !/^\d{2}:\d{2}:\d{2}[:;]\d{2}$/.test(timeline.timecode))))) {
    throw new TypeError('Resolve requires a timeline id and zero-based frame');
  }
  const destinationTimeline = fromLightroom ? null : Object.freeze({ id: timeline.id, frame: timeline.frame,
    ...(timeline.timecode === undefined ? {} : { timecode: timeline.timecode }) });
  if (lightroomPhotoId !== null && typeof lightroomPhotoId !== 'string' && !Number.isSafeInteger(lightroomPhotoId)) {
    throw new TypeError('Invalid Lightroom photo ID');
  }
  if (!Array.isArray(sourcePaths) || !sourcePaths.length) throw new TypeError('Provide sourcePaths');
  const sources = sourcePaths.map(path => realpathSync.native(absolute(path, 'source path')));
  if (fromLightroom && sources.some(path => !rawTiff.test(path))) throw new TypeError('Lightroom intake requires RAW or TIFF sources');
  const contract = new ColorPipelineContract(handoffContract ?? order.value.color_contract, { baseDir: directory });
  if (fromLightroom && (contract.value.bit_depth !== 16 || contract.value.matrix_coefficients !== 'rgb' ||
      !contract.value.icc_profile_sha256)) {
    throw fault('TIFF_HANDOFF_CONTRACT_REQUIRED', 'The Lightroom handoff requires 16-bit RGB and an embedded ICC hash');
  }
  const target = order.value.delivery_targets[0];
  const finalPath = isAbsolute(target.path) ? target.path : join(directory, target.path);
  absolute(finalPath, 'delivery target');
  if (target.path.split(/[\\/]/).includes('..')) throw new TypeError('Delivery paths cannot contain parent-directory segments');
  if (!image.test(finalPath) && fromLightroom) throw new TypeError('The Lightroom return requires a rendered image');
  const finalContract = order.value.color_contract;
  const colorReport = verifyDeliveryProfile(contract.value, finalContract, target.profile,
    { baseDir: directory, authorization: conversionAuthorization });
  if (!colorReport.passed) throw fault(colorReport.violations[0].code, 'Delivery color contract validation failed', colorReport);
  const sourceEntries = await Promise.all(sources.map(async path => [path, await hashFile(path)]));
  const base = new AssetLineageManifest({ source_hashes: Object.fromEntries(sourceEntries), work_order_digest: order.digest,
    derived_hashes: {}, host_revision: hostRevision }).value;
  if (Object.keys(base.source_hashes).length !== sources.length || base.host_revision.host_app !== spec.host) {
    throw fault('PIPELINE_SOURCE_OR_REVISION', 'Use distinct sources and the inlet host revision');
  }
  const identity = sha256CanonicalJson({ pipeline, base, contract: contract.sha256, timeline: destinationTimeline, lightroomPhotoId });
  const outputRoots = { allowedOutputRoots: [directory] };
  const state = { completed: {}, runDir: null };

  function lineage() {
    const derived = Object.values(state.completed).map(item => [item.path, item.sha256]);
    return new AssetLineageManifest({ ...base, derived_hashes: Object.fromEntries(derived) }).value;
  }

  function sourceCheck() {
    const report = verifySourceImmutability(lineage());
    if (!report.passed) throw fault(report.violations[0].code, 'Source immutability check failed', report);
    return report;
  }

  function checkpoint(status, failure) {
    const manifest = lineage();
    const tag = randomUUID();
    const protectedPaths = [...sources, ...Object.keys(manifest.derived_hashes)];
    const filename = kind => assertSafeNewOutput(protectedPaths, join(state.runDir, kind + '-' + tag + '.json'), outputRoots);
    const lineagePath = filename('asset-lineage');
    const path = filename('resume');
    writeNewFileExclusive(lineagePath, JSON.stringify(manifest, null, 2));
    const saved = { schema: 'creative-cross-app-resume/v1', pipeline, identity, status, run_dir: state.runDir,
      lineage_path: lineagePath, completed: state.completed, next_stage: stages.find(stage => !state.completed[stage]) ?? null,
      ...(failure ? { failure } : {}) };
    writeNewFileExclusive(path, JSON.stringify(saved, null, 2));
    return { checkpoint_path: path, lineage_path: lineagePath, lineage: manifest, next_stage: saved.next_stage };
  }

  const lock = assertSafeNewOutput(sources, join(directory, '.creative-cross-app-' + identity + '.lock'), outputRoots);
  writeNewFileExclusive(lock, identity);
  const lockStat = lstatSync(lock, { bigint: true });
  try {
    if (resumePath !== undefined) {
      const savedPath = realpathSync.native(absolute(resumePath, 'resumePath'));
      if (!within(savedPath, directory)) throw fault('RESUME_OUTSIDE_OUTPUT', 'Resume path must be in the output directory');
      const saved = JSON.parse(readFileSync(savedPath, 'utf8'));
      if (saved.schema !== 'creative-cross-app-resume/v1' || saved.identity !== identity || !saved.completed) {
        throw fault('RESUME_MISMATCH', 'Resume requires the same sources, contracts, order and host revision');
      }
      const runDir = realpathSync.native(absolute(saved.run_dir, 'checkpoint run_dir'));
      if (!within(runDir, directory) || !within(savedPath, runDir)) {
        throw fault('RESUME_MISMATCH', 'Resume checkpoint is outside its run directory');
      }
      const recovered = {};
      for (const [index, stage] of stages.entries()) {
        const item = saved.completed[stage];
        if (!item) continue;
        const path = realpathSync.native(absolute(item.path, 'checkpoint artifact'));
        if ((index > 0 && !recovered[stages[index - 1]]) || !within(path, stage === 'delivery' ? directory : runDir) ||
            (stage === 'delivery' && !sameFileIdentity(path, finalPath)) ||
            await hashFile(path, [...sources, ...Object.values(recovered).map(prior => prior.path)]) !== item.sha256) {
          throw fault('RESUME_ARTIFACT_CHANGED', 'A saved artifact changed or does not match its stage');
        }
        recovered[stage] = { ...item, path };
      }
      state.runDir = runDir;
      state.completed = recovered;
    } else {
      assertSafeNewOutput(sources, finalPath, outputRoots);
      state.runDir = mkdtempSync(join(directory, 'creative-pipeline-'));
    }
    let running;
    try {
      sourceCheck();
      const context = { sourcePaths: Object.freeze([...sources]), timeline: destinationTimeline, signal,
        workOrder: order.value };
      const safeNew = path => assertSafeNewOutput([...sources, ...Object.values(state.completed).map(item => item.path)],
        path, outputRoots);
      if (!state.completed.handoff) {
        running = 'handoff';
        const path = safeNew(join(state.runDir, 'handoff-' + randomUUID() + spec.extension));
        const cacheKey = computeCacheKey({ artifactKind: 'proxy', inputHashes: sourceEntries.map(entry => entry[1]),
          algorithmVersion: 'creative-cross-app/v1', colorContractHash: contract.sha256, extraParams: identity });
        const cached = cache?.get(cacheKey);
        if (cached) {
          copyFileSync(cached.path, path, constants.COPYFILE_EXCL);
        } else {
          await adapters[spec.inlet]({ ...context, outputPath: path, steps: steps.inlet, colorContract: contract.value });
        }
        const sha256 = await hashFile(path, sources);
        if (cached && cached.sha256 !== sha256) throw fault('CACHE_READBACK_MISMATCH', 'Handoff cache SHA-256 mismatch');
        const verification = await verify(pythonBin, path, { media_kind: 'image' }, contract.value, signal);
        if (sha256 !== await hashFile(path, sources)) throw fault('ASSET_CHANGED_DURING_VERIFY', 'Handoff changed during verification');
        sourceCheck();
        state.completed.handoff = { path, sha256, verification, cache_key: cacheKey, cache_hit: Boolean(cached) };
        if (cache && !cached) cache.put(cacheKey, path, { pipeline, verified_sha256: sha256 });
        checkpoint('in_progress');
      }
      if (!state.completed.delivery) {
        running = 'delivery';
        const output = safeNew(finalPath);
        const staged = safeNew(join(state.runDir, 'delivery-' + randomUUID() + extname(output)));
        const handoff = state.completed.handoff;
        const native = await adapters[spec.edit]({ ...context, outputPath: staged, handoffPath: handoff.path,
          steps: steps.edit, colorContract: finalContract });
        if (await hashFile(handoff.path, sources) !== handoff.sha256) {
          throw fault('HANDOFF_CHANGED', 'The edit modified the verified handoff');
        }
        const sha256 = await hashFile(staged, [...sources, handoff.path]);
        const composition = fromLightroom ? undefined : compositionReceipt(native);
        const verification = await verify(pythonBin, staged, { name: target.profile }, finalContract, signal, composition);
        if (sha256 !== await hashFile(staged, [...sources, handoff.path])) {
          throw fault('ASSET_CHANGED_DURING_VERIFY', 'Delivery changed during verification');
        }
        sourceCheck();
        copyFileSync(staged, safeNew(output), constants.COPYFILE_EXCL);
        if (sha256 !== await hashFile(output, [...sources, handoff.path])) {
          throw fault('DELIVERY_READBACK_MISMATCH', 'Published delivery SHA-256 mismatch');
        }
        state.completed.delivery = { path: output, sha256, verification };
        checkpoint('in_progress');
      }
      if (!state.completed.return) {
        running = 'return';
        const delivery = state.completed.delivery;
        const common = { pipeline, asset: { path: delivery.path, sha256: delivery.sha256 }, steps: steps.return };
        const manifest = fromLightroom
          ? { ...common, action: 'import_and_stack', stack_with: { source_path: sources[0], catalog_photo_id: lightroomPhotoId } }
          : { ...common, action: 'compose_in_resolve', timeline: destinationTimeline, reference_still: state.completed.handoff.path };
        const path = safeNew(join(state.runDir, 'return-' + randomUUID() + '.json'));
        writeNewFileExclusive(path, JSON.stringify(manifest, null, 2));
        state.completed.return = { path, sha256: await hashFile(path, sources) };
      }
      const sourceVerification = sourceCheck();
      return { ok: true, pipeline, source_immutability: sourceVerification, completed: state.completed, ...checkpoint('complete') };
    } catch (error) {
      const failure = { stage: running ?? 'preflight', code: error.code ?? 'PIPELINE_STAGE_FAILED',
        error: String(error.message ?? error), ...(error.report ? { verification: error.report } : {}) };
      const sourceVerification = verifySourceImmutability(base);
      let saved;
      try { saved = checkpoint('interrupted', failure); }
      catch (checkpointError) { saved = { checkpoint_error: String(checkpointError.message), run_dir: state.runDir }; }
      return { ok: false, pipeline, failure, source_immutability: sourceVerification, completed: state.completed, ...saved };
    }
  } finally {
    const current = lstatSync(lock, { bigint: true, throwIfNoEntry: false });
    if (current && current.dev === lockStat.dev && current.ino === lockStat.ino) unlinkSync(lock);
  }
}
