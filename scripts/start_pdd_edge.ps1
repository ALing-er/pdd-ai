<#
.SYNOPSIS
  启动拼多多商家工作台专用 Edge（CDP 调试端口 + 独立用户目录）。

.DESCRIPTION
  - 使用独立 profile（默认 data/pdd/edge-profile），不影响日常 Edge；
  - 首次需要在该窗口扫码登录拼多多商家后台，之后复用登录态；
  - 关闭后台节流，避免窗口最小化后消息监听变慢；
  - CDP 只监听 127.0.0.1。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/start_pdd_edge.ps1

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/start_pdd_edge.ps1 -Port 9333
#>
[CmdletBinding()]
param(
    [int]$Port = 9222,
    [string]$ProfileDir = (Join-Path $PSScriptRoot "..\data\pdd\edge-profile"),
    [string]$Url = "https://mms.pinduoduo.com/chat-merchant/index.html"
)

$ErrorActionPreference = "Stop"
$ProfileDir = [System.IO.Path]::GetFullPath($ProfileDir)

function Test-Cdp {
    param([int]$P)
    try {
        return Invoke-RestMethod -Uri "http://127.0.0.1:$P/json/version" -TimeoutSec 2
    } catch {
        return $null
    }
}

$existing = Test-Cdp -P $Port
if ($existing) {
    Write-Host "CDP 端口 $Port 已就绪：$($existing.Browser)" -ForegroundColor Green
    Write-Host "请直接在已打开的专用 Edge 中操作；如未打开客服工作台，手动访问：$Url"
    exit 0
}

$edgeCandidates = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
)
$edge = $edgeCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $edge) {
    throw "未找到 msedge.exe。请安装 Edge，或在 .env 设置 PDD_EDGE_PATH 指向 msedge.exe。"
}

New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null

$arguments = @(
    "--remote-debugging-port=$Port",
    "--user-data-dir=`"$ProfileDir`"",
    "--remote-allow-origins=*",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=msEdgeFirstRunExperience,msImplicitSignin",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--start-maximized",
    $Url
)

Write-Host "启动专用 Edge：$edge" -ForegroundColor Cyan
Write-Host "  profile: $ProfileDir"
Write-Host "  CDP    : http://127.0.0.1:$Port"
Start-Process -FilePath $edge -ArgumentList $arguments

$version = $null
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 700
    $version = Test-Cdp -P $Port
    if ($version) { break }
}

if (-not $version) {
    Write-Warning "CDP 端口 $Port 未就绪。常见原因："
    Write-Warning "  1) 该 profile 已有 Edge 在运行（请先关闭那个窗口）；"
    Write-Warning "  2) 端口被其他程序占用，换一个 -Port；"
    Write-Warning "  3) 企业策略禁用了远程调试。"
    exit 1
}

Write-Host "CDP 已就绪：$($version.Browser)" -ForegroundColor Green
Write-Host ""
Write-Host "接下来：" -ForegroundColor Yellow
Write-Host "  1. 在弹出的 Edge 里扫码登录拼多多商家后台；"
Write-Host "  2. 进入「客服工作台」，保持窗口打开（可最小化）；"
Write-Host "  3. 运行探针校准选择器："
Write-Host "     .\.venv\Scripts\python.exe -m app.pdd.bridge probe --seconds 20 --reload"
Write-Host "  4. 再运行 watch 验证采集："
Write-Host "     .\.venv\Scripts\python.exe -m app.pdd.bridge watch"
