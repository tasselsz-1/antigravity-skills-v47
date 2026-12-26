import { spawn, spawnSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const DEFAULT_MODEL = 'gpt-6.2-sol';
export const DEFAULT_REASONING_EFFORT = 'high';
export const DEFAULT_SANDBOX = 'read-only';
export const DEFAULT_WAIT_MS = 180_000;
export const MAX_WAIT_MS = 540_000;
const _BRIDGE_DIR = path.dirname(fileURLToPath(import.meta.url));
const _WORKSPACE_ROOT = path.resolve(process.env.AGY_WORKSPACE_ROOT || path.resolve(_BRIDGE_DIR, '..', '..', '..'));
export const DEFAULT_RUNS_ROOT = path.resolve(_WORKSPACE_ROOT, '.agent-tasks', '_codex_sol_runs');
export const DEFAULT_AGY_CODE_TREE = _WORKSPACE_ROOT;
export const DEFAULT_GPT_CODE_TREE = path.resolve(_WORKSPACE_ROOT, 'release', 'code-trees', 'gpt');

function resolveCodeTreeCwd(rawCwd, rawCodeTree) {
  const ct = typeof rawCodeTree === 'string' ? rawCodeTree.trim().toLowerCase() : '';
  if (ct && !['gpt', 'agy'].includes(ct)) {
    throw new BridgeError(`不支持的 code_tree 分支: ${rawCodeTree}（仅支持 gpt / agy）`, 'INVALID_PARAMS');
  }
  let resolvedCwd;
  if (rawCwd) {
    resolvedCwd = validateDirExists(rawCwd, 'cwd');
  } else if (ct === 'agy') {
    resolvedCwd = validateDirExists(DEFAULT_AGY_CODE_TREE, 'code_tree:agy');
  } else if (ct === 'gpt') {
    resolvedCwd = validateDirExists(DEFAULT_GPT_CODE_TREE, 'code_tree:gpt');
  } else if (fs.existsSync(DEFAULT_GPT_CODE_TREE) && fs.statSync(DEFAULT_GPT_CODE_TREE).isDirectory()) {
    resolvedCwd = DEFAULT_GPT_CODE_TREE;
  } else {
    resolvedCwd = process.cwd();
  }
  const norm = path.resolve(resolvedCwd).toLowerCase();
  let detected = ct || 'custom';
  if (norm === DEFAULT_GPT_CODE_TREE.toLowerCase() || norm.startsWith(`${DEFAULT_GPT_CODE_TREE.toLowerCase()}${path.sep}`)) {
    detected = 'gpt';
  } else if (norm === DEFAULT_AGY_CODE_TREE.toLowerCase()) {
    detected = 'agy';
  }
  return { cwd: resolvedCwd, codeTree: detected };
}

export class BridgeError extends Error {
  constructor(message, code = 'BRIDGE_ERROR', details = undefined) {
    super(message);
    this.name = 'BridgeError';
    this.code = code;
    this.details = details;
  }
}

/** @type {Map<string, any>} */
const ACTIVE_JOBS = new Map();

function nowIso() {
  return new Date().toISOString();
}

function sha256Text(text) {
  return crypto.createHash('sha256').update(text, 'utf8').digest('hex');
}

function makeJobId(prefix = 'sol') {
  const stamp = new Date().toISOString().replace(/[-:.TZ]/g, '').slice(0, 14);
  const rand = crypto.randomBytes(3).toString('hex');
  return `${prefix}_${stamp}_${rand}`;
}

function parseVersionTuple(name) {
  const m = String(name).match(/OpenAI\.Codex_([0-9]+(?:\.[0-9]+)*)/i);
  if (!m) return [0];
  return m[1].split('.').map((n) => Number.parseInt(n, 10) || 0);
}

function compareTuplesDesc(a, b) {
  const len = Math.max(a.length, b.length);
  for (let i = 0; i < len; i += 1) {
    const av = a[i] ?? 0;
    const bv = b[i] ?? 0;
    if (av !== bv) return bv - av;
  }
  return 0;
}

function queryRegPackageRoot(fullKey) {
  const res = spawnSync('reg.exe', ['query', fullKey, '/v', 'PackageRootFolder'], {
    encoding: 'utf8',
    timeout: 4000,
    windowsHide: true,
  });
  if (res.status !== 0 || !res.stdout) return null;
  const match = res.stdout.match(/PackageRootFolder\s+REG_\w+\s+(.+)/i);
  return match ? match[1].trim() : null;
}

function findDesktopCodexCandidates() {
  const seen = new Map(); // packageName -> installDir

  // 1) 最快路径（~20ms）：查询 Windows AppModel Registry（绕开 WindowsApps 目录枚举权限限制）
  const regBase = 'HKCU\\Software\\Classes\\Local Settings\\Software\\Microsoft\\Windows\\CurrentVersion\\AppModel\\Repository\\Packages';
  const regRes = spawnSync('reg.exe', ['query', regBase, '/k', '/f', 'OpenAI.Codex_'], {
    encoding: 'utf8',
    timeout: 4000,
    windowsHide: true,
  });
  if (regRes.status === 0 && regRes.stdout) {
    const lines = regRes.stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    for (const line of lines) {
      const m = line.match(/\\(OpenAI\.Codex_[^\\]+)$/i);
      if (!m) continue;
      const pkgName = m[1];
      const rootFromReg = queryRegPackageRoot(line);
      const installDir = rootFromReg || path.join('C:\\Program Files\\WindowsApps', pkgName);
      seen.set(pkgName, installDir);
    }
  }

  // 2) 备选路径：PowerShell Get-AppxPackage（兼容自定义安装盘或特殊注册表视图）
  if (seen.size === 0) {
    const psRes = spawnSync(
      'powershell.exe',
      [
        '-NoProfile',
        '-NonInteractive',
        '-Command',
        "Get-AppxPackage -Name 'OpenAI.Codex' | ForEach-Object { \"$($_.PackageFullName)|$($_.InstallLocation)\" }",
      ],
      { encoding: 'utf8', timeout: 8000, windowsHide: true }
    );
    if (psRes.status === 0 && psRes.stdout) {
      for (const line of psRes.stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean)) {
        const [pkgName, installDir] = line.split('|');
        if (pkgName && installDir) seen.set(pkgName.trim(), installDir.trim());
      }
    }
  }

  // 3) 兜底路径：直接枚举 WindowsApps（仅高权限进程可用）
  if (seen.size === 0) {
    const windowsAppsDir = 'C:\\Program Files\\WindowsApps';
    try {
      const entries = fs.readdirSync(windowsAppsDir, { withFileTypes: true });
      for (const ent of entries) {
        if (ent.isDirectory() && /^OpenAI\.Codex_/i.test(ent.name)) {
          seen.set(ent.name, path.join(windowsAppsDir, ent.name));
        }
      }
    } catch {
      // WindowsApps 默认禁止普通用户枚举根目录，忽略
    }
  }

  return Array.from(seen.entries())
    .map(([pkgName, installDir]) => ({
      name: pkgName,
      tuple: parseVersionTuple(pkgName),
      exe: path.join(installDir, 'app', 'resources', 'codex.exe'),
    }))
    .filter((item) => fs.existsSync(item.exe))
    .sort((a, b) => compareTuplesDesc(a.tuple, b.tuple));
}

