import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const _TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const _WORKSPACE_ROOT = path.resolve(_TEST_DIR, '..', '..', '..');
const NODE_EXE = process.execPath;
const SERVER_PATH = path.resolve(_TEST_DIR, 'server.mjs');
const BRIEF_PATH = path.resolve(_TEST_DIR, 'test_brief.md');
const EXPECTED_TOKEN = 'NEON_TO_SOL_LOSSLESS_9472';

const child = spawn(NODE_EXE, [SERVER_PATH], {
  cwd: _WORKSPACE_ROOT,
  stdio: ['pipe', 'pipe', 'pipe'],
  windowsHide: true,
});

let stderrBuf = '';
child.stderr.on('data', (chunk) => {
  stderrBuf += chunk.toString('utf8');
});

const rl = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
const pending = new Map();
let nextId = 1;

rl.on('line', (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let msg;
  try {
    msg = JSON.parse(trimmed);
  } catch (err) {
    console.error('NON-JSON STDOUT:', trimmed);
    return;
  }
  if (msg.id !== undefined && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) reject(new Error(`JSON-RPC error ${msg.error.code}: ${msg.error.message}`));
    else resolve(msg.result);
  }
});

function rpc(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`RPC timeout on ${method} (id=${id})`));
    }, 180_000);
    pending.set(id, {
      resolve: (val) => { clearTimeout(timer); resolve(val); },
      reject: (err) => { clearTimeout(timer); reject(err); },
    });
    child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`, 'utf8');
  });
}

function notify(method, params = {}) {
  child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', method, params })}\n`, 'utf8');
}

function assert(cond, msg) {
  if (!cond) throw new Error(`ASSERTION FAILED: ${msg}`);
}

