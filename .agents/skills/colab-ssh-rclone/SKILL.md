---
name: colab-ssh-rclone
description: "Colab云端算力(google-colab-cli)与rclone直连Google Drive素材及强释卡规范。触发：「用Colab」「SSH连Colab」「跑云端算力」「Colab直连G盘」「colab-ssh-rclone」。"
---

# Colab CLI + SSH + rclone 直连算力操作规范（常驻 Skill）

## 1. 核心定位与优先级（零 SSH 优先 + G 盘内网直传 + SSH 回退）

- **默认首选通道（零 SSH · `colab-av` Jupyter REST/WSS）**：凡需调用 Google Colab 云端算力、执行远程脚本/命令或传输中小文件，**优先使用本机已安装的 `colab-av` 零 SSH 引擎**（`%USERPROFILE%\.local\bin\colab-av.exe`，源码 [`<PROJECTS_ROOT>\tools\colab-av-pipeline`](file:///<PROJECTS_ROOT>/tools/colab-av-pipeline)）：直接复用本机 `google-colab-cli` Windows 凭据库 OAuth，经 Colab 官方代理 Jupyter REST/WSS 执行（**零 SSH、无需 `colab_ed25519` 私钥、免 SSH 并发 429 限流**），支持 16MB 分片上传、HTTP 206 Range 断点续传、代理 Token 自动刷新与断线自动重连（最多 8 次）。
- **大文件/大权重数据流原则**：超大数据/10GB+ 模型权重（如 MiniMax-H3 / TTS 权重）继续通过 **`rclone` 在 Google 内网直连 `gdrive:` ↔ Colab `/content/` 本地高速盘**，算完回写 `gdrive:`（本地 `<GDRIVE_ROOT>` 自动同步可见），避免绕行本地宽带，也避免 `colab drivemount` 每台新 VM 弹窗授权与 FUSE 缓存丢盘风险。
- **降级回退通道（传统 SSH）**：仅当 `colab-av` 或 Jupyter 代理出现异常时，回退本机 `colab` CLI + `colab ssh -i colab_ed25519`；均替代不稳定的 `colab_mcp`。

## 2. 本机已固化资产（仅记路径，严禁打印或泄露密钥原文）

| 组件 | 本机路径 / 说明 |
| :--- | :--- |
| **`colab-av`（零 SSH 首选）** | `%USERPROFILE%\.local\bin\colab-av.exe`（复用 `google-colab-cli` keyring OAuth；提供 `doctor / sessions / start / upload / download / exec / stop` 及 `separate / transcribe / mix`） |
| `colab` CLI（控制面/回退） | `%USERPROFILE%\.local\bin\colab.exe`（`google-colab-cli`，OAuth2 Refresh Token 已持久化至 Windows 系统凭据库，永久免登） |
| `colab ssh` 专用密钥（仅回退） | `%USERPROFILE%\.config\colab-cli\colab_ed25519`（Ed25519；仅在 `-Transport ssh` 回退时使用，每次 `colab ssh` 必须显式传 `-i`） |
| `rclone` | `%USERPROFILE%\.local\bin\rclone.exe` |
| `rclone` 配置 | `%USERPROFILE%\AppData\Roaming\rclone\rclone.conf`（remote 名 `gdrive:`，已绑定用户专属生产态 Google Cloud OAuth `client_id`，零警告、永久自动续期） |
| 本地云盘映射 | `<GDRIVE_ROOT>`（Google Drive for Desktop；对应 `gdrive:` 根目录，如 `pilot_24fps`、`原视频`、`小样`、`项目-示例剧集`） |
| 网络代理 | 本机开启 TUN 模式时直通，**无需**设置代理环境变量；若未开 TUN 仅开系统代理（如 `127.0.0.1:<PROXY_PORT>`），调用传统 `colab` CLI 前需设 `$env:HTTP_PROXY`/`HTTPS_PROXY` |

## 3. 绝对红线（计费、安全与非交互约束）

1. **默认优先 GPU 极速通道（用户已授权，省时降本）**：第一棒（`TransNetV2`+CFR+`faster-whisper`）默认 `--gpu T4`（`faster-whisper` 用 `device="cuda", compute_type="float16"`，保留 CPU `int8` 兜底）；配音（`VoxCPM 2` / `IndexTTS-2.5` / `Fish Audio S2 Pro`，选型与独立引擎见 [`voice-dubbing-studio`](../voice-dubbing-studio/SKILL.md)）与第四棒（`Real-ESRGAN` 缺口超分 / 按需纯音频换音色 VC，已永久停用 `LatentSync` 等对口型模型）默认 `--gpu L4`（按需 `--gpu A100` / `H200`）；`--tpu` / `--high-mem` 仅按需。注意未知 `--gpu` 值会静默回退到 `A100`，传参前必须核对拼写；遇错即停，严禁 `--force-local`/伪造校验。
2. **强制闭环关机（防孤儿实例烧额度）**：所有 Colab 作业必须包裹在 `try { ... } finally { ... }` 中；无论成功或报错，退出前必须：
   - 删掉远端临时凭据 `rm -f /tmp/rclone.conf`；
   - 执行 `colab stop -s <name>` 销毁实例；
   - 执行 `colab sessions` 与 `colab usage` 核验活跃实例归零（`Active assignments: 0`、`Usage rate: 0.00/hr`）。
3. **凭据零泄露红线**：严禁查看、打印、回显 `rclone.conf` 或 `colab_ed25519` 内容到终端输出、日志文件或聊天记录；严禁将其复制到任何工作区目录或 Git 仓库；上传进容器一律放 `/tmp/rclone.conf` 并立即 `chmod 600`。
4. **Agent 非交互禁令**：严禁 Agent 运行会阻塞在 TTY 的交互命令——禁止裸 `colab ssh`（无 `-- CMD`）、`colab repl`、`colab auth`、`colab drivemount`。Shell 一律用 `colab ssh -s <name> -i <key> -- '<cmd>'`，Python 一律用 `colab exec -s <name> -f <script.py>`。
5. **长任务防超时**：`colab exec` 默认 `--timeout 30.0`（30 秒无输出即超时失败）；模型推理/转码/下载等耗时任务务必显式传 `--timeout 0`（或在 `colab ssh -- '<cmd>'` 下运行并定期刷新日志）。
6. **必须显式命名会话**：`colab new` 务必传 `-s <有意义的会话名>`；若多代理并发跑多个 Colab 任务，用全局 `--config <独立临时json路径>` 隔离 `sessions.json` 状态文件。

## 4. 标准全自动直连作业模板（PowerShell）

### 4.1 零 SSH 首选模板（`colab-av` + `rclone` 内网直传，无需私钥）

```powershell
$ErrorActionPreference = "Stop"
$conf = "$env:APPDATA\rclone\rclone.conf"
$ep = $null

try {
  # 1) 零 SSH 启动运行时（P1 用 --gpu T4，P2-P4 用 --gpu L4/A100/G4/H100，CPU 仅兜底）
  $info = (colab-av --json start --gpu L4 --wait-seconds 60 | ConvertFrom-Json)
  $ep = $info.endpoint

  # 2) 零 SSH 16MB 分片上传 rclone 配置并初始化云端 rclone
  colab-av upload --endpoint $ep $conf /tmp/rclone.conf
  colab-av exec --endpoint $ep --cmd 'chmod 600 /tmp/rclone.conf && mkdir -p /content/work /content/out && (command -v rclone >/dev/null || (curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rc.zip && unzip -qjo /tmp/rc.zip "*/rclone" -d /usr/local/bin && chmod +x /usr/local/bin/rclone && rm -f /tmp/rc.zip))'

  # 3) Google 内网从 G 盘拉取大素材到容器本地 SSD
  colab-av exec --endpoint $ep --cmd 'rclone --config /tmp/rclone.conf copy "gdrive:原视频/目标文件.mp4" /content/work/ --transfers 4 --checkers 8'

  # 4) 零 SSH 执行本地 Python 脚本（敏感凭据用 --env 内存注入，绝不落盘）
  colab-av exec --endpoint $ep --script .\local_worker.py --env "HF_TOKEN=$env:HF_TOKEN" -- --input /content/work/目标文件.mp4

  # 5) 回传成品（大文件回写 G 盘；中小文件可直接 colab-av download HTTP 206 断点续传拉回本地）
  colab-av exec --endpoint $ep --cmd 'rclone --config /tmp/rclone.conf copy /content/out/ "gdrive:项目输出/目标目录/" --transfers 4 --checkers 8'
}
finally {
  # 6) 强制清理远端临时凭据并销毁实例、验证归零
  if ($ep) {
    try { colab-av exec --endpoint $ep --timeout 30 --cmd 'rm -f /tmp/rclone.conf' 2>$null } catch {}
    colab-av stop $ep
  }
  colab-av --json sessions
  colab-av --json doctor
}
```

> **一次性轻量音视频任务（免手写脚本）**：
> - 人声/伴奏分离（Demucs）：`colab-av --json separate "<音视频>" -o "<输出目录>" --gpu T4`（自动启动→分离→下载→释放归零）
> - 去噪 ASR 转写（Demucs + faster-whisper）：`colab-av --json transcribe "<音视频>" -o "<输出目录>" --separate-first --gpu T4`
> - 纯本地零 GPU 无损混音/封装：`colab-av --json mix --vocals "<干声.wav>" --bgm "<伴奏.wav>" --video "<视频.mp4>" -o "<成片.mp4>"`

### 4.2 降级回退模板（传统 `colab ssh -i colab_ed25519` + `rclone`）

```powershell
$ErrorActionPreference = "Stop"
$sess = "agy-job-01"
$key  = "$env:USERPROFILE\.config\colab-cli\colab_ed25519"
$conf = "$env:APPDATA\rclone\rclone.conf"

try {
  colab new -s $sess --gpu L4
  if ($LASTEXITCODE -ne 0) { throw "colab new failed" }

  colab upload -s $sess $conf /tmp/rclone.conf
  if ($LASTEXITCODE -ne 0) { throw "colab upload rclone.conf failed" }

  colab ssh -s $sess -i $key -- 'chmod 600 /tmp/rclone.conf && mkdir -p /content/work /content/out && (command -v rclone >/dev/null || (curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rc.zip && unzip -qjo /tmp/rc.zip "*/rclone" -d /usr/local/bin && chmod +x /usr/local/bin/rclone && rm -f /tmp/rc.zip))'
  if ($LASTEXITCODE -ne 0) { throw "remote bootstrap failed" }

  colab ssh -s $sess -i $key -- 'rclone --config /tmp/rclone.conf copy "gdrive:原视频/目标文件.mp4" /content/work/ --transfers 4 --checkers 8'
  if ($LASTEXITCODE -ne 0) { throw "rclone pull failed" }

  colab exec -s $sess --timeout 0 -f .\local_worker.py
  if ($LASTEXITCODE -ne 0) { throw "colab exec failed" }

  colab ssh -s $sess -i $key -- 'rclone --config /tmp/rclone.conf copy /content/out/ "gdrive:项目输出/目标目录/" --transfers 4 --checkers 8'
  if ($LASTEXITCODE -ne 0) { throw "rclone push failed" }
}
finally {
  try { colab ssh -s $sess -i $key -- 'rm -f /tmp/rclone.conf' 2>$null } catch {}
  colab stop -s $sess
  colab sessions
  colab usage
}
```

## 5. 常用命令速查与故障处理

- **状态与诊断**：
  - `colab whoami`：检查 OAuth2 登录态与到期时间
  - `colab sessions` / `colab status -s <name>` / `colab usage`：查看云端活跃实例、硬件型号、IDLE/BUSY 及计算单元余额
  - `colab log -s <name> -n 20`：排查失败任务事件日志；`colab log -s <name> -o out.ipynb` 可导出执行记录
  - `colab install -s <name> pkg1 pkg2`（或 `-r requirements.txt`）：在容器内优先通过 `uv` 极速装包
- **一次性轻量 Python 脚本（不涉及 G 盘素材）**：可用 `colab run --timeout 0 local_script.py [args...]`（自动 `new` → `exec` → `stop`，退出码直传；按环节加 `--gpu T4|L4`）。
- **常见异常恢复**：
  - **`colab ssh` 报 HTTP 429**：该 VM 的并发 SSH 连接数达上限，等待旧连接退出后重试；若仍受限，可临时回退 `colab exec -s <name>` 执行 Python `subprocess.run(...)`（严禁把不可信文本直接拼进 `!` 或 `%%bash`）。
  - **报 404 / 401 Session not found**：Colab 后端已回收实例，执行 `colab sessions` 清理陈旧本地记录后重新 `colab new`。
  - **内核卡死**：`colab restart-kernel -s <name>`（保留 VM 重置内核），仍无响应则直接 `colab stop` 重开。
  - **遇错即停**：云端任务或校验门禁返回非零退出码时，清理临时凭据并释放实例后立即如实上报失败原因，严禁私自改跑本地冒充云端通过。