export function resolveCodexExe() {
  const envExe = process.env.CODEX_SOL_EXE;
  if (envExe && fs.existsSync(envExe)) {
    return { exe: envExe, source: 'env' };
  }

  const candidates = findDesktopCodexCandidates();
  if (candidates.length > 0) {
    return { exe: candidates[0].exe, source: 'desktop_appx', packageName: candidates[0].name };
  }

  const whereRes = spawnSync('where.exe', ['codex.exe', 'codex.cmd'], {
    encoding: 'utf8',
    timeout: 5000,
    windowsHide: true,
  });
  if (whereRes.status === 0 && whereRes.stdout) {
    const first = whereRes.stdout.split(/\r?\n/).map((s) => s.trim()).find(Boolean);
    if (first && fs.existsSync(first)) {
      return {
        exe: first,
        source: 'path_fallback',
        warning: '未找到桌面端 WindowsApps OpenAI.Codex，已回退到 PATH 版本；请确认版本支持 gpt-6.2-sol 元数据。',
      };
    }
  }

  throw new BridgeError('未能定位本机 codex.exe（桌面端 WindowsApps 与 PATH 均不可用）', 'CODEX_NOT_FOUND');
}

export function probeCodexVersion(exePath) {
  const isBatch = /\.(cmd|bat)$/i.test(exePath);
  const res = isBatch
    ? spawnSync('cmd.exe', ['/d', '/s', '/c', `"${exePath}" --version`], {
        encoding: 'utf8',
        timeout: 8000,
        windowsHide: true,
      })
    : spawnSync(exePath, ['--version'], {
        encoding: 'utf8',
        timeout: 8000,
        windowsHide: true,
      });
  const text = `${res.stdout || ''}\n${res.stderr || ''}`.trim();
  const match = text.match(/codex-cli\s+[^\r\n]+/i);
  return match ? match[0].trim() : text || `exit=${res.status}`;
}

