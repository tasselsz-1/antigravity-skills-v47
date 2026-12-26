import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

import {
  BridgeError,
  DEFAULT_MODEL,
  DEFAULT_REASONING_EFFORT,
  DEFAULT_SANDBOX,
  cancelJob,
  doctor,
  getJobStatus,
  replyCodex,
  runCodex,
} from './core.mjs';

const SERVER_NAME = 'codex-sol-bridge';
const SERVER_VERSION = '1.0.0';
const DEFAULT_PROTOCOL_VERSION = '2025-06-18';

export const TOOLS = Object.freeze([
  {
    name: 'codex_sol_doctor',
    description: '只读诊断本机桌面端最新版 OpenAI Codex CLI（优先 0.171+ 原生支持 gpt-6.2-sol 元数据）、配置文件与当前运行中任务（不消耗额度）。',
    inputSchema: {
      type: 'object',
      properties: {},
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
    },
  },
  {
    name: 'codex_sol_run',
    description: '派发全新任务给本机 Codex（默认 gpt-6.2-sol + high 推理），经 stdin 字节级无损传入 prompt 或 brief_file，支持原图挂载、JSON Schema 契约输出、同步等待或后台异步返回 job_id 与可续聊 thread_id。',
    inputSchema: {
      type: 'object',
      properties: {
        prompt: {
          type: 'string',
          description: '派单指令正文（UTF-8 无损传入 stdin）；若提供 brief_file 则与 brief_file 合并。',
        },
        brief_file: {
          type: 'string',
          description: '可选：磁盘上已落盘的任务规格/工单绝对路径（推荐长任务使用，零二手转述失真）。',
        },
        cwd: {
          type: 'string',
          description: 'Codex 工作根目录绝对路径；省略时默认走独立 gpt 分支代码树 <WORKSPACE_ROOT>/release/code-trees/gpt（若显式传 cwd 则按 cwd 执行）。',
        },
        code_tree: {
          type: 'string',
          enum: ['gpt', 'agy'],
          description: '可选：快捷选择代码树分支（gpt = <WORKSPACE_ROOT>/release/code-trees/gpt，推荐 Flow 生图/生视频与剧集执行；agy = <WORKSPACE_ROOT>，仅主仓源码开发重构）。',
        },
        add_dirs: {
          type: 'array',
          items: { type: 'string' },
          description: '可选：额外允许读写的目录绝对路径列表。',
        },
        sandbox: {
          type: 'string',
          enum: ['read-only', 'workspace-write', 'danger-full-access'],
          default: DEFAULT_SANDBOX,
          description: '沙箱写权限：默认 read-only（只读审阅/规划）；需让 GPT-6.2-Sol 直接改文件/跑测试时显式传 workspace-write。',
        },
        model: {
          type: 'string',
          default: DEFAULT_MODEL,
          description: '模型名，默认 gpt-6.2-sol。',
        },
        reasoning_effort: {
          type: 'string',
          enum: ['low', 'medium', 'high', 'xhigh'],
          default: DEFAULT_REASONING_EFFORT,
          description: '推理强度，默认 high。',
        },
        images: {
          type: 'array',
          items: { type: 'string' },
          description: '可选：挂载给 GPT-6.2-Sol 直接查看的本地图片绝对路径数组（走原生 -i）。',
        },
        output_schema_file: {
          type: 'string',
          description: '可选：JSON Schema 文件绝对路径，强制 GPT-6.2-Sol 最终回复严格符合该结构。',
        },
        wait_ms: {
          type: 'integer',
          minimum: 0,
          maximum: 540000,
          default: 180000,
          description: '同步等待毫秒数（默认 180000；传 0 立即后台异步返回 job_id；超等待时间不会杀进程，仅返回 running 状态供 codex_sol_job_status 续接）。',
        },
        ephemeral: {
          type: 'boolean',
          default: false,
          description: '是否不落盘 Codex 会话历史；默认 false 以便后续用 codex_sol_reply 原线程续聊。',
        },
        skip_git_repo_check: {
          type: 'boolean',
          default: true,
          description: '允许在非 Git 目录运行，默认 true。',
        },
        config_overrides: {
          type: 'array',
          items: { type: 'string' },
          description: '可选：额外传给 codex -c 的 TOML 键值覆盖项数组。',
        },
        max_return_chars: {
          type: 'integer',
          minimum: 1000,
          maximum: 100000,
          default: 24000,
          description: '回执中 final_message 最大内联字符数（超长截断但磁盘 last_message.txt 始终保存 100% 原文）。',
        },
      },
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: false,
      destructiveHint: false,
      idempotentHint: false,
    },
  },
  {
    name: 'codex_sol_reply',
    description: '基于已有 thread_id 原线程继续向 GPT-6.2-Sol 追问、评审返工或推进下一微批（底层调用 codex exec resume，完整保留上下文与 prompt cache）。',
    inputSchema: {
      type: 'object',
      properties: {
        thread_id: {
          type: 'string',
          description: '上一轮 codex_sol_run / codex_sol_reply 返回的 thread_id。',
        },
        prompt: {
          type: 'string',
          description: '追问/修订指令正文（经 stdin 无损传入）。',
        },
        brief_file: {
          type: 'string',
          description: '可选：补充工单/差异说明文件绝对路径。',
        },
        cwd: {
          type: 'string',
          description: '工作目录绝对路径（建议与首轮保持一致；省略时默认走独立 gpt 分支代码树）。',
        },
        code_tree: {
          type: 'string',
          enum: ['gpt', 'agy'],
          description: '可选：快捷选择代码树分支（gpt / agy）。',
        },
        sandbox: {
          type: 'string',
          enum: ['read-only', 'workspace-write', 'danger-full-access'],
          description: '可选：如需在续聊中调整沙箱权限，通过 -c sandbox_mode 覆盖。',
        },
        model: {
          type: 'string',
          default: DEFAULT_MODEL,
          description: '模型名，默认 gpt-6.2-sol。',
        },
        reasoning_effort: {
          type: 'string',
          enum: ['low', 'medium', 'high', 'xhigh'],
          default: DEFAULT_REASONING_EFFORT,
          description: '推理强度，默认 high。',
        },
        images: {
          type: 'array',
          items: { type: 'string' },
          description: '可选：续聊时新挂载的本地图片绝对路径数组。',
        },
        output_schema_file: {
          type: 'string',
          description: '可选：强制本轮最终回复符合的 JSON Schema 文件路径。',
        },
        wait_ms: {
          type: 'integer',
          minimum: 0,
          maximum: 540000,
          default: 180000,
          description: '同步等待毫秒数，超时转后台续跑不杀进程。',
        },
        skip_git_repo_check: {
          type: 'boolean',
          default: true,
        },
        config_overrides: {
          type: 'array',
          items: { type: 'string' },
        },
        max_return_chars: {
          type: 'integer',
          minimum: 1000,
          maximum: 100000,
          default: 24000,
        },
      },
      required: ['thread_id'],
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: false,
      destructiveHint: false,
      idempotentHint: false,
    },
  },
  {
    name: 'codex_sol_job_status',
    description: '查询后台运行中的 job_id 实时进度或阻塞等待其完成并返回结构化回执；不传 job_id 则列出当前活跃任务。',
    inputSchema: {
      type: 'object',
      properties: {
        job_id: {
          type: 'string',
          description: '任务 ID；省略则列出当前内存中的任务摘要。',
        },
        wait_ms: {
          type: 'integer',
          minimum: 0,
          maximum: 540000,
          default: 30000,
          description: '若任务仍在运行，最多再等待的毫秒数（传 0 立即返回当前进度）。',
        },
      },
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: true,
    },
  },
  {
    name: 'codex_sol_job_cancel',
    description: '强制中止仍在后台运行的 job_id（含子进程树清理）并刷新落盘回执。',
    inputSchema: {
      type: 'object',
      properties: {
        job_id: {
          type: 'string',
          description: '要取消的运行中 job_id。',
        },
      },
      required: ['job_id'],
      additionalProperties: false,
    },
    annotations: {
      readOnlyHint: false,
      destructiveHint: true,
      idempotentHint: true,
    },
  },
]);

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(value, key) {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function toolResult(payload) {
  return {
    content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }],
    structuredContent: payload,
    isError: false,
  };
}

