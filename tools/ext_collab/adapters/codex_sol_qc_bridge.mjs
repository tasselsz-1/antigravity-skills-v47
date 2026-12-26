import { runCodex, cancelJob, resolveCodexExe } from '../../../.agents/tools/codex-sol-mcp/core.mjs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

async function main() {
  let input = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) input += chunk;
  const options = JSON.parse(input);

  // The core launches .cmd/.bat via a shell. QC accepts uploaded filenames.
  if (/\.(bat|cmd)$/i.test(resolveCodexExe().exe)) {
    throw new Error('NATIVE_CODEX_REQUIRED');
  }
  const work = await mkdtemp(path.join(tmpdir(), 'p2-visual-qc-'));
  try {
    const receipt = await runCodex({
      ...options,
      cwd: work,
      runs_root: work,
      ephemeral: true,
      wait_ms: 540_000,
    });
    if (receipt.status === 'running') {
      cancelJob({job_id: receipt.job_id});
      throw new Error('QC_TIMEOUT');
    }
    if (!receipt.ok || !receipt.final_json) throw new Error('QC_INVALID_RECEIPT');
    process.stdout.write(JSON.stringify(receipt.final_json));
  } finally {
    await rm(work, {recursive: true, force: true, maxRetries: 3, retryDelay: 200});
  }
}

main().catch(error => {
  // Avoid forwarding prompts, receipts, environment data or child stderr to the UI.
  const known = ['NATIVE_CODEX_REQUIRED', 'QC_TIMEOUT', 'QC_INVALID_RECEIPT'];
  const code = known.includes(error.message) ? error.message : 'QC_BRIDGE_FAILED';
  process.stderr.write(code);
  process.exitCode = 1;
});