export function doctor() {
  const resolved = resolveCodexExe();
  const version = probeCodexVersion(resolved.exe);
  const configPath = path.join(os.homedir(), '.codex', 'config.toml');
  const configExists = fs.existsSync(configPath);
  const activeJobs = Array.from(ACTIVE_JOBS.values())
    .filter((j) => j.status === 'running')
    .map((j) => ({
      job_id: j.job_id,
      mode: j.mode,
      model: j.model,
      thread_id: j.thread_id,
      started_at: j.started_at,
    }));

  return {
    ok: true,
    codex_exe: resolved.exe,
    codex_source: resolved.source,
    codex_package: resolved.packageName || null,
    codex_version: version,
    warning: resolved.warning || null,
    codex_config_path: configPath,
    codex_config_exists: configExists,
    default_model: DEFAULT_MODEL,
    default_reasoning_effort: DEFAULT_REASONING_EFFORT,
    default_sandbox: DEFAULT_SANDBOX,
    runs_root: DEFAULT_RUNS_ROOT,
    default_gpt_code_tree: DEFAULT_GPT_CODE_TREE,
    gpt_code_tree_exists: fs.existsSync(DEFAULT_GPT_CODE_TREE),
    node_version: process.version,
    active_jobs_count: activeJobs.length,
    active_jobs: activeJobs,
  };
}

function validateWaitMs(raw, fallback = DEFAULT_WAIT_MS) {
  if (raw === undefined || raw === null) return fallback;
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) {
    throw new BridgeError('wait_ms 必须为 >= 0 的数字', 'INVALID_PARAMS');
  }
  return Math.min(Math.floor(n), MAX_WAIT_MS);
}

function validateFileExists(filePath, label) {
  const abs = path.resolve(String(filePath));
  if (!fs.existsSync(abs)) {
    throw new BridgeError(`${label} 不存在: ${abs}`, 'FILE_NOT_FOUND');
  }
  const st = fs.statSync(abs);
  if (!st.isFile()) {
    throw new BridgeError(`${label} 不是普通文件: ${abs}`, 'INVALID_PARAMS');
  }
  return abs;
}

function validateDirExists(dirPath, label) {
  const abs = path.resolve(String(dirPath));
  if (!fs.existsSync(abs)) {
    throw new BridgeError(`${label} 不存在: ${abs}`, 'DIR_NOT_FOUND');
  }
  const st = fs.statSync(abs);
  if (!st.isDirectory()) {
    throw new BridgeError(`${label} 不是目录: ${abs}`, 'INVALID_PARAMS');
  }
  return abs;
}

function composePrompt(promptText, briefFile) {
  const parts = [];
  let briefMeta = null;

  if (briefFile) {
    const absBrief = validateFileExists(briefFile, 'brief_file');
    const content = fs.readFileSync(absBrief, 'utf8');
    briefMeta = {
      path: absBrief,
      bytes: Buffer.byteLength(content, 'utf8'),
      sha256: sha256Text(content),
    };
    parts.push(`[TASK BRIEF FILE: ${absBrief}]\n${content}`);
  }

  if (typeof promptText === 'string' && promptText.trim().length > 0) {
    parts.push(promptText);
  }

  if (parts.length === 0) {
    throw new BridgeError('prompt 与 brief_file 至少必须提供一个', 'INVALID_PARAMS');
  }

  return {
    fullPrompt: parts.join('\n\n---\n\n'),
    briefMeta,
  };
}

