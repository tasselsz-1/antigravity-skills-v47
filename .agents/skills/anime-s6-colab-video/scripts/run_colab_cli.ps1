<#
.SYNOPSIS
  h3出片本机一键云端调度脚本（colab CLI + Detached 断线免疫模式 + rclone Google 内网直连）。

.NOTES
  1) 默认硬件：--gpu G4（96GB Blackwell，性价比最高且显存最稳）优先，自动与 H100（80GB）交替多轮重试（遇 503/超时自动冷却重试，绝不私自降级到 A100/L4/T4）
  2) 默认画质：-Profile h200-max -Resolution 768p（官方原生 MAX_PIXELS 1344×768 无损满血 BF16 · 20 步 + 禁用全局 SageAttention，出片后再单步超分 1K 1920×1080）
  3) 默认缓存：自动对接 Google Drive (gdrive:models/minimax_h3) 4 路并发多流极速拉取，零双份占盘。
  4) 断线免疫：远端 nohup setsid 后台独立运行 ComfyUI 与 MiniMax-H3，本地每 20 秒发 1 秒短连接拉增量日志（含实时采样步数进度），
     彻底免疫代理/WebSocket 长连接闪断，绝不中途误杀正在跑的 GPU 实例。
  5) 强制闭环关机：try/finally 必删 /tmp/rclone.conf /tmp/.hf_token，必跑 colab stop + colab sessions + colab usage 核验归零。

.EXAMPLE
  # 方式 1：直喂打包器 pack_direct_job.py 打包完成后直接上云（加 -SkipBuild 保留直喂任务单）
  .\run_colab_cli.ps1 -SeriesLocalDir "<WORKSPACE_ROOT>\h3_projects\my_ep01" -Episode "ep01" -SkipBuild

  # 方式 2：直接从 ai-anime-series 标准目录编译并上云（默认 G4 优先/H100 备选 + 768p 无损 h200-max 20 步）
  .\run_colab_cli.ps1 -SeriesLocalDir "<WORKSPACE_ROOT>\ai-anime-h3\template_kids_4grid" -Episode "ep01"
