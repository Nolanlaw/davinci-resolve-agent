import { execFile, execFileSync, spawn } from 'node:child_process';
import { existsSync } from 'node:fs';
import { lstat, mkdir, mkdtemp, realpath, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { parseArgs, promisify } from 'node:util';

export const root = fileURLToPath(new URL('../../', import.meta.url));
const exec = promisify(execFile);
const time = start => Math.max(0.001, Number((performance.now() - start).toFixed(3)));

// The Lightroom entry already has a graceful SIGTERM handler. Use it for stdio
// EOF too because Windows has no catchable external SIGTERM for Node processes.
export const lightroomStdioArgs = [
  '--import', 'data:text/javascript,' + encodeURIComponent(
    "process.stdin.once('end', () => process.emit('SIGTERM', 'SIGTERM'));"),
  'scripts/lightroom-mcp-local.mjs',
];

export function pythonCommand(env = process.env) {
  const installed = env.LOCALAPPDATA && join(env.LOCALAPPDATA, 'Programs', 'Python', 'Python312', 'python.exe');
  return env.PHASE4_PYTHON_BIN || (installed && existsSync(installed) ? installed : process.platform === 'win32' ? 'python' : 'python3');
}

// Keep host bridge credentials and user-configured preload options outside the benchmark.
export function offlineEnv() {
  const names = ['PATH', 'SystemRoot', 'WINDIR', 'SystemDrive', 'ComSpec', 'TEMP', 'TMP', 'TMPDIR',
    'LOCALAPPDATA', 'ProgramData', 'HOMEDRIVE', 'HOMEPATH', 'USERPROFILE',
    'RESOLVE_SCRIPT_API', 'RESOLVE_SCRIPT_LIB', 'RESOLVE_INSTALL_DIR', 'PHASE4_PYTHON_BIN',
    'FFMPEG_BIN', 'FFPROBE_BIN'];
  return { ...Object.fromEntries(names.filter(name => process.env[name] !== undefined)
    .map(name => [name, process.env[name]])), PYTHONDONTWRITEBYTECODE: '1' };
}

export async function windowsPowerShell(script, { env = process.env, timeout = 15000 } = {}) {
  const command = join(process.env.SystemRoot || 'C:/Windows', 'System32/WindowsPowerShell/v1.0/powershell.exe');
  const encoded = Buffer.from('[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)' + '\n' + script, 'utf16le');
  const { stdout } = await exec(command, ['-NoProfile', '-NonInteractive', '-EncodedCommand', encoded.toString('base64')],
    { env, timeout, windowsHide: true, encoding: 'utf8' });
  return stdout.trim();
}

export async function appPids(name) {
  if (!/^[A-Za-z]+$/.test(name)) throw new Error('Invalid process image name');
  const result = await windowsPowerShell(
    "@(Get-Process -Name '" + name + "' -ErrorAction SilentlyContinue) | ForEach-Object { $_.Id }");
  return result ? result.split(/\s+/).map(Number) : [];
}

async function descendants(pid) {
  if (process.platform === 'win32') {
    const script = [
      "$ErrorActionPreference = 'Stop'",
      'function Get-DescendantId([int]$Parent) {',
      '  Get-CimInstance Win32_Process -Filter ("ParentProcessId={0}" -f $Parent) | ForEach-Object {',
      '    $_.ProcessId',
      '    Get-DescendantId $_.ProcessId',
      '  }',
      '}',
      'Get-DescendantId ' + pid,
    ].join('\n');
    const ids = await windowsPowerShell(script);
    return ids ? ids.split(/\s+/).map(Number) : [];
  }
  const { stdout } = await exec('ps', ['-eo', 'pid=,ppid='], { timeout: 5000 });
  const rows = stdout.trim().split('\n').map(row => row.trim().split(/\s+/).map(Number));
  const children = parent => rows.filter(row => row[1] === parent).flatMap(([id]) => [id, ...children(id)]);
  return children(pid);
}

export function pidAlive(pid) {
  try { process.kill(pid, 0); return true; }
  catch (error) { if (error.code === 'ESRCH') return false; throw error; }
}

export async function waitFor(predicate, timeout, message, interval = 125) {
  const end = performance.now() + timeout;
  do {
    if (await predicate()) return;
    await sleep(interval);
  } while (performance.now() < end);
  throw new Error(message);
}

export async function createLiveDir(path) {
  const destination = resolve(path);
  const workspace = resolve(root);
  const rel = relative(workspace, destination);
  const parts = rel.split(sep);
  const protectedDirs = ['upstream', 'runtime', 'fixtures', 'evidence', 'releases', 'scripts', 'tests', 'docs'];
  if (!rel || isAbsolute(rel) || parts[0] === '..' || parts[0].startsWith('.') ||
      protectedDirs.includes(parts[0].toLowerCase())) {
    throw new Error('Use a new run directory under the workspace');
  }
  let parent = await realpath(workspace);
  for (const part of parts.slice(0, -1)) {
    parent = join(parent, part);
    try { await mkdir(parent); }
    catch (error) { if (error.code !== 'EEXIST') throw error; }
    if (!(await lstat(parent)).isDirectory()) throw new Error('Run directory parent is a link or file');
  }
  await mkdir(join(parent, parts.at(-1)));
}

export async function closeGui(name, pid) {
  if (!pid || !pidAlive(pid)) return;
  if (!/^[A-Za-z]+$/.test(name) || !Number.isSafeInteger(pid)) throw new Error('Invalid owned process identity');
  await windowsPowerShell([
    "$p = Get-Process -Id " + pid + " -ErrorAction SilentlyContinue",
    "if ($p -and ($p.ProcessName -eq '" + name + "')) { $null = $p.CloseMainWindow() }",
  ].join('\n'));
  await waitFor(() => !pidAlive(pid), 25000, name + ' did not exit after CloseMainWindow');
}

// MCP stdio is newline-delimited UTF-8 JSON. Keep the wire byte count before parsing.
export async function withMcp({ command, args, env, cwd = root, trackDescendants = false }, visit) {
  const started = performance.now();
  const child = spawn(command, args, { cwd, env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
  const reader = createInterface({ input: child.stdout, crlfDelay: Infinity });
  const pending = new Map();
  let stderr = '';
  let startupError;
  let id = 0;
  const failPending = error => {
    for (const slot of pending.values()) slot.reject(error);
    pending.clear();
  };
  const exited = new Promise(done => {
    child.once('error', error => {
      startupError = error;
      failPending(error);
      done({ exit_code: null, signal: null });
    });
    child.once('exit', (code, signal) => {
      failPending(new Error('MCP process exited during request (' + (code ?? signal) + ')'));
      done({ exit_code: code, signal });
    });
  });
  child.stderr.setEncoding('utf8').on('data', chunk => { stderr = (stderr + chunk).slice(-4000); });
  child.stdin.on('error', failPending);
  reader.on('line', line => {
    if (!line.trim()) return;
    let message;
    try { message = JSON.parse(line); }
    catch (error) {
      failPending(new Error('Invalid JSON on MCP stdout', { cause: error }));
      return;
    }
    const slot = pending.get(message.id);
    if (!slot) return;
    pending.delete(message.id);
    if (message.error) slot.reject(new Error('MCP ' + slot.method + ' returned ' + message.error.message));
    else slot.resolve({ result: message.result, bytes: Buffer.byteLength(line) });
  });

  function send(message) {
    if (startupError || child.exitCode !== null || child.signalCode !== null) {
      throw startupError || new Error('MCP stdio is closed');
    }
    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
  }
  async function request(method, params = {}, timeout = 25000) {
    const current = ++id;
    let timer;
    try {
      return await new Promise((resolveRequest, reject) => {
        pending.set(current, { method, resolve: resolveRequest, reject });
        timer = setTimeout(() => reject(new Error('MCP request timed out: ' + method)), timeout);
        send({ id: current, method, params });
      });
    } finally {
      clearTimeout(timer);
      pending.delete(current);
    }
  }
  const finished = { pid: child.pid, observed_pids: child.pid ? [child.pid] : [] };
  let data;
  let error;
  try {
    const { result } = await request('initialize', {
      protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 'creative-phase4', version: '0.2.0' },
    });
    const initializeMs = time(started);
    if (!result?.capabilities?.tools) throw new Error('MCP server did not expose tools');
    send({ method: 'notifications/initialized', params: {} });
    data = await visit({ request, initializeMs, serverInfo: result.serverInfo });
  } catch (failure) {
    error = failure;
  } finally {
    if (trackDescendants && child.pid) {
      try { finished.observed_pids.push(...await descendants(child.pid)); }
      catch (failure) { error ??= failure; }
    }
    child.stdin.end();
    let status = await Promise.race([exited, sleep(8500, null, { ref: false })]);
    finished.graceful = Boolean(status && status.exit_code === 0);
    if (!status) {
      child.kill();
      status = await Promise.race([exited, sleep(4000, null, { ref: false })]);
    }
    reader.close();
    if (status) Object.assign(finished, status);
    // The Lightroom facade owns another Node process. EOF must reach it as well.
    try {
      await waitFor(() => finished.observed_pids.every(pid => !pidAlive(pid)), 6000, 'MCP process still running');
    } catch (failure) {
      error ??= failure;
    }
    finished.residual_pids = finished.observed_pids.filter(pidAlive);
    if (!finished.graceful) error ??= new Error('MCP did not exit normally on stdin EOF');
  }
  if (error) throw new Error(error.message + (stderr.trim() ? '\n' + stderr.trim() : ''), { cause: error });
  return { data, process: finished };
}

export async function listTools(request) {
  const tools = [];
  const seenCursors = new Set();
  let bytes = 0;
  let cursor;
  do {
    const page = await request('tools/list', cursor ? { cursor } : {});
    if (!Array.isArray(page.result?.tools)) throw new Error('Invalid tools/list response');
    tools.push(...page.result.tools);
    bytes += page.bytes;
    cursor = page.result.nextCursor;
    if (cursor && seenCursors.has(cursor)) throw new Error('MCP tools/list cursor loop');
    seenCursors.add(cursor);
  } while (cursor);
  return { tools, bytes };
}

export async function callTool(request, name, args, timeout) {
  const { result } = await request('tools/call', { name, arguments: args }, timeout);
  const item = result?.content?.find(entry => entry.type === 'text');
  let parsed;
  if (item) {
    try { parsed = JSON.parse(item.text); }
    catch { parsed = item.text; }
  }
  const value = result?.structuredContent?.result ?? result?.structuredContent ?? parsed;
  if (!result || result.isError || value?.ok === false || value?.success === false || value?.error) {
    throw new Error(name + ' failed: ' + JSON.stringify(value ?? result));
  }
  return value;
}

export async function twoOfflinePorts() {
  const sockets = [createServer(), createServer()];
  try {
    return await Promise.all(sockets.map(server => new Promise((done, fail) => {
      server.once('error', fail);
      server.listen(0, '127.0.0.1', () => done(String(server.address().port)));
    })));
  } finally {
    await Promise.all(sockets.map(server => new Promise(done => server.close(done))));
  }
}

const configReader = 'import json, pathlib, sys, tomllib\n' +
  'cfg = tomllib.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8-sig"))["mcp_servers"]\n' +
  'names = ("creative_photoshop", "creative_lightroom", "creative_resolve")\n' +
  'print(json.dumps({name: cfg[name]["enabled_tools"] for name in names}))';

export function readConfiguredTools(config = join(root, '.codex/config.toml')) {
  return JSON.parse(execFileSync(pythonCommand(), ['-B', '-X', 'utf8', '-c', configReader, config],
    { cwd: root, env: offlineEnv(), encoding: 'utf8', windowsHide: true, timeout: 15000 }));
}

function tokens(data) {
  const count4 = Math.ceil(Array.from(data).length / 4);
  // Split off JSON punctuation, underscore-delimited identifier segments and non-ASCII characters.
  // This intentionally overcounts some tokenizer merges.
  const groups = data.match(/[A-Za-z]+|[0-9]+|[^\s]/gu) || [];
  const calibrated = groups.reduce((total, group) => total + Math.ceil(group.length / (/\d/.test(group) ? 3 : 4)), 0);
  return { estimated_tokens_chars_div4: count4, estimated_tokens_calibrated: Math.max(count4, calibrated) };
}

const row = (tool, index) => ({ name: tool.name, schema_bytes: Buffer.byteLength(JSON.stringify(tool)), index });
const quoteCsv = value => '"' + value.replaceAll('"', '""') + '"';

async function benchmark(out) {
  await mkdir(out, { recursive: true });
  const whitelist = readConfiguredTools();
  const temp = await mkdtemp(join(out, '.stdio-'));
  try {
    const source = join(temp, 'sample.xmp');
    await writeFile(source, '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF' +
      ' xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description' +
      ' xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:ProcessVersion="15.4"/>' +
      '</rdf:RDF></x:xmpmeta>');
    const csv = join(temp, 'batch.csv');
    await writeFile(csv, 'input_path,output_path\n' + [source, join(temp, 'unused.psd')].map(quoteCsv).join(',') + '\n');
    const [requestPort, responsePort] = await twoOfflinePorts();
    const common = { ...offlineEnv(), CREATIVE_HOST_DAEMON_STATE_DIR: join(temp, 'daemon') };
    const lightroom = {
      ...common, APPDATA: join(temp, 'appdata'), LIGHTROOM_MCP_STATE_DIR: join(temp, 'bridge'),
      LIGHTROOM_MCP_TOKEN_PATH: join(temp, 'absent'), LIGHTROOM_MCP_REQUEST_PORT: requestPort,
      LIGHTROOM_MCP_RESPONSE_PORT: responsePort, LIGHTROOM_MCP_TOOLSETS: 'all',
    };
    const lr = ['lightroom_xmp_sidecar', { action: 'inspect', source_path: source }, value => value?.ok === true];
    const targets = [
      ['photoshop', 'creative_photoshop', 27, process.execPath, ['scripts/photoshop-mcp-local.mjs'],
        { ...common, HOME: temp, APPDATA: join(temp, 'ps-appdata'), PHOTOSHOP_MCP_HOME: join(temp, 'ps-home'),
          PHOTOSHOP_INCLUDE_LOCAL_RECIPES: '1', PHOTOSHOP_UXP_BRIDGE_PORT: '0',
          PHOTOSHOP_TOOL_WHITELIST: whitelist.creative_photoshop.join(',') },
        ['photoshop_stack_actions_and_batch', { operation: 'csv_batch_plan', csv_path: csv, dry_run: true },
          value => value?.execution === 'plan_only' && value.jobs?.length === 1]],
      ['lightroom_all', 'creative_lightroom', 80, process.execPath, lightroomStdioArgs, lightroom, lr],
      ['lightroom_local', null, 8, process.execPath, lightroomStdioArgs,
        { ...lightroom, LIGHTROOM_MCP_SKIP_UPSTREAM: '1' }, lr],
      ['resolve', 'creative_resolve', 53, pythonCommand(), ['-B', '-X', 'utf8', 'scripts/resolve-mcp-local.py'],
        { ...common, APPDATA: join(temp, 'resolve-appdata'), RESOLVE_MCP_LOG_FILE: '',
          RESOLVE_MCP_RESULT_ENVELOPE: 'off', DAVINCI_RESOLVE_MCP_UPDATE_MODE: 'off' },
        ['resolve_fusion_comp_builder', { nodes: [{ id: 'Title', type: 'TextPlus' }], dry_run: true },
          value => value?.dry_run === true && typeof value.setting === 'string']],
    ];
    const servers = {};
    const eager = [];
    const selected = [];
    for (const [key, configName, expected, command, args, env, [name, arguments_, confirm]] of targets) {
      const { data, process } = await withMcp({ command, args, env, trackDescendants: key === 'lightroom_all' },
        async ({ request, initializeMs }) => {
          const listing = performance.now();
          const { tools, bytes } = await listTools(request);
          const toolsListMs = time(listing);
          const names = new Set(tools.map(tool => tool.name));
          if (names.size !== expected || tools.length !== expected) {
            throw new Error(key + ' tools/list expected ' + expected + ', received ' + tools.length + ' (' + names.size + ' distinct)');
          }
          const configured = configName ? whitelist[configName] : [];
          const missing = configured.filter(item => !names.has(item));
          if (missing.length) throw new Error(key + ' Codex whitelist names missing: ' + missing.join(', '));
          const warm = performance.now();
          const result = await callTool(request, name, arguments_);
          const warmMs = time(warm);
          if (!confirm(result)) throw new Error(name + ' did not return the offline plan or readback');
          if (configName) {
            eager.push(...tools);
            selected.push(...tools.filter(tool => configured.includes(tool.name)));
          }
          const schemas = JSON.stringify(tools);
          return { initialize_ms: initializeMs, tools_list_ms: toolsListMs, tool_count: tools.length,
            tools_list_json_bytes: bytes, serialized_tool_schema_bytes: Buffer.byteLength(schemas),
            ...tokens(schemas), top5_largest_tools: tools.map(row)
              .sort((a, b) => b.schema_bytes - a.schema_bytes || a.index - b.index).slice(0, 5)
              .map(({ name, schema_bytes }) => ({ name, schema_bytes })),
            warm_tool: name, warm_call_ms: warmMs, codex_tool_count: configured.length };
        });
      servers[key] = { ...data, process };
    }
    const full = tokens(JSON.stringify(eager));
    const codex = tokens(JSON.stringify(selected));
    const lazyProxy = { name: 'creative_tool_discovery', description: 'Inspect the named app tool schema on demand.',
      inputSchema: { type: 'object', properties: { app: { type: 'string' }, tool: { type: 'string' } },
        required: ['app', 'tool'] } };
    const lazy = tokens(JSON.stringify([...selected, lazyProxy]));
    const eagerCalibrated = full.estimated_tokens_calibrated;
    const saving = estimated => Math.round((1 - estimated / eagerCalibrated) * 10000) / 100;
    return { schema: 'creative-mcp-surface/v1', total_tool_count: eager.length, servers,
      comparison: {
        eager: { tool_count: eager.length, ...full },
        codex: { tool_count: selected.length, ...codex, token_savings_percent: saving(codex.estimated_tokens_calibrated) },
        codex_plus_lazy_proxy: { initial_schema_count: selected.length + 1, ...lazy,
          token_savings_percent: saving(lazy.estimated_tokens_calibrated),
          proxy_is_modeled: true, lazy_schema_cost: 'Only schemas fetched in the session are added after startup' },
      },
      measurement: { bytes: 'UTF-8 tools/list JSON-RPC response lines, excluding delimiters',
        token_method: 'Compact tool schemas, Unicode character count / 4, plus lexical JSON estimate',
        latency: 'One cold initialize, list timing, and one warm offline tool call per stdio process',
        live_apps_started: 0, all_children_exited: Object.values(servers).every(server => !server.process.residual_pids.length) } };
  } finally {
    await rm(temp, { recursive: true, force: true });
  }
}

function markdown(report) {
  const labels = { photoshop: 'Photoshop', lightroom_all: 'Lightroom Classic 全量',
    lightroom_local: 'Lightroom Classic 本地配方', resolve: 'DaVinci Resolve' };
  const lines = ['# Creative Agent MCP 工具面基准', '',
    '| 工具面 | 工具数 | 初始化（ms） | 列举（ms） | UTF-8 字节 | 字符 ÷ 4 | JSON 估算 | 热调用（ms） |',
    '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |'];
  for (const [key, server] of Object.entries(report.servers)) {
    lines.push('| ' + [labels[key], server.tool_count, server.initialize_ms, server.tools_list_ms,
      server.tools_list_json_bytes, server.estimated_tokens_chars_div4, server.estimated_tokens_calibrated,
      server.warm_call_ms].join(' | ') + ' |');
  }
  const { eager, codex, codex_plus_lazy_proxy: lazy } = report.comparison;
  lines.push('', '全量 Eager 注入 ' + eager.tool_count + ' 项，估算 ' + eager.estimated_tokens_calibrated + ' Token。',
    'Codex 白名单保留 ' + codex.tool_count + ' 项，初始估算节省 ' + codex.token_savings_percent + '%。',
    'Codex 加 Antigravity 按需加载的场景计入一个代理描述，初始估算节省 ' + lazy.token_savings_percent +
      '%。会话运行中还需计入实际加载的工具描述。',
    '', '字节数取自原始 JSON-RPC 回执。Token 依据紧凑 JSON 的字符、标识符和标点估算。' +
      '耗时为各入口各一次实测，热调用只运行离线配方。');
  for (const [key, server] of Object.entries(report.servers)) {
    lines.push('', '## ' + labels[key] + ' 最大的五项', '',
      ...server.top5_largest_tools.map(item => '- ' + item.name + ' · ' + item.schema_bytes + ' 字节'));
  }
  return lines.join('\n') + '\n';
}

async function main() {
  const { values } = parseArgs({ options: {
    'out-dir': { type: 'string' }, json: { type: 'boolean' }, help: { type: 'boolean' },
  } });
  if (values.help) {
    console.log('Usage: node scripts/core/benchmark-mcp-surface.mjs [--out-dir <path>] [--json]');
    return;
  }
  const out = resolve(values['out-dir'] ?? join(root, 'runs/phase4-final-20261126'));
  const report = await benchmark(out);
  const json = JSON.stringify(report, null, 2) + '\n';
  await writeFile(join(out, 'mcp-surface-benchmark.json'), json);
  await writeFile(join(out, 'mcp-surface-benchmark.md'), markdown(report));
  process.stdout.write(values.json ? json : 'Measured ' + report.total_tool_count + ' tools in ' + out + '\n');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
}