function parseEventLine(line, state) {
  let ev;
  try {
    ev = JSON.parse(line);
  } catch {
    return;
  }
  state.events_count += 1;
  state.last_event_type = ev.type || 'unknown';

  if (ev.type === 'thread.started' && ev.thread_id) {
    state.thread_id = ev.thread_id;
    return;
  }

  if (ev.type === 'turn.completed' && ev.usage) {
    state.usage = ev.usage;
    return;
  }

  if (ev.type === 'turn.failed' || ev.type === 'error') {
    const msg = ev.message || (ev.error && ev.error.message) || JSON.stringify(ev);
    state.errors.push(msg);
    return;
  }

  if (ev.type === 'item.completed' && ev.item) {
    const item = ev.item;
    if (item.type === 'agent_message' && typeof item.text === 'string') {
      state.agent_messages.push(item.text);
      state.last_event_summary = `agent_message (${item.text.length} chars)`;
      return;
    }
    if (item.type === 'error' && item.message) {
      state.warnings.push(item.message);
      return;
    }
    if (item.type === 'command_execution') {
      state.commands_executed.push({
        command: item.command || '',
        exit_code: item.exit_code ?? null,
        status: item.status || 'completed',
      });
      state.last_event_summary = `cmd: ${String(item.command || '').slice(0, 80)}`;
      return;
    }
    if (item.type === 'file_change') {
      const changes = Array.isArray(item.changes) ? item.changes : [];
      for (const ch of changes) {
        state.file_changes.push({
          path: ch.path || '',
          kind: ch.kind || 'update',
        });
      }
      state.last_event_summary = `file_change (${changes.length})`;
      return;
    }
    if (item.type === 'mcp_tool_call') {
      state.mcp_calls.push({
        server: item.server || '',
        tool: item.tool || '',
        status: item.status || '',
      });
      state.last_event_summary = `mcp: ${item.server}.${item.tool}`;
    }
  }
}

function buildReceipt(job, includeFullMessage = true) {
  const elapsedMs = (job.finished_at_ms || Date.now()) - job.started_at_ms;
  let finalMessage = '';
  if (job.status !== 'running') {
    if (fs.existsSync(job.paths.last_message_file)) {
      try {
        finalMessage = fs.readFileSync(job.paths.last_message_file, 'utf8');
      } catch {
        finalMessage = '';
      }
    }
    if (!finalMessage && job.state.agent_messages.length > 0) {
      finalMessage = job.state.agent_messages[job.state.agent_messages.length - 1];
    }
  }

  let parsedJson = null;
  if (job.has_output_schema && finalMessage) {
    try {
      parsedJson = JSON.parse(finalMessage);
    } catch {
      parsedJson = null;
    }
  }

  const maxChars = job.max_return_chars || 24_000;
  const truncated = includeFullMessage && finalMessage.length > maxChars;
  const returnedMessage = includeFullMessage
    ? (truncated ? `${finalMessage.slice(0, maxChars)}\n\n[...已截断，完整原文请读 last_message_file]` : finalMessage)
    : undefined;

  return {
    job_id: job.job_id,
    mode: job.mode,
    status: job.status,
    ok: job.status === 'completed' && job.exit_code === 0,
    thread_id: job.state.thread_id || job.requested_thread_id || null,
    model: job.model,
    reasoning_effort: job.reasoning_effort,
    sandbox: job.sandbox || null,
    cwd: job.cwd,
    code_tree: job.code_tree || null,
    codex_exe: job.codex_exe,
    codex_source: job.codex_source,
    started_at: job.started_at,
    finished_at: job.finished_at || null,
    elapsed_ms: elapsedMs,
    exit_code: job.exit_code,
    usage: job.state.usage,
    final_message: returnedMessage,
    final_message_chars: finalMessage.length,
    final_message_truncated: truncated,
    final_json: parsedJson,
    commands_executed: job.state.commands_executed,
    file_changes: job.state.file_changes,
    mcp_calls: job.state.mcp_calls,
    errors: job.state.errors,
    warnings: job.state.warnings,
    events_count: job.state.events_count,
    last_event_type: job.state.last_event_type,
    last_event_summary: job.state.last_event_summary,
    brief_file: job.brief_meta,
    paths: job.paths,
  };
}

function saveReceiptToDisk(job) {
  try {
    const receipt = buildReceipt(job, true);
    fs.writeFileSync(job.paths.receipt_file, JSON.stringify(receipt, null, 2), 'utf8');
  } catch {
    // Ignore disk write failure on shutdown
  }
}