async function main() {
  try {
    // 1. Handshake & tools/list
    const init = await rpc('initialize', {
      protocolVersion: '2025-06-18',
      capabilities: {},
      clientInfo: { name: 'e2e-verifier', version: '1.0.0' },
    });
    assert(init.serverInfo?.name === 'codex-sol-bridge', `unexpected serverInfo: ${JSON.stringify(init)}`);
    notify('notifications/initialized', {});

    const list = await rpc('tools/list', {});
    const toolNames = (list.tools || []).map((t) => t.name).sort();
    assert(
      JSON.stringify(toolNames) === JSON.stringify([
        'codex_sol_doctor',
        'codex_sol_job_cancel',
        'codex_sol_job_status',
        'codex_sol_reply',
        'codex_sol_run',
      ]),
      `unexpected tools: ${JSON.stringify(toolNames)}`
    );
    console.log('[PASS 1/5] MCP initialize & tools/list:', toolNames.join(', '));

    // 2. Doctor
    const docRes = await rpc('tools/call', { name: 'codex_sol_doctor', arguments: {} });
    assert(!docRes.isError, `doctor returned isError: ${JSON.stringify(docRes)}`);
    const doc = docRes.structuredContent;
    assert(doc.ok === true, 'doctor.ok !== true');
    assert(doc.codex_source === 'desktop_appx', `expected desktop_appx, got ${doc.codex_source} (${doc.codex_exe})`);
    assert(/0\.171/i.test(doc.codex_version), `unexpected codex_version: ${doc.codex_version}`);
    console.log('[PASS 2/5] codex_sol_doctor:', JSON.stringify({
      codex_source: doc.codex_source,
      codex_version: doc.codex_version,
      codex_package: doc.codex_package,
      default_model: doc.default_model,
    }));

    // 3. Turn 1: codex_sol_run with brief_file
    const t1Res = await rpc('tools/call', {
      name: 'codex_sol_run',
      arguments: {
        brief_file: BRIEF_PATH,
        prompt: '请严格按工单要求仅回复一行 JSON，不要调用任何工具，也不要附加额外说明。',
        cwd: _WORKSPACE_ROOT,
        model: 'gpt-6.2-sol',
        reasoning_effort: 'low',
        sandbox: 'read-only',
        ephemeral: false,
        wait_ms: 120_000,
      },
    });
    assert(!t1Res.isError, `turn1 returned isError: ${JSON.stringify(t1Res)}`);
    const t1 = t1Res.structuredContent;
    assert(t1.ok === true, `turn1 failed: ${JSON.stringify(t1)}`);
    assert(typeof t1.thread_id === 'string' && t1.thread_id.length > 8, `missing thread_id: ${t1.thread_id}`);
    assert(t1.brief_file?.sha256?.length === 64, `missing brief_file sha256: ${JSON.stringify(t1.brief_file)}`);
    assert(t1.final_message.includes(EXPECTED_TOKEN), `turn1 did not echo token: ${t1.final_message}`);
    assert(fs.existsSync(t1.paths.receipt_file) && fs.existsSync(t1.paths.last_message_file), 'turn1 artifacts missing');
    console.log('[PASS 3/5] codex_sol_run (Turn 1):', JSON.stringify({
      job_id: t1.job_id,
      thread_id: t1.thread_id,
      elapsed_ms: t1.elapsed_ms,
      usage: t1.usage,
      brief_sha256_prefix: t1.brief_file.sha256.slice(0, 12),
      final_message: t1.final_message.trim(),
    }));

    // 4. Turn 2: codex_sol_reply with thread_id (DO NOT resend token!)
    const t2Res = await rpc('tools/call', {
      name: 'codex_sol_reply',
      arguments: {
        thread_id: t1.thread_id,
        prompt: '不要读取任何文件，也不要运行任何命令。请直接凭上一轮对话记忆复述工单里的验收暗号，仅输出单行 JSON：{"recalled_token": "<暗号>", "turn": 2}',
        cwd: _WORKSPACE_ROOT,
        model: 'gpt-6.2-sol',
        reasoning_effort: 'low',
        wait_ms: 120_000,
      },
    });
    assert(!t2Res.isError, `turn2 returned isError: ${JSON.stringify(t2Res)}`);
    const t2 = t2Res.structuredContent;
    assert(t2.ok === true, `turn2 failed: ${JSON.stringify(t2)}`);
    assert(t2.thread_id === t1.thread_id, `thread_id mismatch: ${t2.thread_id} vs ${t1.thread_id}`);
    assert(t2.final_message.includes(EXPECTED_TOKEN), `turn2 failed to recall token: ${t2.final_message}`);
    assert(fs.existsSync(t2.paths.receipt_file) && fs.existsSync(t2.paths.last_message_file), 'turn2 artifacts missing');
    console.log('[PASS 4/5] codex_sol_reply (Turn 2 multi-turn continuity):', JSON.stringify({
      job_id: t2.job_id,
      thread_id: t2.thread_id,
      elapsed_ms: t2.elapsed_ms,
      usage: t2.usage,
      final_message: t2.final_message.trim(),
    }));

    // 5. Job status check
    const stRes = await rpc('tools/call', {
      name: 'codex_sol_job_status',
      arguments: { job_id: t2.job_id, wait_ms: 0 },
    });
    assert(!stRes.isError, `job_status returned isError: ${JSON.stringify(stRes)}`);
    const st = stRes.structuredContent;
    assert(st.ok === true && st.job_id === t2.job_id && st.thread_id === t1.thread_id, `job_status mismatch: ${JSON.stringify(st)}`);
    console.log('[PASS 5/5] codex_sol_job_status:', JSON.stringify({
      job_id: st.job_id,
      status: st.status,
      ok: st.ok,
    }));

    console.log('\nALL 5/5 E2E MCP VERIFICATION CHECKS PASSED!');
    if (stderrBuf.trim()) console.log('SERVER STDERR:', stderrBuf.trim());
  } finally {
    child.stdin.end();
    child.kill();
  }
}

main().catch((err) => {
  console.error('E2E FAILED:', err);
  if (stderrBuf.trim()) console.error('SERVER STDERR:', stderrBuf.trim());
  process.exit(1);
});
