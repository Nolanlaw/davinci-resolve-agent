import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import {
  existsSync, linkSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve, sep } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { startCreativeHostDaemon } from './creative-host-daemon.mjs';
import { DaemonClient, ensureDaemonRunning, readDaemonState } from './daemon-client.mjs';
import { assertSafeNewOutput, sameFileIdentity, writeNewFileExclusive } from './file-guard.mjs';

const script = fileURLToPath(import.meta.url);
const daemonScript = fileURLToPath(new URL('./creative-host-daemon.mjs', import.meta.url));
const c1Key = 'chaos/C1 detached client';
const c1Result = { frames: 84, output: 'original-request', bitDepth: 16 };
const waitOptions = { timeoutMs: 8_000 };
const sha256 = path => createHash('sha256').update(readFileSync(path)).digest('hex');
const transitions = job => job.events.filter(event => event.from_state !== event.to_state).map(event => event.to_state);
const starts = job => job.events.filter(event => event.reason === 'executor_started');

function processExists(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code === 'ESRCH') return false;
    throw error;
  }
}

async function eventually(check, timeoutMs = 5_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await delay(25);
  }
  throw new Error('The expected fault-injection state was not observed before the deadline');
}

export async function withChaosDirectory(run) {
  const temp = realpathSync.native(tmpdir());
  const root = mkdtempSync(join(temp, 'creative-host-chaos-'));
  const stateDir = join(root, 'state');
  try {
    return await run({ root, stateDir });
  } finally {
    try {
      const active = readDaemonState(stateDir);
      if (active && active.pid !== process.pid && processExists(active.pid)) {
        try {
          await new DaemonClient(active).shutdown({ timeoutMs: 2_000 });
          await eventually(() => !processExists(active.pid), 4_000);
        } catch {
          if (processExists(active.pid)) process.kill(active.pid, 'SIGKILL');
          await eventually(() => !processExists(active.pid));
        }
      }
    } finally {
      assert.equal(dirname(realpathSync.native(root)), temp);
      rmSync(root, { recursive: true, force: true, maxRetries: 10, retryDelay: 30 });
      assert.equal(existsSync(root), false);
    }
  }
}

function launchClient(role, stateDir) {
  const child = spawn(process.execPath, [script, '--client', role, stateDir], {
    windowsHide: true, stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
  });
  const exited = once(child, 'exit').then(([code, signal]) => ({ code, signal }));
  const report = Promise.race([
    once(child, 'message', { signal: AbortSignal.timeout(15_000) }).then(([message]) => {
      if (message.error) throw new Error(message.error);
      return message;
    }),
    exited.then(({ code, signal }) => { throw new Error('Chaos client exited before reporting: ' + (signal ?? code)); }),
  ]);
  return { child, exited, report };
}

async function finishClient(client) {
  if (!client) return;
  if (client.child.exitCode === null && client.child.signalCode === null) client.child.kill('SIGKILL');
  await client.exited;
}

async function clientProcess(role, stateDir) {
  try {
    if (role === 'submit') {
      const client = await ensureDaemonRunning({ stateDir });
      const submitted = await client.submitOrReclaimJob({
        operation_key: c1Key, executor: 'delayed', mode: 'write', hostApp: 'resolve',
        payload: { delayMs: 2_400, result: c1Result },
      });
      const running = await client.waitForJob(submitted.job.id, { ...waitOptions, states: ['Dispatched'] });
      process.send({
        id: running.id, state: running.state, receipt: running.receipt,
        daemonPid: readDaemonState(stateDir).pid, reclaimed: submitted.reclaimed,
      });
      await once(process, 'disconnect');
    } else if (role === 'reclaim') {
      const state = readDaemonState(stateDir);
      const client = new DaemonClient(state);
      const reclaimed = await client.submitOrReclaimJob({
        operation_key: c1Key, executor: 'noop', payload: { result: 'must-never-run' },
      });
      const landed = await client.waitForJob(reclaimed.job.id, waitOptions);
      process.send({ reclaimed, landed, daemonPid: state.pid }, () => process.disconnect());
    } else {
      throw new Error('Unknown chaos client role');
    }
  } catch (error) {
    process.exitCode = 1;
    process.send({ error: error.message }, () => process.disconnect());
  }
}