function waitForJob(job, waitMs) {
  if (job.status !== 'running' || waitMs <= 0) {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    let done = false;
    const onFinish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      if (done) return;
      done = true;
      job.waiters.delete(onFinish);
      resolve();
    }, waitMs);
    job.waiters.add(onFinish);
  });
}

function launchCodexJob(options) {
  const resolved = resolveCodexExe();
  const mode = options.mode; // 'run' | 'reply'
  const model = options.model || DEFAULT_MODEL;
  const reasoningEffort = options.reasoning_effort || DEFAULT_REASONING_EFFORT;
  const { cwd, codeTree } = resolveCodeTreeCwd(options.cwd, options.code_tree);
  const skipGitRepoCheck = options.skip_git_repo_check !== false;
  const ephemeral = options.ephemeral === true;
  const waitMs = validateWaitMs(options.wait_ms, DEFAULT_WAIT_MS);
  const maxReturnChars = options.max_return_chars ? Math.max(1000, Math.min(Number(options.max_return_chars), 100_000)) : 24_000;

  const { fullPrompt, briefMeta } = composePrompt(options.prompt, options.brief_file);

  const images = [];
  if (Array.isArray(options.images)) {
    for (const img of options.images) {
      images.push(validateFileExists(img, 'image'));
    }
  }

  let outputSchemaFile = null;
  if (options.output_schema_file) {
    outputSchemaFile = validateFileExists(options.output_schema_file, 'output_schema_file');
  }

  const addDirs = [];
  if (Array.isArray(options.add_dirs)) {
    for (const dir of options.add_dirs) {
      addDirs.push(validateDirExists(dir, 'add_dir'));
    }
  }

  const jobId = makeJobId(mode === 'reply' ? 'sol_reply' : 'sol_run');
  const runsRoot = options.runs_root ? path.resolve(String(options.runs_root)) : DEFAULT_RUNS_ROOT;
  const jobDir = path.join(runsRoot, jobId);
  fs.mkdirSync(jobDir, { recursive: true });

  const paths = {
    job_dir: jobDir,
    request_file: path.join(jobDir, 'request.json'),
    prompt_file: path.join(jobDir, 'prompt.txt'),
    events_file: path.join(jobDir, 'events.jsonl'),
    stderr_file: path.join(jobDir, 'stderr.log'),
    last_message_file: path.join(jobDir, 'last_message.txt'),
    receipt_file: path.join(jobDir, 'receipt.json'),
  };

  fs.writeFileSync(paths.prompt_file, fullPrompt, 'utf8');

  const cliArgs = ['exec'];
  let sandbox = null;
  let requestedThreadId = null;

  if (mode === 'reply') {
    if (!options.thread_id || typeof options.thread_id !== 'string' || !options.thread_id.trim()) {
      throw new BridgeError('codex_sol_reply 必须提供非空 thread_id', 'INVALID_PARAMS');
    }
    requestedThreadId = options.thread_id.trim();
    cliArgs.push('resume');
  }

  cliArgs.push('-m', model);
  cliArgs.push('-c', `model_reasoning_effort="${reasoningEffort}"`);
  // 强制关闭反向 antigravity MCP，避免 Neon ↔ Codex 递归死循环
  cliArgs.push('-c', 'mcp_servers.antigravity.enabled=false');
  cliArgs.push('-c', 'suppress_unstable_features_warning=true');

  if (mode === 'run') {
    sandbox = options.sandbox || DEFAULT_SANDBOX;
    if (!['read-only', 'workspace-write', 'danger-full-access'].includes(sandbox)) {
      throw new BridgeError(`不支持的 sandbox 模式: ${sandbox}`, 'INVALID_PARAMS');
    }
    cliArgs.push('-s', sandbox);
    cliArgs.push('-C', cwd);
    for (const dir of addDirs) {
      cliArgs.push('--add-dir', dir);
    }
  } else if (options.sandbox) {
    sandbox = options.sandbox;
    if (!['read-only', 'workspace-write', 'danger-full-access'].includes(sandbox)) {
      throw new BridgeError(`不支持的 sandbox 模式: ${sandbox}`, 'INVALID_PARAMS');
    }
    cliArgs.push('-c', `sandbox_mode="${sandbox}"`);
  }

  if (Array.isArray(options.config_overrides)) {
    for (const ov of options.config_overrides) {
      if (typeof ov === 'string' && ov.includes('=')) {
        cliArgs.push('-c', ov);
      }
    }
  }

  for (const img of images) {
    cliArgs.push('-i', img);
  }

  if (outputSchemaFile) {
    cliArgs.push('--output-schema', outputSchemaFile);
  }
  if (skipGitRepoCheck) {
    cliArgs.push('--skip-git-repo-check');
  }
  if (ephemeral) {
    cliArgs.push('--ephemeral');
  }

  cliArgs.push('--json', '-o', paths.last_message_file);

  if (mode === 'reply') {
    cliArgs.push(requestedThreadId, '-');
  } else {
    cliArgs.push('-');
  }

  fs.writeFileSync(
    paths.request_file,
    JSON.stringify(
      {
        job_id: jobId,
        mode,
        codex_exe: resolved.exe,
        codex_source: resolved.source,
        model,
        reasoning_effort: reasoningEffort,
        sandbox,
        cwd,
        code_tree: codeTree,
        add_dirs: addDirs,
        images,
        output_schema_file: outputSchemaFile,
        requested_thread_id: requestedThreadId,
        brief_file: briefMeta,
        prompt_sha256: sha256Text(fullPrompt),
        prompt_chars: fullPrompt.length,
        cli_args: cliArgs,
        created_at: nowIso(),
      },
      null,
      2
    ),
    'utf8'
  );

  const eventsStream = fs.createWriteStream(paths.events_file, { flags: 'a', encoding: 'utf8' });
  const stderrStream = fs.createWriteStream(paths.stderr_file, { flags: 'a', encoding: 'utf8' });

  // Strip Antigravity's private H2 keepalive proxy (127.0.0.1:17899) and scoped CA bundle
  // so codex.exe and its child CLIs (gflow/colab/git) use Clash/system proxy cleanly.
  const childEnv = { ...process.env };
  for (const key of ['HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy']) {
    const val = childEnv[key];
    if (typeof val === 'string' && /(?:127\.0\.0\.1|localhost):17899(?:\/|$)/i.test(val)) {
      delete childEnv[key];
    }
  }
  for (const key of ['SSL_CERT_FILE', 'NODE_EXTRA_CA_CERTS', 'AGY_CA_CERT', 'AGY_LLM_GATEWAY_CA_CERT']) {
    const val = childEnv[key];
    if (typeof val === 'string' && /antigravity-proxy[\\/]+h2-keepalive/i.test(val)) {
      delete childEnv[key];
    }
  }

  const isBatch = /\.(cmd|bat)$/i.test(resolved.exe);
  const child = spawn(resolved.exe, cliArgs, {
    cwd,
    env: childEnv,
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
    shell: isBatch,
  });

  const job = {
    job_id: jobId,
    mode,
    status: 'running',
    codex_exe: resolved.exe,
    codex_source: resolved.source,
    model,
    reasoning_effort: reasoningEffort,
    sandbox,
    cwd,
    code_tree: codeTree,
    requested_thread_id: requestedThreadId,
    has_output_schema: Boolean(outputSchemaFile),
    brief_meta: briefMeta,
    max_return_chars: maxReturnChars,
    started_at: nowIso(),
    started_at_ms: Date.now(),
    finished_at: null,
    finished_at_ms: null,
    exit_code: null,
    pid: child.pid || null,
    child,
    paths,
    waiters: new Set(),
    state: {
      thread_id: requestedThreadId,
      usage: null,
      agent_messages: [],
      commands_executed: [],
      file_changes: [],
      mcp_calls: [],
      errors: [],
      warnings: resolved.warning ? [resolved.warning] : [],
      events_count: 0,
      last_event_type: null,
      last_event_summary: null,
    },
  };

  ACTIVE_JOBS.set(jobId, job);

  let stdoutBuf = '';
  child.stdout.on('data', (chunk) => {
    const text = chunk.toString('utf8');
    eventsStream.write(text);
    stdoutBuf += text;
    let idx;
    while ((idx = stdoutBuf.indexOf('\n')) !== -1) {
      const line = stdoutBuf.slice(0, idx).trim();
      stdoutBuf = stdoutBuf.slice(idx + 1);
      if (line) parseEventLine(line, job.state);
    }
  });

  child.stderr.on('data', (chunk) => {
    stderrStream.write(chunk.toString('utf8'));
  });

  const finalize = (status, exitCode) => {
    if (job.status !== 'running') return;
    if (stdoutBuf.trim()) {
      parseEventLine(stdoutBuf.trim(), job.state);
      stdoutBuf = '';
    }
    job.status = status;
    job.exit_code = exitCode;
    job.finished_at = nowIso();
    job.finished_at_ms = Date.now();
    eventsStream.end();
    stderrStream.end();
    saveReceiptToDisk(job);
    for (const cb of Array.from(job.waiters)) {
      job.waiters.delete(cb);
      cb();
    }
  };

  child.on('error', (err) => {
    job.state.errors.push(`spawn error: ${err.message}`);
    finalize('failed', -1);
  });

  child.on('close', (code) => {
    const finalStatus = job.status === 'cancelled'
      ? 'cancelled'
      : (code === 0 ? 'completed' : 'failed');
    finalize(finalStatus, code ?? -1);
  });

  // 字节级无损写入 UTF-8 prompt 并立即关闭 stdin，杜绝 codex exec 卡等 stdin EOF
  child.stdin.write(fullPrompt, 'utf8');
  child.stdin.end();

  saveReceiptToDisk(job);

  return waitForJob(job, waitMs).then(() => buildReceipt(job, true));
}