#>
param(
    [Parameter(Mandatory=$true)][string]$SeriesLocalDir,
    [string]$Episode = "ep01",
    [string]$DriveSeriesDir = "",
    [ValidateSet("H100", "G4", "A100")][string]$Gpu = "G4",
    [switch]$NoGpuFallback,
    [int]$AssignRounds = 4,
    [int]$AssignRetriesPerTry = 1,
    [int]$AssignCooldownSec = 15,
    [ValidateSet("h200-max", "bf16-raw", "h200-fast", "g4-balanced")][string]$Profile = "h200-max",
    [ValidateSet("1080p", "768p", "480p")][string]$Resolution = "768p",
    [ValidateSet("", "match", "max")][string]$RefSize = "",
    [switch]$Turbo,
    [int]$Seed = -1,
    [switch]$SkipBuild,
    [switch]$RebuildManifest,
    [switch]$UseCustomPrompt,
    [string]$DriveModelCache = "models/minimax_h3",
    [switch]$NoModelCache,
    [switch]$NoCachePush,
    [switch]$SkipExisting,
    [string]$OnlyParts = "",
    [switch]$SkipUpload,
    [switch]$ForceUpload,
    [switch]$RequireUploadReceipt,
    [string]$HfToken = $env:HF_TOKEN,
    [string]$SessionName = "agy-h3-chupian",
    [ValidateSet("zero-ssh", "ssh")][string]$Transport = "zero-ssh",
    [switch]$SkipReview
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SeriesLocalDir = (Resolve-Path $SeriesLocalDir).Path
$key  = "$env:USERPROFILE\.config\colab-cli\colab_ed25519"
$conf = "$env:APPDATA\rclone\rclone.conf"
$reviewScript = Join-Path $scriptDir "review_clip.py"
$s4Converter  = "<WORKSPACE_ROOT>\.agents\skills\anime-s4-jimeng-to-h3\scripts\jimeng_to_h3.py"
$s5Uploader   = "<WORKSPACE_ROOT>\.agents\skills\anime-s5-drive-upload\scripts\upload_to_gdrive.py"

if ($Transport -eq "zero-ssh") {
    if (-not (Get-Command colab-av -ErrorAction SilentlyContinue)) {
        throw "未找到零 SSH 引擎 colab-av（请检查安装，或传 -Transport ssh 回退传统 SSH 通道）"
    }
} else {
    if (-not (Test-Path $key)) { throw "缺少 Colab SSH 密钥: $key" }
}
if (-not (Test-Path $conf)) { throw "缺少 rclone 配置: $conf" }

function Invoke-RemoteSafe {
    param(
        [string]$Target,
        [string]$KeyPath,
        [string]$Cmd,
        [int]$TimeoutSec = 60
    )
    try {
        $psi = [System.Diagnostics.ProcessStartInfo]::new()
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = [System.Text.UTF8Encoding]::new($false)
        $psi.StandardErrorEncoding  = [System.Text.UTF8Encoding]::new($false)
        if ($Transport -eq "zero-ssh") {
            $exe = (Get-Command colab-av -ErrorAction Stop).Source
            $psi.FileName = $exe
            foreach ($a in @("exec", "--endpoint", $Target, "--timeout", "$TimeoutSec", "--cmd", $Cmd)) {
                [void]$psi.ArgumentList.Add($a)
            }
        } else {
            $exe = (Get-Command colab -ErrorAction Stop).Source
            $psi.FileName = $exe
            foreach ($a in @("ssh", "-s", $Target, "-i", $KeyPath, "--", $Cmd)) {
                [void]$psi.ArgumentList.Add($a)
            }
        }
        $proc = [System.Diagnostics.Process]::new()
        $proc.StartInfo = $psi
        [void]$proc.Start()
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $exited = $proc.WaitForExit(($TimeoutSec + 30) * 1000)
        if (-not $exited) {
            try { $proc.Kill($true) } catch {
                try { & taskkill /T /F /PID $proc.Id 2>$null | Out-Null } catch {}
            }
            return @{ Code = 124; Output = @("REMOTE_TIMEOUT after ${TimeoutSec}s (killed stuck process tree)") }
        }
        $proc.WaitForExit()
        $combined = @()
        $oText = $outTask.GetAwaiter().GetResult()
        $eText = $errTask.GetAwaiter().GetResult()
        if ($oText) { $combined += ($oText -split "`r?`n") }
        if ($eText) { $combined += ($eText -split "`r?`n") }
        return @{ Code = $proc.ExitCode; Output = @($combined) }
    } catch {
        return @{ Code = 1; Output = @($_.Exception.Message) }
    }
}

function Invoke-RemoteRetry {
    param(
        [string]$Target,
        [string]$KeyPath,
        [string]$Cmd,
        [int]$MaxTry = 4,
        [int]$TimeoutSec = 180
    )
    for ($i = 1; $i -le $MaxTry; $i++) {
        $res = Invoke-RemoteSafe -Target $Target -KeyPath $KeyPath -Cmd $Cmd -TimeoutSec $TimeoutSec
        if ($res.Code -eq 0) { return $res.Output }
        if ($i -lt $MaxTry) {
            Write-Host "⚠️ 远端短命令 ($Transport) 第 $i/$MaxTry 次波动 (rc=$($res.Code))，10 秒后重试..."
            Start-Sleep -Seconds 10
        } else {
            throw "远端命令 ($Transport) 多次重试后仍失败 (rc=$($res.Code)): $($res.Output -join '; ')"
        }
    }
}

function Invoke-RemoteUpload {
    param([string]$Target, [string]$LocalPath, [string]$RemotePath)
    if ($Transport -eq "zero-ssh") {
        & colab-av upload --endpoint $Target $LocalPath $RemotePath | Out-Null
    } else {
        & colab upload -s $Target $LocalPath $RemotePath
    }
    if ($LASTEXITCODE -ne 0) { throw "上传失败 ($Transport): $LocalPath -> $RemotePath" }
}

$explicitDriveDir = $DriveSeriesDir
if (-not $DriveSeriesDir) {
    $leaf = Split-Path -Leaf $SeriesLocalDir
    $DriveSeriesDir = "ai_anime/$leaf"
}

# 1) 默认严格消费第四步已校验的 manifest.json（仅显式传 -RebuildManifest 时才重跑第四步转换）
if ($RebuildManifest -and -not $SkipBuild) {
    if (-not (Test-Path $s4Converter)) { throw "未找到第四步转换脚本: $s4Converter" }
    $jobArgs = @($s4Converter, $SeriesLocalDir, $Episode, "--profile", $Profile, "--resolution", $Resolution, "--strict-gray")
    if ($RefSize) { $jobArgs += @("--ref-size", $RefSize) }
    if ($Turbo) { $jobArgs += "--turbo" }
    if ($Seed -ge 0) { $jobArgs += @("--seed", "$Seed") }
    if ($UseCustomPrompt) { $jobArgs += "--keep-custom" }
    python @jobArgs
    if ($LASTEXITCODE -ne 0) { throw "第四步 jimeng_to_h3.py 构建 manifest 失败" }
}

$manifestPath = Join-Path $SeriesLocalDir "$Episode\h3_jobs\manifest.json"
if (-not (Test-Path $manifestPath)) {
    throw "未找到第四步校验产物 manifest.json: $manifestPath（请先运行第四步 anime-s4-jimeng-to-h3 生成并硬校验任务单，或显式传 -RebuildManifest）"
}
$manifest = Get-Content $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$onlySet = @()
if ($OnlyParts) {
    $onlySet = @($OnlyParts.Split(",") | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" })
}
$selectedJobs = @($manifest.jobs | Where-Object { $onlySet.Count -eq 0 -or ($onlySet -contains $_.part) })
if ($selectedJobs.Count -eq 0) {
    throw "按 -OnlyParts '$OnlyParts' 未匹配到任何段落！可用段号: $(($manifest.jobs | ForEach-Object { $_.part }) -join ', ')"
}
foreach ($j in $selectedJobs) {
    if ($j.missing_files -and $j.missing_files.Count -gt 0) {
        throw "段 $($j.part) 缺少参考图/故事板素材，请先补齐再上云避免空烧 GPU: $($j.missing_files -join ', ')"
    }
    foreach ($ri in $j.ref_images) {
        $p = Join-Path $SeriesLocalDir ($ri.src_rel -replace '/', '\')
        if (-not (Test-Path $p)) { throw "本地缺少参考图 ($($ri.tag) $($ri.name)): $p" }
    }
    foreach ($ra in $j.ref_audios) {
        $p = Join-Path $SeriesLocalDir ($ra.src_rel -replace '/', '\')
        if (-not (Test-Path $p)) { throw "本地缺少参考音频 ($($ra.tag) $($ra.name)): $p" }
    }
}

$partSummary = if ($onlySet.Count -gt 0) { "筛选 $($selectedJobs.Count)/$($manifest.jobs.Count) 段 ($($onlySet -join ','))" } else { "共 $($manifest.jobs.Count) 段" }
Write-Host "📋 本次出片配置: Series=$SeriesLocalDir | Ep=$Episode | Gpu=$Gpu | Profile=$($manifest.profile_name) | $partSummary"
if (-not $HfToken) {
    Write-Host "ℹ️ 未设置 HF_TOKEN，将优先命中 Google Drive 缓存或匿名拉取公开仓库 Comfy-Org/MiniMax-H3。"
}

# 2) 对接第五步 Google Drive 网盘上传回执（指纹命中则免重复上传，过期/缺失则自动调用第五步脚本刷新）
if ($SkipUpload) {
    $receiptPath = Join-Path $SeriesLocalDir "$Episode\h3_jobs\upload_receipt.json"
    if (-not $explicitDriveDir -and (Test-Path $receiptPath)) {
        try {
            $recObj = Get-Content $receiptPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($recObj.drive_series_dir) { $DriveSeriesDir = $recObj.drive_series_dir }
        } catch {}
    }
    Write-Host "⏭️ 已传 -SkipUpload，跳过网盘上传直接消费云端目录: gdrive:$DriveSeriesDir"
} elseif (Test-Path $s5Uploader) {
    $receiptValid = $false
    if (-not $ForceUpload) {
        $chkArgs = @($s5Uploader, $SeriesLocalDir, $Episode, "--check-receipt", "--json")
        if ($OnlyParts) { $chkArgs += @("--only-parts", $OnlyParts) }
        if ($explicitDriveDir) { $chkArgs += @("--drive-dir", $explicitDriveDir) }
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $chkOut = & python @chkArgs 2>&1
            $chkRc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($chkRc -eq 0) {
            try {
                $chkObj = ($chkOut -join "`n") | ConvertFrom-Json
                if ($chkObj.valid -eq $true) {
                    if (-not $explicitDriveDir -and $chkObj.drive_series_dir) {
                        $DriveSeriesDir = $chkObj.drive_series_dir
                    }
                    $receiptValid = $true
                    Write-Host "✅ 已命中第五步网盘上传回执（指纹一致，免重复上传）: gdrive:$DriveSeriesDir"
                }
            } catch {}
        }
    }
    if (-not $receiptValid) {
        if ($RequireUploadReceipt) {
            throw "未命中有效的第五步上传回执（upload_receipt.json 缺失或本地素材已更新），且已开启 -RequireUploadReceipt，请先执行第五步 anime-s5-drive-upload！"
        }
        Write-Host "⬆️ 未命中有效上传回执（或传了 -ForceUpload），调用第五步 upload_to_gdrive.py 同步并核验到 gdrive:$DriveSeriesDir ..."
        $upArgs = @($s5Uploader, $SeriesLocalDir, $Episode, "--drive-dir", $DriveSeriesDir, "--skip-cache-check")
        if ($OnlyParts) { $upArgs += @("--only-parts", $OnlyParts) }
        python @upArgs
        if ($LASTEXITCODE -ne 0) { throw "第五步 upload_to_gdrive.py 推送或远端核验失败" }
    }
} else {
    Write-Host "⬆️ 同步素材与任务清单到 gdrive:$DriveSeriesDir ..."
    rclone copy $SeriesLocalDir "gdrive:$DriveSeriesDir" --transfers 4 --checkers 8 --exclude "clips/**" --exclude "review/**" --exclude "**/storyboards/_refs/**"
    if ($LASTEXITCODE -ne 0) { throw "本地 rclone 推送素材失败" }
}

$sess = "$SessionName-$(Get-Date -Format 'HHmmss')"
$remoteTarget = $sess
$created = $false
$assignedGpu = $Gpu
$gpuCandidates = @($Gpu)
if (-not $NoGpuFallback) {
    if ($Gpu -eq "H100") { $gpuCandidates = @("H100", "G4") }
    elseif ($Gpu -eq "G4") { $gpuCandidates = @("G4", "H100") }
}
if ($AssignRounds -lt 1) { $AssignRounds = 1 }
if ($AssignRetriesPerTry -lt 0) { $AssignRetriesPerTry = 0 }

try {
    Write-Host "🚀 启动 Colab GPU 实例 ($Transport + Detached 断线免疫 + 自动重复尝试模式): 候选卡池 [$($gpuCandidates -join ' -> ')]，最多 $AssignRounds 轮..."
    $prevAssignRetries = $env:COLAB_CLI_ASSIGN_RETRIES
    $prevAssignBackoff = $env:COLAB_CLI_RETRY_BACKOFF
    $env:COLAB_CLI_ASSIGN_RETRIES = "$AssignRetriesPerTry"
    $env:COLAB_CLI_RETRY_BACKOFF = "10"
    $lastAssignErr = ""
    try {
        for ($round = 1; $round -le $AssignRounds -and -not $created; $round++) {
            foreach ($candGpu in $gpuCandidates) {
                $trySess = "$SessionName-$($candGpu.ToLower())-$(Get-Date -Format 'HHmmss')"
                Write-Host "⏳ [第 $round/$AssignRounds 轮] 尝试申请 Colab --gpu $candGpu ($Transport)..."
                $prevEap = $ErrorActionPreference
                $ErrorActionPreference = "Continue"
                try {
                    if ($Transport -eq "zero-ssh") {
                        $newOut = & colab-av --json start --gpu $candGpu --wait-seconds 0 2>&1
                    } else {
                        $newOut = & colab new -s $trySess --gpu $candGpu 2>&1
                    }
                    $newRc = $LASTEXITCODE
                } finally {
                    $ErrorActionPreference = $prevEap
                }
                $outText = ($newOut | ForEach-Object { $_.ToString() }) -join "`n"
                if ($outText) { Write-Host $outText }

                if ($newRc -eq 0) {
                    if ($Transport -eq "zero-ssh") {
                        $startObj = $outText | ConvertFrom-Json
                        $remoteTarget = $startObj.endpoint
                        $sess = $remoteTarget
                    } else {
                        $sess = $trySess
                        $remoteTarget = $trySess
                    }
                    $assignedGpu = $candGpu
                    $created = $true
                    Write-Host "✅ 成功抢到 Colab $assignedGpu 实例 ($Transport): $remoteTarget"
                    break
                }

                $lastAssignErr = $outText
                # 非瞬时错误（无权限 400 / 会话超限 412 / 鉴权失效）立即停机，禁止盲目刷接口
                if ($outText -match '(?i)Backend rejected accelerator|precondition failed|too many active sessions|401|403|not authenticated|login|鉴权失败') {
                    throw "申请 Colab 实例遇到非瞬时硬错误，停止重试：$outText"
                }

                $isLast = ($round -eq $AssignRounds -and $candGpu -eq $gpuCandidates[-1])
                if (-not $isLast) {
                    Write-Host "⚠️ $candGpu 本次申请未成功（多为 503 30s 网关超时/池忙），冷却 $AssignCooldownSec 秒后自动继续下一轮尝试..."
                    Start-Sleep -Seconds $AssignCooldownSec
                }
            }
        }
    } finally {
        if ($null -eq $prevAssignRetries) { Remove-Item Env:\COLAB_CLI_ASSIGN_RETRIES -ErrorAction SilentlyContinue } else { $env:COLAB_CLI_ASSIGN_RETRIES = $prevAssignRetries }
        if ($null -eq $prevAssignBackoff) { Remove-Item Env:\COLAB_CLI_RETRY_BACKOFF -ErrorAction SilentlyContinue } else { $env:COLAB_CLI_RETRY_BACKOFF = $prevAssignBackoff }
    }
    if (-not $created) {
        throw "经过 $AssignRounds 轮重复尝试 [$($gpuCandidates -join '/')] 仍未申请到 Colab GPU（均为 503/超时），请通知用户改用 Colab 网页端 Notebook 启动。最后输出: $lastAssignErr"
    }

    # 上传 rclone 配置与云端 worker 脚本（绝不打印凭据内容）
    Invoke-RemoteUpload -Target $remoteTarget -LocalPath $conf -RemotePath /tmp/rclone.conf
    Invoke-RemoteUpload -Target $remoteTarget -LocalPath "$scriptDir\colab_h3_worker.py" -RemotePath /content/colab_h3_worker.py

    # 拼装 worker 参数 JSON + 远端包装器 + 探活器（彻底零引号嵌套与断线风险）
    $workerArgs = @("--series-dir", "/content/series", "--episode", $Episode, "--mode", "batch", "--rclone-config", "/tmp/rclone.conf", "--rclone-clips-dest", "gdrive:$DriveSeriesDir/$Episode/clips")
    if (-not $NoModelCache -and $DriveModelCache) {
        $workerArgs += @("--rclone-model-cache", "gdrive:$DriveModelCache")
        if ($NoCachePush) { $workerArgs += "--no-cache-push" }
    }
    if ($SkipExisting) { $workerArgs += "--skip-existing" }
    if ($OnlyParts) { $workerArgs += @("--only-parts", $OnlyParts) }

    $argsJson = ($workerArgs | ConvertTo-Json -Compress)
    $runnerPy = @'
import json, os, subprocess, sys
from pathlib import Path

args = json.loads(Path("/tmp/h3_args.json").read_text(encoding="utf-8"))
env = dict(os.environ)
env["PYTHONUNBUFFERED"] = "1"
tok_p = Path("/tmp/.hf_token")
rc = 1
try:
    if tok_p.exists():
        env["HF_TOKEN"] = tok_p.read_text(encoding="utf-8").strip()
    proc = subprocess.run([sys.executable, "/content/colab_h3_worker.py", *args], env=env)
    rc = proc.returncode
finally:
    if tok_p.exists():
        tok_p.unlink(missing_ok=True)
    Path("/tmp/h3_job.done").write_text(str(rc), encoding="utf-8")
sys.exit(rc)
'@
    $probePy = @'
import os, sys
from pathlib import Path

start_idx = int(sys.argv[1]) if len(sys.argv) > 1 else 0
log_p = Path("/tmp/h3_job.log")
done_p = Path("/tmp/h3_job.done")
pid_p = Path("/tmp/h3_job.pid")

lines = log_p.read_text(encoding="utf-8", errors="replace").splitlines() if log_p.exists() else []
done_rc = done_p.read_text(encoding="utf-8").strip() if done_p.exists() else ""
alive = 0
if pid_p.exists():
    try:
        os.kill(int(pid_p.read_text(encoding="utf-8").strip()), 0)
        alive = 1
    except Exception:
        alive = 0

print(f"__META__|{len(lines)}|{alive}|{done_rc}")
for line in lines[start_idx:]:
    print(line)
'@

    $spawnPy = @'
import subprocess, sys
from pathlib import Path

for p in ("/tmp/h3_job.log", "/tmp/h3_job.done", "/tmp/h3_job.pid"):
    Path(p).unlink(missing_ok=True)
log_f = open("/tmp/h3_job.log", "wb")
proc = subprocess.Popen(
    [sys.executable, "/tmp/h3_runner.py"],
    stdin=subprocess.DEVNULL,
    stdout=log_f,
    stderr=subprocess.STDOUT,
    start_new_session=True,
    close_fds=True,
)
Path("/tmp/h3_job.pid").write_text(str(proc.pid), encoding="utf-8")
print(f"SPAWNED_PID={proc.pid}")
'@

    $tmpDir = [System.IO.Path]::GetTempPath()
    $stamp = Get-Date -Format 'HHmmssfff'
    $argsFile   = Join-Path $tmpDir "h3_args_$stamp.json"
    $runnerFile = Join-Path $tmpDir "h3_runner_$stamp.py"
    $spawnFile  = Join-Path $tmpDir "h3_spawn_$stamp.py"
    $probeFile  = Join-Path $tmpDir "h3_probe_$stamp.py"
    $tokFile    = Join-Path $tmpDir "h3_tok_$stamp.tmp"
    try {
        [System.IO.File]::WriteAllText($argsFile,   $argsJson, [System.Text.UTF8Encoding]::new($false))
        [System.IO.File]::WriteAllText($runnerFile, ($runnerPy -replace "`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        [System.IO.File]::WriteAllText($spawnFile,  ($spawnPy  -replace "`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        [System.IO.File]::WriteAllText($probeFile,  ($probePy  -replace "`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $argsFile   -RemotePath /tmp/h3_args.json
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $runnerFile -RemotePath /tmp/h3_runner.py
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $spawnFile  -RemotePath /tmp/h3_spawn.py
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $probeFile  -RemotePath /tmp/h3_probe.py
        if ($HfToken) {
            [System.IO.File]::WriteAllText($tokFile, $HfToken.Trim(), [System.Text.UTF8Encoding]::new($false))
            Invoke-RemoteUpload -Target $remoteTarget -LocalPath $tokFile -RemotePath /tmp/.hf_token
        }
    } finally {
        Remove-Item $argsFile, $runnerFile, $spawnFile, $probeFile, $tokFile -Force -ErrorAction SilentlyContinue
    }

    # 容器初始化 rclone（约 2 秒）
    $bootstrap = 'chmod 600 /tmp/rclone.conf && ([ ! -f /tmp/.hf_token ] || chmod 600 /tmp/.hf_token) && mkdir -p /content/series && (command -v rclone >/dev/null || (curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rc.zip && unzip -qjo /tmp/rc.zip "*/rclone" -d /usr/local/bin && chmod +x /usr/local/bin/rclone && rm -f /tmp/rc.zip))'
    Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd $bootstrap | Out-Null

    # Google 内网拉取系列素材与任务清单
    $pullCmd = "rclone --config /tmp/rclone.conf copy `"gdrive:$DriveSeriesDir`" /content/series --transfers 4 --checkers 8"
    Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd $pullCmd | Out-Null

    # Python start_new_session 脱离会话后台启动（零竞态、1 秒返回）
    $pidOut = Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd "python3 /tmp/h3_spawn.py"
    Write-Host "🎬 Colab ($assignedGpu | $Transport) 后台生成已启动 ($($pidOut -join ' '))，开始每 20 秒断线免疫轮询日志..."

    $startIdx = 0
    $consecFail = 0
    $maxFail = 8
    while ($true) {
        Start-Sleep -Seconds 20
        $res = Invoke-RemoteSafe -Target $remoteTarget -KeyPath $key -Cmd "python3 /tmp/h3_probe.py $startIdx" -TimeoutSec 45
        if ($res.Code -ne 0) {
            $consecFail++
            Write-Host "⚠️ 短探活瞬时波动 ($consecFail/$maxFail)，云端 GPU 仍在正常运算，稍后自动重连..."
            if ($consecFail -ge $maxFail) {
                throw "连续 $maxFail 次探活失败，中止等待。"
            }
            continue
        }
        $consecFail = 0

        $lines = $res.Output
        $metaLine = $lines | Where-Object { $_ -like "__META__|*" } | Select-Object -First 1
        if (-not $metaLine) { continue }
        $parts = $metaLine.Split("|")
        $totalLines = [int]$parts[1]
        $alive = [int]$parts[2]
        $doneRc = $parts[3].Trim()

        $metaIdx = [Array]::IndexOf($lines, $metaLine)
        if ($metaIdx -ge 0 -and ($metaIdx + 1) -lt $lines.Count) {
            for ($k = $metaIdx + 1; $k -lt $lines.Count; $k++) {
                if ($lines[$k] -ne "") { Write-Host $lines[$k] }
            }
        }
        $startIdx = $totalLines

        if ($doneRc -ne "") {
            if ($doneRc -eq "0") {
                Write-Host "✅ 云端 MiniMax-H3 生成任务成功结束！"
                break
            } else {
                throw "云端 MiniMax-H3 生成失败，退出码: $doneRc"
            }
        }
        if ($alive -eq 0) {
            throw "云端后台生成进程异常退出且未写出完成标记，请检查上方日志！"
        }
    }

    # 3) 回传成品 clips 到 Google Drive，再同步到本地
    $pushOut = "rclone --config /tmp/rclone.conf copy `"/content/series/$Episode/clips`" `"gdrive:$DriveSeriesDir/$Episode/clips`" --transfers 4 --checkers 8"
    Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd $pushOut | Out-Null

    Write-Host "✅ 云端成品已回传 gdrive:$DriveSeriesDir/$Episode/clips，同步回本地..."
    rclone copy "gdrive:$DriveSeriesDir/$Episode/clips" (Join-Path $SeriesLocalDir "$Episode\clips") --transfers 4 --checkers 8
    if ($LASTEXITCODE -ne 0) { throw "本地同步回 clips 失败" }
}
finally {
    if ($created) {
        Invoke-RemoteSafe -Target $remoteTarget -KeyPath $key -Cmd 'rm -f /tmp/rclone.conf /tmp/.hf_token /tmp/h3_args.json /tmp/h3_runner.py /tmp/h3_spawn.py /tmp/h3_probe.py' -TimeoutSec 30 | Out-Null
        if ($Transport -eq "zero-ssh") {
            colab-av stop $remoteTarget
        } else {
            colab stop -s $remoteTarget
        }
    }
    if ($Transport -eq "zero-ssh") {
        colab-av --json sessions
        colab-av --json doctor
    } else {
        colab sessions
        colab usage
    }
}

# 4) 自动运行内置 review_clip.py 抽帧供独立 flash 子代理质检
if (-not $SkipReview -and (Test-Path $reviewScript)) {
    Write-Host "🔍 运行 review_clip.py 生成抽帧拼图..."
    python $reviewScript $SeriesLocalDir $Episode
}