async function clientKilled() {
  return withChaosDirectory(async ({ stateDir }) => {
    let first;
    let second;
    try {
      first = launchClient('submit', stateDir);
      const dispatched = await first.report;
      assert.equal(dispatched.state, 'Dispatched');
      assert.equal(dispatched.reclaimed, false);
      assert.ok(dispatched.receipt.executionId);
      assert.notEqual(dispatched.daemonPid, first.child.pid);
      assert.equal(first.child.kill('SIGKILL'), true);
      const killed = await first.exited;
      assert.equal(killed.signal, 'SIGKILL');
      const firstClientPid = first.child.pid;
      first = null;

      second = launchClient('reclaim', stateDir);
      const { reclaimed, landed, daemonPid } = await second.report;
      assert.equal((await second.exited).code, 0);
      assert.notEqual(firstClientPid, second.child.pid);
      assert.equal(daemonPid, dispatched.daemonPid);
      assert.equal(reclaimed.reclaimed, true);
      assert.equal(reclaimed.job.id, dispatched.id);
      assert.equal(reclaimed.job.state, 'Dispatched');
      assert.equal(landed.state, 'Landed');
      assert.deepEqual(landed.result, c1Result);
      assert.deepEqual(landed.receipt, dispatched.receipt);
      assert.equal(starts(landed).length, 1);
      assert.deepEqual(transitions(landed), ['Queued', 'Dispatched', 'Landed']);
      return { clientExitSignal: killed.signal, daemonPid, executorInvocations: starts(landed).length, state: landed.state, result: landed.result };
    } finally {
      await Promise.all([finishClient(first), finishClient(second)]);
    }
  });
}

async function assertSingleton(stateDir) {
  const competitor = spawn(process.execPath, [daemonScript, '--state-dir', stateDir], {
    windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'],
  });
  let stderr = '';
  competitor.stderr.setEncoding('utf8');
  competitor.stderr.on('data', chunk => { stderr += chunk; });
  const exited = once(competitor, 'close', { signal: AbortSignal.timeout(4_000) });
  try {
    assert.deepEqual(await exited, [1, null]);
    assert.match(stderr, /state directory is locked/);
  } finally {
    if (competitor.exitCode === null && competitor.signalCode === null) {
      const stopped = once(competitor, 'close');
      competitor.kill('SIGKILL');
      await stopped;
    }
  }
}