export async function runCodex(input) {
  return launchCodexJob({ ...input, mode: 'run' });
}

export async function replyCodex(input) {
  return launchCodexJob({ ...input, mode: 'reply' });
}

export async function getJobStatus(input = {}) {
  const jobId = input.job_id;
  if (!jobId) {
    const recent = [];
    for (const job of ACTIVE_JOBS.values()) {
      recent.push({
        job_id: job.job_id,
        mode: job.mode,
        status: job.status,
        thread_id: job.state.thread_id,
        model: job.model,
        started_at: job.started_at,
        elapsed_ms: (job.finished_at_ms || Date.now()) - job.started_at_ms,
      });
    }
    return {
      active_in_memory: recent.length,
      jobs: recent,
      runs_root: DEFAULT_RUNS_ROOT,
    };
  }

  const job = ACTIVE_JOBS.get(jobId);
  if (job) {
    const waitMs = validateWaitMs(input.wait_ms, 30_000);
    if (job.status === 'running' && waitMs > 0) {
      await waitForJob(job, waitMs);
    }
    return buildReceipt(job, true);
  }

  // 支持跨重启从磁盘读取历史 receipt.json
  const runsRoot = input.runs_root ? path.resolve(String(input.runs_root)) : DEFAULT_RUNS_ROOT;
  const receiptPath = path.join(runsRoot, String(jobId), 'receipt.json');
  if (fs.existsSync(receiptPath)) {
    return JSON.parse(fs.readFileSync(receiptPath, 'utf8'));
  }

  throw new BridgeError(`未找到 job_id: ${jobId}`, 'JOB_NOT_FOUND');
}

