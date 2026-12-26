<#
.SYNOPSIS
  使用便宜的 Colab CPU 实例 + Detached 后台断线免疫模式，流式预热 MiniMax-H3 无损权重到 Google Drive。
.NOTES
  远端通过 Python start_new_session=True 独立运行，本地每 20 秒发 1 秒短连接拉取增量日志；
  任何情况下 try/finally 必删 /tmp/rclone.conf 并 colab stop 归零核验。
#>
param(
    [ValidateSet("h200-max", "h200-fast")][string]$Profile = "h200-max",
    [string]$RemoteRoot = "gdrive:models/minimax_h3",
    [string]$SessionName = "agy-h3-precache",
    [ValidateSet("zero-ssh", "ssh")][string]$Transport = "zero-ssh"
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $scriptDir "precache_models.py"
$key    = "$env:USERPROFILE\.config\colab-cli\colab_ed25519"
$conf   = "$env:APPDATA\rclone\rclone.conf"

if ($Transport -eq "zero-ssh") {
    if (-not (Get-Command colab-av -ErrorAction SilentlyContinue)) { throw "未找到零 SSH 引擎 colab-av（或传 -Transport ssh 回退）" }
} else {
    if (-not (Test-Path $key)) { throw "缺少 Colab SSH 密钥: $key" }
}
if (-not (Test-Path $conf)) { throw "缺少 rclone 配置: $conf" }

python -m py_compile $script
if ($LASTEXITCODE -ne 0) { throw "py_compile precache_models.py failed" }

function Invoke-RemoteSafe {
    param([string]$Target, [string]$KeyPath, [string]$Cmd, [int]$TimeoutSec = 60)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        if ($Transport -eq "zero-ssh") {
            $out = & colab-av exec --endpoint $Target --timeout $TimeoutSec --cmd $Cmd 2>&1
        } else {
            $out = & colab ssh -s $Target -i $KeyPath -- $Cmd 2>&1
        }
        $rc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
    return @{ Code = $rc; Output = @($out | ForEach-Object { $_.ToString() }) }
}

function Invoke-RemoteRetry {
    param([string]$Target, [string]$KeyPath, [string]$Cmd, [int]$MaxTry = 4)
    for ($i = 1; $i -le $MaxTry; $i++) {
        $res = Invoke-RemoteSafe -Target $Target -KeyPath $KeyPath -Cmd $Cmd
        if ($res.Code -eq 0) { return $res.Output }
        if ($i -lt $MaxTry) {
            Write-Host "⚠️ 远端短命令 ($Transport) 第 $i/$MaxTry 次波动，10 秒后重试..."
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

$sess = "$SessionName-$(Get-Date -Format 'HHmmss')"
$remoteTarget = $sess
$created = $false
try {
    Write-Host "🚀 启动 Colab CPU 预热实例 ($Transport + Detached 断线免疫模式): $sess ..."
    if ($Transport -eq "zero-ssh") {
        $startJson = (& colab-av --json start --gpu CPU --wait-seconds 60) -join "`n"
        if ($LASTEXITCODE -ne 0) { throw "colab-av start CPU failed" }
        $remoteTarget = ($startJson | ConvertFrom-Json).endpoint
    } else {
        colab new -s $sess
        if ($LASTEXITCODE -ne 0) { throw "colab new failed" }
        $remoteTarget = $sess
    }
    $created = $true

    Invoke-RemoteUpload -Target $remoteTarget -LocalPath $conf -RemotePath /tmp/rclone.conf
    Invoke-RemoteUpload -Target $remoteTarget -LocalPath $script -RemotePath /content/precache_models.py

    $spawnSrc = @'
import json, os, subprocess, sys
from pathlib import Path

for p in ("/tmp/h3_job.log", "/tmp/h3_job.done", "/tmp/h3_job.pid"):
    Path(p).unlink(missing_ok=True)

runner = """
import os, subprocess, sys
from pathlib import Path
env = dict(os.environ)
env["PYTHONUNBUFFERED"] = "1"
cmd = [sys.executable, "/content/precache_models.py", "--profile", sys.argv[1], "--remote-root", sys.argv[2], "--rclone-config", "/tmp/rclone.conf"]
rc = 1
try:
    rc = subprocess.run(cmd, env=env).returncode
finally:
    Path("/tmp/h3_job.done").write_text(str(rc), encoding="utf-8")
sys.exit(rc)
"""
Path("/tmp/h3_runner.py").write_text(runner, encoding="utf-8")
log_f = open("/tmp/h3_job.log", "wb")
proc = subprocess.Popen(
    [sys.executable, "/tmp/h3_runner.py", sys.argv[1], sys.argv[2]],
    stdin=subprocess.DEVNULL,
    stdout=log_f,
    stderr=subprocess.STDOUT,
    start_new_session=True,
    close_fds=True,
)
Path("/tmp/h3_job.pid").write_text(str(proc.pid), encoding="utf-8")
print(f"SPAWNED_PID={proc.pid}")
'@
    $probeSrc = @'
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
    $spawnFile = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "h3_spawn.py")
    $probeFile = [System.IO.Path]::Combine([System.IO.Path]::GetTempPath(), "h3_probe.py")
    try {
        [System.IO.File]::WriteAllText($spawnFile, ($spawnSrc -replace "`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        [System.IO.File]::WriteAllText($probeFile, ($probeSrc -replace "`r`n", "`n"), [System.Text.UTF8Encoding]::new($false))
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $spawnFile -RemotePath /tmp/h3_spawn.py
        Invoke-RemoteUpload -Target $remoteTarget -LocalPath $probeFile -RemotePath /tmp/h3_probe.py
    } finally {
        Remove-Item $spawnFile, $probeFile -Force -ErrorAction SilentlyContinue
    }

    $boot = 'chmod 600 /tmp/rclone.conf && (command -v rclone >/dev/null || (curl -fsSL https://downloads.rclone.org/rclone-current-linux-amd64.zip -o /tmp/rc.zip && unzip -qjo /tmp/rc.zip "*/rclone" -d /usr/local/bin && chmod +x /usr/local/bin/rclone && rm -f /tmp/rc.zip))'
    Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd $boot | Out-Null

    $pidOut = Invoke-RemoteRetry -Target $remoteTarget -KeyPath $key -Cmd "python3 /tmp/h3_spawn.py '$Profile' '$RemoteRoot'"
    Write-Host "✅ 远端后台任务已启动 ($Transport | $($pidOut -join ' '))，开始每 20 秒短连接拉取日志..."

    $startIdx = 0
    $consecFail = 0
    $maxFail = 8
    while ($true) {
        Start-Sleep -Seconds 20
        $res = Invoke-RemoteSafe -Target $remoteTarget -KeyPath $key -Cmd "python3 /tmp/h3_probe.py $startIdx" -TimeoutSec 45
        if ($res.Code -ne 0) {
            $consecFail++
            Write-Host "⚠️ 短探活瞬时波动 ($consecFail/$maxFail)，远端预热不受影响，稍后重连..."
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
                Write-Host "🎉 远端模型预热全部成功完成！"
                break
            } else {
                throw "远端 precache_models.py 失败，退出码: $doneRc"
            }
        }
        if ($alive -eq 0) {
            throw "远端后台进程异常消失且未写出完成标记，请检查上方日志！"
        }
    }
}
finally {
    if ($created) {
        Invoke-RemoteSafe -Target $remoteTarget -KeyPath $key -Cmd 'rm -f /tmp/rclone.conf /tmp/h3_spawn.py /tmp/h3_runner.py /tmp/h3_probe.py' -TimeoutSec 30 | Out-Null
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