async function daemonKilled() {
  return withChaosDirectory(async ({ stateDir }) => {
    const first = await ensureDaemonRunning({ stateDir });
    const firstState = readDaemonState(stateDir);
    await assertSingleton(stateDir);
    assert.equal(readDaemonState(stateDir).pid, firstState.pid);
    const host = { windowsSession: 1, hostApp: 'resolve', hostInstanceKey: 'C2' };
    const { job } = await first.submitOrReclaimJob({
      ...host, operation_key: 'chaos/C2', executor: 'external', timeoutMs: 25_000,
    });
    await first.waitForJob(job.id, { ...waitOptions, states: ['Dispatched'] });
    const receipt = { renderJobId: 'chaos-render-42' };
    assert.deepEqual((await first.transitionJob(job.id, { receipt })).receipt, receipt);
    const { job: queued } = await first.submitOrReclaimJob({ ...host, operation_key: 'chaos/C2 queued' });
    assert.equal(queued.state, 'Queued');

    assert.equal(process.kill(firstState.pid, 'SIGKILL'), true);
    await eventually(() => !processExists(firstState.pid));
    const second = await ensureDaemonRunning({ stateDir });
    const secondState = readDaemonState(stateDir);
    assert.notEqual(secondState.pid, firstState.pid);
    assert.equal(secondState.dbPath, firstState.dbPath);
    const recovered = await second.getJobByKey(job.operation_key);
    assert.equal(recovered.id, job.id);
    assert.equal(recovered.state, 'Unknown');
    assert.deepEqual(recovered.receipt, receipt);
    assert.equal(recovered.events.at(-1).reason, 'daemon_restart');
    assert.equal((await second.getJob(queued.id)).state, 'Queued');
    await assert.rejects(second.transitionJob(job.id, { state: 'Dispatched' }), { status: 409 });
    await assert.rejects(second.cancelJob(job.id), { status: 409, code: 'JOB_NOT_CANCELLABLE' });
    const landed = await second.transitionJob(job.id, {
      state: 'Landed', receipt, reason: 'late_native_receipt', result: { rendered: true },
    });
    assert.equal(landed.state, 'Landed');
    const verified = await second.transitionJob(job.id, { state: 'ReopenVerified', detail: { reopened: true } });
    assert.deepEqual(transitions(verified), ['Queued', 'Dispatched', 'Unknown', 'Landed', 'ReopenVerified']);
    assert.equal((await second.waitForJob(queued.id, waitOptions)).state, 'Landed');
    const db = new DatabaseSync(secondState.dbPath, { readOnly: true });
    try {
      assert.equal(db.prepare('PRAGMA journal_mode').get().journal_mode, 'wal');
      assert.equal(db.prepare('SELECT state FROM jobs WHERE id = ?').get(job.id).state, 'ReopenVerified');
    } finally {
      db.close();
    }
    return {
      crashedPid: firstState.pid, replacementPid: secondState.pid, singletonRejectExitCode: 1,
      states: transitions(verified), receiptPreserved: true, waitingWriterReleasedAfterReconciliation: true,
    };
  });
}

async function targetConflict() {
  return withChaosDirectory(async ({ root, stateDir }) => {
    const client = await ensureDaemonRunning({ stateDir });
    const target = join(root, 'target.psd');
    const output = join(root, 'new-output.psd');
    writeFileSync(target, 'image before the human edit', { flag: 'wx' });
    const expected = { sha256: sha256(target) };
    const host = { hostApp: 'photoshop', hostInstanceKey: 'C3' };
    const { job: blocker } = await client.submitOrReclaimJob({ ...host, operation_key: 'chaos/C3 blocker', executor: 'external' });
    await client.waitForJob(blocker.id, { ...waitOptions, states: ['Dispatched'] });
    const spec = {
      ...host, operation_key: 'chaos/C3', executor: 'host_mock', mode: 'write', targetPath: target,
      outputPath: output, sourcePaths: [target], allowedOutputRoots: [root], expectedTargetFingerprint: expected,
      payload: { data: 'new work copy bytes' },
    };
    const submitting = client.submitOrReclaimJob(spec).then(job => ({ job }), error => ({ error }));
    const queued = await eventually(async () => {
      try { return await client.getJobByKey(spec.operation_key); }
      catch (error) { if (error.status !== 404) throw error; return null; }
    });
    assert.equal(queued.state, 'Queued');
    writeFileSync(target, 'image after the human edit');
    const observed = { sha256: sha256(target) };
    assert.notEqual(observed.sha256, expected.sha256);
    await client.transitionJob(blocker.id, { state: 'Landed', receipt: { closed: true } });
    const { error } = await submitting;
    assert.equal(error?.status, 409);
    assert.equal(error.code, 'TARGET_CONFLICT');
    assert.deepEqual(error.body.expected, expected);
    assert.deepEqual(error.body.observed, observed);
    assert.deepEqual(error.body.diff, [{ field: 'sha256', expected: expected.sha256, observed: observed.sha256 }]);
    assert.equal(error.body.action, 'reconcile_or_work_copy');
    assert.deepEqual(transitions(error.body.job), ['Queued', 'Conflict']);
    assert.equal(existsSync(output), false);
    assert.equal(sha256(target), observed.sha256);

    const { job: workCopy } = await client.submitOrReclaimJob({
      ...spec, operation_key: 'chaos/C3 reconciled', expectedTargetFingerprint: observed,
    });
    assert.equal((await client.waitForJob(workCopy.id, waitOptions)).state, 'Landed');
    assert.equal(readFileSync(output, 'utf8'), 'new work copy bytes');
    assert.equal(sha256(target), observed.sha256);
    return { httpStatus: error.status, conflictCode: error.code, targetHashUnchanged: true, reconciledWorkCopy: true };
  });
}

