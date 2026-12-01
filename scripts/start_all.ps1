<#
.SYNOPSIS
  一键启动拼多多智能客服全套服务：
  1. 启动本地 Copilot 后端（http://127.0.0.1:8000）
  2. 打开专用 Edge（拼多多商家客服登录/工作台页）
  3. 同时打开本地客服 Copilot 页面
  4. 启动拼多多自动回复桥接进程（实时打印日志，Ctrl+C 退出）

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1

.EXAMPLE
  # 半自动模式（只生成草稿，工作台人工点发送）
  powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1 -AutoSend:$false
#>
[CmdletBinding()]
param(
    [bool]$AutoSend = $true,
    [int]$WebPort = 8000,
    [int]$CdpPort = 9222,
    [switch]$ResetEdge
)

$ErrorActionPreference = "Stop"
$RootDir = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
Set-Location $RootDir

$Python = Join-Path $RootDir ".venv\Scripts\python.exe"
$Uvicorn = Join-Path $RootDir ".venv\Scripts\uvicorn.exe"
$EdgeScript = Join-Path $PSScriptRoot "start_pdd_edge.ps1"
$CopilotUrl = "http://127.0.0.1:$WebPort/"

if (-not (Test-Path $Python)) {
    throw "未找到虚拟环境 Python：$Python"
}

function Test-HttpOk {
    param([string]$Url)
    try {
        $resp = Invoke-WebRequest -Uri $Url -TimeoutSec 2 -UseBasicParsing
        return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 300)
    } catch {
        return $false
    }
}

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "  拼多多智能客服 Copilot · 一键启动" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

# 0. 可选清理残留的专用 Edge（避免旧隐藏窗口占着登录态）
if ($ResetEdge) {
    Write-Host "[0/4] 清理旧的专用 Edge 进程..." -ForegroundColor Yellow
    Get-CimInstance Win32_Process -Filter "Name = 'msedge.exe'" |
        Where-Object { $_.CommandLine -match 'edge-profile' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 1
}

# 1. 启动本地 Copilot 后端服务
Write-Host "[1/4] 检查本地 Copilot 后端 ($CopilotUrl)..." -ForegroundColor Cyan
$HealthUrl = "${CopilotUrl}api/health"
if (Test-HttpOk $HealthUrl) {
    Write-Host "  后端已在运行，跳过重复启动。" -ForegroundColor Green
} else {
    Write-Host "  正在新窗口启动 Uvicorn 后端..." -ForegroundColor Yellow
    $uvArgs = "app.main:app --host 127.0.0.1 --port $WebPort"
    Start-Process -FilePath $Uvicorn -ArgumentList $uvArgs -WorkingDirectory $RootDir -WindowStyle Minimized

    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-HttpOk $HealthUrl) {
            $ready = $true
            break
        }
    }
    if (-not $ready) {
        throw "Copilot 后端启动超时，请手动运行 $Uvicorn $uvArgs 查看报错。"
    }
    Write-Host "  Copilot 后端已就绪：$CopilotUrl" -ForegroundColor Green
}

# 2. 启动拼多多专用 Edge（登录页 / 商家客服工作台）
Write-Host "[2/4] 启动拼多多专用 Edge（CDP 端口 $CdpPort）..." -ForegroundColor Cyan
& $EdgeScript -Port $CdpPort

# 3. 以独立伴侣小窗（440x860，默认贴靠屏幕右侧）打开客服 Copilot 工作台页面
$CopilotCompanionUrl = "${CopilotUrl}?companion=1&tab=live"
Write-Host "[3/4] 以伴侣小窗模式打开客服 Copilot：$CopilotCompanionUrl" -ForegroundColor Cyan
$edgeCandidates = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:LOCALAPPDATA\Microsoft\Edge\Application\msedge.exe"
)
$edgeExe = $edgeCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if ($edgeExe) {
    $CopilotProfile = [System.IO.Path]::GetFullPath((Join-Path $RootDir "data\pdd\copilot-profile"))
    New-Item -ItemType Directory -Path $CopilotProfile -Force | Out-Null
    $copilotArgs = @(
        "--user-data-dir=`"$CopilotProfile`"",
        "--app=$CopilotCompanionUrl",
        "--window-size=440,860",
        "--window-position=1450,40",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeFirstRunExperience,msImplicitSignin"
    )
    Start-Process -FilePath $edgeExe -ArgumentList $copilotArgs
    # 等待小窗出现后默认置顶在屏幕最上方（可在小窗顶部点「已置顶」随时取消）
    $topmostUrl = "${CopilotUrl}api/window/topmost"
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $res = Invoke-RestMethod -Uri $topmostUrl -Method Post -ContentType "application/json" -Body '{"topmost":true}' -TimeoutSec 2
            if ($res.ok) {
                Write-Host "  已默认置顶 Copilot 小窗（可点顶部「📌 已置顶」切换）。" -ForegroundColor Green
                break
            }
        } catch {}
    }
} else {
    Start-Process $CopilotCompanionUrl
}

# 4. 清理旧的 bridge 进程并在当前终端启动实时桥接
Write-Host "[4/4] 启动拼多多实时接待桥接（AutoSend=$AutoSend）..." -ForegroundColor Cyan
$oldBridges = Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
    Where-Object { $_.CommandLine -match 'app\.pdd\.bridge' -and $_.ProcessId -ne $PID }
if ($oldBridges) {
    Write-Host "  检测到旧的 bridge 进程，正在自动停止..." -ForegroundColor Yellow
    $oldBridges | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 600
}

$env:PDD_AUTO_SEND = if ($AutoSend) { "1" } else { "0" }
$env:PDD_CDP_URL = "http://127.0.0.1:$CdpPort"

Write-Host ""
Write-Host "提示：" -ForegroundColor Yellow
Write-Host "  - 请在弹出的专用 Edge 窗口中扫码登录拼多多商家后台（如已登录则自动复用）；"
Write-Host "  - 请勿在其他浏览器窗口重复打开拼多多客服页，以免顶掉登录态；"
Write-Host "  - 按 Ctrl+C 可停止自动回复桥接。"
Write-Host ""

& $Python -m app.pdd.bridge run