function toolError(error) {
  const code = error instanceof BridgeError ? error.code : 'INTERNAL_ERROR';
  const payload = {
    ok: false,
    error: {
      code,
      message: error && error.message ? error.message : String(error),
    },
  };
  if (error && error.details !== undefined) payload.error.details = error.details;
  return {
    content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }],
    structuredContent: payload,
    isError: true,
  };
}

export async function callTool(name, args) {
  const input = isObject(args) ? args : {};
  switch (name) {
    case 'codex_sol_doctor':
      return doctor();
    case 'codex_sol_run':
      return await runCodex(input);
    case 'codex_sol_reply':
      return await replyCodex(input);
    case 'codex_sol_job_status':
      return await getJobStatus(input);
    case 'codex_sol_job_cancel':
      return cancelJob(input);
    default:
      throw new BridgeError(`未知工具: ${name}`, 'UNKNOWN_TOOL');
  }
}

function rpcError(id, code, message, data = undefined) {
  const error = { code, message };
  if (data !== undefined) error.data = data;
  return { jsonrpc: '2.0', id, error };
}

export async function handleJsonRpc(message) {
  if (Array.isArray(message)) {
    return rpcError(null, -32600, 'Invalid Request: batch 不受支持');
  }
  if (!isObject(message)) {
    return rpcError(null, -32600, 'Invalid Request');
  }

  const hasId = hasOwn(message, 'id');
  if (!hasId) return null;

  const id = message.id;
  if (message.jsonrpc !== '2.0' || typeof message.method !== 'string') {
    return rpcError(id, -32600, 'Invalid Request');
  }

  try {
    switch (message.method) {
      case 'initialize': {
        const params = isObject(message.params) ? message.params : {};
        const requested = typeof params.protocolVersion === 'string' && params.protocolVersion.length > 0
          ? params.protocolVersion
          : DEFAULT_PROTOCOL_VERSION;
        return {
          jsonrpc: '2.0',
          id,
          result: {
            protocolVersion: requested,
            capabilities: {
              tools: { listChanged: false },
            },
            serverInfo: {
              name: SERVER_NAME,
              version: SERVER_VERSION,
            },
            instructions: '本 MCP 用于让 Antigravity (Gemini 4 Neon) 直接调度本机桌面端最新版 Codex CLI (默认 gpt-6.2-sol)，支持 brief_file 无损工单注入、原生多轮 thread_id 续聊、结构化 JSON 回执与后台防超时。',
          },
        };
      }
      case 'ping':
        return { jsonrpc: '2.0', id, result: {} };
      case 'tools/list':
        return { jsonrpc: '2.0', id, result: { tools: TOOLS } };
      case 'tools/call': {
        const params = isObject(message.params) ? message.params : {};
        if (typeof params.name !== 'string') {
          return { jsonrpc: '2.0', id, result: toolError(new BridgeError('tools/call 缺少 name', 'INVALID_PARAMS')) };
        }
        try {
          const payload = await callTool(params.name, params.arguments);
          return { jsonrpc: '2.0', id, result: toolResult(payload) };
        } catch (error) {
          return { jsonrpc: '2.0', id, result: toolError(error) };
        }
      }
      default:
        return rpcError(id, -32601, `Method not found: ${message.method}`);
    }
  } catch (error) {
    return rpcError(id, -32603, 'Internal error', error && error.message ? error.message : String(error));
  }
}

export function startServer() {
  const rl = readline.createInterface({
    input: process.stdin,
    output: undefined,
    terminal: false,
    crlfDelay: Infinity,
  });

  let writeChain = Promise.resolve();
  const writeMessage = (message) => {
    const line = `${JSON.stringify(message)}\n`;
    writeChain = writeChain.then(() => new Promise((resolve) => {
      process.stdout.write(line, () => resolve());
    }));
    return writeChain;
  };

  rl.on('line', (line) => {
    if (line.trim() === '') return;
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      void writeMessage(rpcError(null, -32700, 'Parse error'));
      return;
    }
    Promise.resolve(handleJsonRpc(message))
      .then((response) => {
        if (response !== null) return writeMessage(response);
        return undefined;
      })
      .catch((error) => {
        process.stderr.write(`[${SERVER_NAME}] ${error && error.stack ? error.stack : error}\n`);
      });
  });
}

const entryPath = process.argv[1] ? path.resolve(process.argv[1]).toLowerCase() : '';
const modulePath = fileURLToPath(import.meta.url).toLowerCase();
if (entryPath === modulePath) {
  startServer();
}