async function hostTimeout() {
  return withChaosDirectory(async ({ stateDir }) => {
    const client = await ensureDaemonRunning({ stateDir });
    const host = { hostApp: 'lightroom', hostInstanceKey: 'C4' };
    const { job } = await client.submitOrReclaimJob({
      ...host, operation_key: 'chaos/C4', executor: 'delayed', timeoutMs: 90,
      payload: { delayMs: 1_150, result: { enhanced: true, bitDepth: 16 } },
    });
    const unknown = await client.waitForJob(job.id, { ...waitOptions, states: ['Unknown'] });
    assert.equal(unknown.events.at(-1).reason, 'executor_timeout');
    assert.equal(unknown.error.code, 'EXECUTOR_TIMEOUT');
    const reclaimed = await client.submitOrReclaimJob({ ...host, operation_key: job.operation_key });
    assert.equal(reclaimed.reclaimed, true);
    assert.equal(reclaimed.job.id, job.id);
    assert.equal(reclaimed.job.state, 'Unknown');
    const { job: waiter } = await client.submitOrReclaimJob({ ...host, operation_key: 'chaos/C4 waiter' });
    assert.equal(waiter.state, 'Queued');
    await assert.rejects(client.cancelJob(job.id), { status: 409 });
    const landed = await client.waitForJob(job.id, { ...waitOptions, states: ['Landed'] });
    assert.deepEqual(landed.result, { enhanced: true, bitDepth: 16 });
    assert.equal(landed.events.at(-1).reason, 'late_executor_receipt');
    assert.deepEqual(landed.receipt, unknown.receipt);
    assert.equal(starts(landed).length, 1);
    assert.deepEqual(transitions(landed), ['Queued', 'Dispatched', 'Unknown', 'Landed']);
    assert.equal((await client.waitForJob(waiter.id, waitOptions)).state, 'Landed');
    return { states: transitions(landed), executorInvocations: starts(landed).length, lateReceiptAccepted: true };
  });
}

