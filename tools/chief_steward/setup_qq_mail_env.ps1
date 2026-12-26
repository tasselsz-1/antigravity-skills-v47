# Secure local setup for Chief Steward QQ Mail read-only IMAP watcher
# Credentials are written ONLY to Windows User Environment (HKCU\Environment)
# and NEVER saved to disk, git, or AI chat logs.

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  大管家 · QQ 邮箱只读 IMAP 安全绑定向导" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "安全承诺：" -ForegroundColor Green
Write-Host "  1. 仅使用 IMAP 只读模式 (INBOX readonly=True)，绝不删信/改状态/发信。"
Write-Host "  2. 授权码仅写入当前 Windows 用户环境变量，绝不写入项目文件或发给 AI。"
Write-Host "  3. 你随时可在 QQ 邮箱网页端『设置 -> 账号 -> POP3/IMAP服务』一键撤销授权码。"
Write-Host ""
Write-Host "获取 16 位授权码步骤：" -ForegroundColor Yellow
Write-Host "  登录 mail.qq.com -> 右上角「设置」 -> 「账号」 -> 往下翻到「POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV服务」"
Write-Host "  -> 开启「IMAP/SMTP服务」 -> 按提示短信验证生成 16 位授权码（不含空格）。"
Write-Host ""

$defaultMail = "user@example.com"
$inputMail = Read-Host "请输入 QQ 邮箱地址（直接回车默认 $defaultMail ）"
if ([string]::IsNullOrWhiteSpace($inputMail)) {
    $mailUser = $defaultMail
} else {
    $mailUser = $inputMail.Trim()
}

$secCode = Read-Host "请粘贴 16 位 QQ 邮箱 IMAP 授权码（输入时自动隐藏）" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secCode)
try {
    $plainCode = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}

$plainCode = ($plainCode -replace "\s+", "").Trim()
if ($plainCode.Length -lt 8) {
    Write-Host ""
    Write-Host "[已中止] 未输入有效授权码，未修改任何环境变量。" -ForegroundColor Red
    Read-Host "按回车键退出"
    exit 1
}

[Environment]::SetEnvironmentVariable("QQ_MAIL_USER", $mailUser, "User")
[Environment]::SetEnvironmentVariable("QQ_MAIL_IMAP_AUTH_CODE", $plainCode, "User")
$env:QQ_MAIL_USER = $mailUser
$env:QQ_MAIL_IMAP_AUTH_CODE = $plainCode

Write-Host ""
Write-Host "[OK] 已写入当前 Windows 用户环境变量。正在执行首次只读连通性测试..." -ForegroundColor Green
Write-Host ""

$scriptPath = Join-Path $PSScriptRoot "qq_mail_watcher.py"
python -B $scriptPath check
$exitCode = $LASTEXITCODE

Write-Host ""
if ($exitCode -eq 0) {
    Write-Host "[完成] 只读绑定成功！大管家常驻看板 (http://127.0.0.1:8765) 将自动读取最新邮件提醒。" -ForegroundColor Green
} else {
    Write-Host "[提示] 连通测试未通过，请确认使用的是 16 位 IMAP 授权码（不是 QQ 登录密码），且已开启 IMAP 服务。" -ForegroundColor Yellow
}
Write-Host ""
Read-Host "按回车键关闭窗口"
