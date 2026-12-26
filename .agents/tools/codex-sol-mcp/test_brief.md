# Neon → GPT-6.2-Sol 端到端无损沟通验收工单

- 验收暗号：`NEON_TO_SOL_LOSSLESS_9472`
- 通信模式：MCP `codex_sol_run` (`brief_file` + `stdin`) → `codex_sol_reply` (`thread_id`)
- 任务要求：
  1. 本轮只需确认已完整收到上述验收暗号，并用一行 JSON 回复：`{"ack": true, "token": "<暗号>", "note": "turn1_ok"}`。
  2. 请在当前会话记忆中保留该暗号，下一轮续聊将直接要求你复述。