function testFileIdentities(root) {
  const allowed = join(root, 'allowed');
  const outside = join(root, 'outside');
  mkdirSync(allowed);
  mkdirSync(outside);
  const source = join(root, 'Original.PSD');
  const existing = join(allowed, 'existing.psd');
  const hardlink = join(allowed, 'hardlink.psd');
  const redirect = join(allowed, 'redirect');
  writeFileSync(source, 'protected source', { flag: 'wx' });
  writeFileSync(existing, 'unrelated existing output', { flag: 'wx' });
  linkSync(source, hardlink);
  symlinkSync(outside, redirect, process.platform === 'win32' ? 'junction' : 'dir');
  const originalHash = sha256(source);
  const existingHash = sha256(existing);
  const options = { allowedOutputRoots: [allowed] };
  const rejections = [];
  function rejects(label, path, code) {
    assert.throws(() => assertSafeNewOutput([source], path, options), { code });
    rejections.push(label);
  }
  if (process.platform === 'win32') {
    const caseAlias = join(root, 'original.psd');
    assert.equal(sameFileIdentity(source, caseAlias), true);
    rejects('case_alias', caseAlias, 'OUTPUT_ALIASES_SOURCE');
    rejects('alternate_data_stream', source + ':alternate', 'UNSAFE_OUTPUT_PATH');
  }
  const cwd = process.cwd();
  try {
    process.chdir(root);
    const relativeAlias = '.' + sep + 'Original.PSD';
    assert.equal(sameFileIdentity(source, relativeAlias), true);
    rejects('relative_alias', relativeAlias, 'OUTPUT_ALIASES_SOURCE');
  } finally {
    process.chdir(cwd);
  }
  rejects('parent_traversal', allowed + sep + '..' + sep + 'escape.psd', 'OUTPUT_TRAVERSAL');
  rejects('existing_output', existing, 'OUTPUT_EXISTS');
  assert.equal(sameFileIdentity(source, hardlink), true);
  rejects('hardlink', hardlink, 'OUTPUT_ALIASES_SOURCE');
  rejects('linked_parent_escape', join(redirect, 'escape.psd'), 'OUTPUT_OUTSIDE_ROOT');
  rejects('absolute_escape', join(outside, 'escape.psd'), 'OUTPUT_OUTSIDE_ROOT');
  assert.throws(() => writeNewFileExclusive(hardlink, 'must not overwrite'), { code: 'EEXIST' });
  assert.throws(() => writeNewFileExclusive(existing, 'must not overwrite'), { code: 'EEXIST' });
  const safe = assertSafeNewOutput([source], join(allowed, 'new.psd'), options);
  writeNewFileExclusive(safe, 'safe output');
  assert.equal(readFileSync(safe, 'utf8'), 'safe output');
  assert.equal(sha256(source), originalHash);
  assert.equal(sha256(hardlink), originalHash);
  assert.equal(sha256(existing), existingHash);
  assert.equal(existsSync(join(outside, 'escape.psd')), false);
  return rejections;
}

async function vramCases(client, getMaximum) {
  const budget = { estimatedVramMiB: 4_232 };
  const specs = [0, 1, 2].map(index => ({
    ...budget, operation_key: 'chaos/C5 heavy-' + index, gpuTier: 'heavy',
    executor: 'gpu_fixture', hostInstanceKey: 'gpu-host-' + index, payload: { bitDepth: 16, space: 'ACEScg' },
  }));
  const submitted = await Promise.all(specs.map(spec => client.submitOrReclaimJob(spec)));
  const jobs = await Promise.all(submitted.map(({ job }) => client.waitForJob(job.id, waitOptions)));
  const queueWaitMs = jobs.map(job => job.queueWaitMs);
  assert.equal(getMaximum(), 1);
  for (const job of jobs) {
    assert.equal(job.state, 'Landed');
    assert.deepEqual(job.result, { bitDepth: 16, space: 'ACEScg' });
    assert.equal(job.scheduling.budget.requiredMiB, 5_000);
  }
  assert.equal(queueWaitMs.filter(wait => wait > 0).length >= 2, true);
  let invoked = false;
  const insufficient = { estimatedVramMiB: 4_233 };
  const recommendation = await client.withVramLease({ ...insufficient, onInsufficient: 'recommend_proxy_first' }, () => {
    invoked = true;
  });
  assert.equal(invoked, false);
  assert.equal(recommendation.decision, 'recommend_proxy_first');
  assert.equal(recommendation.warning.code, 'VRAM_BUDGET_EXCEEDED');
  assert.equal(recommendation.warning.requiredMiB, 5_001);
  assert.equal(recommendation.warning.availableMiB, 5_000);
  const tooLarge = await client.requestVramLease(insufficient);
  assert.equal(tooLarge.decision, 'queued_for_vram');
  assert.equal(tooLarge.warning.code, 'VRAM_BUDGET_EXCEEDED');
  await client.releaseVramLease(tooLarge.leaseId);

  const holder = await client.requestVramLease({ ...budget, ttlMs: 530 });
  assert.equal(holder.decision, 'granted');
  const queued = await Promise.all([1, 2].map(owner => client.requestVramLease({ ...budget, ownerId: 'waiter-' + owner })));
  assert.deepEqual(queued.map(waiter => waiter.decision), ['queued_for_vram', 'queued_for_vram']);
  const fifo = (await client.health()).vram.queued.map(waiter => waiter.leaseId);
  assert.equal(fifo.length, 2);
  await delay(180);
  const renewed = await client.heartbeatVramLease(holder.leaseId);
  assert.ok(renewed.lease.expiresAt > holder.lease.expiresAt);
  await delay(Math.max(1, holder.lease.expiresAt - Date.now() + 25));
  assert.equal((await client.health()).vram.lease.leaseId, holder.leaseId);
  const reassigned = await eventually(async () => {
    const active = (await client.health()).vram.lease;
    return active?.leaseId === fifo[0] && active;
  });
  await assert.rejects(client.heartbeatVramLease(holder.leaseId), { status: 404 });
  assert.equal((await client.requestVramLease({ leaseId: fifo[1] })).decision, 'queued_for_vram');
  await client.releaseVramLease(reassigned.leaseId);
  assert.equal((await client.requestVramLease({ leaseId: fifo[1] })).decision, 'granted');
  await client.releaseVramLease(fifo[1]);

  const checked = await client.withVramLease({ ...budget, ttlMs: 300 }, async (lease, signal) => {
    await delay(490, undefined, { signal });
    assert.equal((await client.health()).vram.lease.leaseId, lease.leaseId);
    return 'heartbeat-held';
  });
  assert.equal(checked, 'heartbeat-held');
  assert.equal((await client.health()).vram.lease, null);
  return { queueWaitMs, maximumConcurrentHeavyLeases: getMaximum(), budgetDecision: recommendation.decision, ttlReclaimed: true, fifoPreserved: true };
}