export function cancelJob(input = {}) {
  const jobId = input.job_id;
  if (!jobId) {
    throw new BridgeError('codex_sol_job_cancel 必须提供 job_id', 'INVALID_PARAMS');
  }
  const job = ACTIVE_JOBS.get(jobId);
  if (!job) {
    throw new BridgeError(`内存中不存在该任务（可能已完成或来自历史进程）: ${jobId}`, 'JOB_NOT_FOUND');
  }
  if (job.status !== 'running') {
    return {
      job_id: jobId,
      already_finished: true,
      status: job.status,
      thread_id: job.state.thread_id,
    };
  }

  job.status = 'cancelled';
  job.finished_at = nowIso();
  job.finished_at_ms = Date.now();

  if (job.pid) {
    try {
      spawnSync('taskkill.exe', ['/PID', String(job.pid), '/T', '/F'], {
        windowsHide: true,
        timeout: 5000,
      });
    } catch {
      try {
        job.child.kill('SIGTERM');
      } catch {
        // Ignore
      }
    }
  }

  saveReceiptToDisk(job);
  for (const cb of Array.from(job.waiters)) {
    job.waiters.delete(cb);
    cb();
  }

  return {
    job_id: jobId,
    cancelled: true,
    status: 'cancelled',
    thread_id: job.state.thread_id,
    paths: job.paths,
  };
}