async function fileAndVram() {
  return withChaosDirectory(async ({ root, stateDir }) => {
    const rejectedPaths = testFileIdentities(root);
    let active = 0;
    let maximum = 0;
    const daemon = await startCreativeHostDaemon({
      stateDir, probeGpuMemory: () => ({ totalMiB: 8_192, usedMiB: 3_192, freeMiB: 5_000 }),
      executors: {
        gpu_fixture: {
          async execute({ job }) {
            active++;
            maximum = Math.max(active, maximum);
            try {
              await delay(140);
              return job.spec.payload;
            } finally {
              active--;
            }
          },
        },
      },
    });
    try {
      const vram = await vramCases(new DaemonClient(daemon.state), () => maximum);
      return { rejectedPaths, sourceHashUnchanged: true, ...vram };
    } finally {
      await daemon.close();
    }
  });
}

export const CHAOS_SCENARIOS = Object.freeze({
  C1: clientKilled,
  C2: daemonKilled,
  C3: targetConflict,
  C4: hostTimeout,
  C5: fileAndVram,
});

export async function runChaosSuite() {
  const scenarios = [];
  for (const [id, run] of Object.entries(CHAOS_SCENARIOS)) {
    const start = Date.now();
    try {
      const evidence = await run();
      scenarios.push({ id, passed: true, durationMs: Date.now() - start, evidence });
    } catch (error) {
      scenarios.push({ id, passed: false, durationMs: Date.now() - start, error: error.stack });
    }
  }
  return { passed: scenarios.every(scenario => scenario.passed), scenarios };
}

if (process.argv[1] && resolve(process.argv[1]) === script) {
  const [mode, role, stateDir] = process.argv.slice(2);
  if (mode === '--client' && typeof process.send === 'function') {
    await clientProcess(role, stateDir);
  } else if (mode === undefined || mode === '--json') {
    const report = await runChaosSuite();
    console.log(JSON.stringify(report, null, 2));
    if (!report.passed) process.exitCode = 1;
  } else {
    process.stderr.write('Usage: node chaos-suite.mjs [--json]\n');
    process.exitCode = 2;
  }
}
