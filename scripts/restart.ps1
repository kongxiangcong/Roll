<#
.SYNOPSIS
    重启 Roll 本地工作台：预检出站 → 停旧进程 → 后台拉起 → 健康检查。

.DESCRIPTION
    工作台长期驻留时会冻结启动时的 HTTP(S)_PROXY 等环境变量。本机代理端口由外部管理器
    分配且会漂移，旧端口一旦失效，进程内所有出站请求都会 ConnectError，表现为数据同步
    “整源失败”而网页本身仍然正常。因此预检不能只看 HTTP 200，必须先探一次出站连通性。

.PARAMETER Port
    工作台端口，默认 8765。

.PARAMETER DataDir
    数据目录，默认 .roll-data/delivery。

.PARAMETER TimeoutSeconds
    等待服务就绪的秒数，默认 60。

.PARAMETER SkipPreflight
    跳过出站连通性预检。

.EXAMPLE
    pwsh scripts/restart.ps1

.EXAMPLE
    pwsh scripts/restart.ps1 -Port 8765 -DataDir .roll-data/delivery -SkipPreflight
#>
param(
    [int]$Port = 8765,
    [string]$DataDir = '.roll-data/delivery',
    [int]$TimeoutSeconds = 60,
    [switch]$SkipPreflight
)

$ErrorActionPreference = 'Stop'
# Invoke-WebRequest 默认画进度条，会把脚本输出冲散。
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

function Resolve-RollCommand {
    foreach ($candidate in @('.roll-data/venv-v3/Scripts/roll.exe', 'backend/.venv/Scripts/roll.exe')) {
        $full = Join-Path $root $candidate
        if (Test-Path $full) { return @{ Exe = $full; Prefix = @() } }
    }
    $uv = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uv) { throw '未找到 roll.exe（.roll-data/venv-v3 或 backend/.venv），也没有 uv' }
    return @{ Exe = $uv.Source; Prefix = @('run', '--project', 'backend', '--locked', 'roll') }
}

function Test-Outbound {
    param([string]$Exe)
    $python = Join-Path (Split-Path $Exe -Parent) 'python.exe'
    if (-not (Test-Path $python)) { $python = 'python' }
    $probe = @'
import sys, datetime, httpx
day = datetime.date.today().strftime("%Y%m%d")
try:
    r = httpx.get("https://query.sse.com.cn/commonQuery.do",
                  params={"isPagination": "false", "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": day},
                  headers={"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"}, timeout=8)
    print("ok", r.status_code)
except Exception as error:
    print("fail", type(error).__name__)
'@
    $line = (& $python -c $probe 2>&1 | Select-Object -Last 1)
    return ($line -as [string])
}

$roll = Resolve-RollCommand
Write-Host "[1/4] 预检出站连通性"
if ($SkipPreflight) {
    Write-Host '      已跳过（-SkipPreflight）'
} else {
    $probe = Test-Outbound -Exe $roll.Exe
    if ($probe -like 'ok *') {
        Write-Host "      交易所可达：$probe"
    } else {
        Write-Warning "出站不可达（$probe）。重启无法修复网络，先检查本机代理 HTTP(S)_PROXY 是否指向存活端口。"
    }
}

Write-Host "[2/4] 停止端口 $Port 上的旧进程"
$listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
foreach ($listener in $listeners) {
    $ownerId = $listener.OwningProcess
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$ownerId" -ErrorAction SilentlyContinue
    if (-not $owner -or $owner.CommandLine -notmatch 'roll') {
        throw "端口 $Port 被非 Roll 进程占用（PID $ownerId）：$($owner.CommandLine)"
    }
    Write-Host "      停止 PID $ownerId"
    Stop-Process -Id $ownerId -Force -ErrorAction Stop
}
$releaseDeadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $releaseDeadline) {
    if (-not (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 300
}
if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
    throw "端口 $Port 仍被占用，放弃启动"
}

Write-Host "[3/4] 后台拉起工作台"
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$outLog = Join-Path $root ".roll-data/workbench-$stamp.stdout.log"
$errLog = Join-Path $root ".roll-data/workbench-$stamp.stderr.log"
$argumentList = @($roll.Prefix) + @('--data-dir', $DataDir, 'serve', '--port', "$Port")
$process = Start-Process -FilePath $roll.Exe -ArgumentList $argumentList -WorkingDirectory $root `
    -WindowStyle Hidden -PassThru -RedirectStandardOutput $outLog -RedirectStandardError $errLog
Write-Host "      启动壳 PID $($process.Id)，日志 $outLog"

Write-Host "[4/4] 健康检查（最多 $TimeoutSeconds 秒）"
$url = "http://127.0.0.1:$Port/api/market/sync/status"
$deadline = (Get-Date).AddSeconds($TimeoutSeconds)
$ready = $false
# roll.exe 是控制台壳，真正监听端口的是它 fork 出的 python.exe，壳可能先退出。
# 所以这里只认端口是否应答，不因 HasExited 提前放弃。
while ((Get-Date) -lt $deadline) {
    try {
        $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3
        if ($response.StatusCode -eq 200) { $ready = $true; break }
    } catch { }
    Start-Sleep -Milliseconds 500
}

if (-not $ready) {
    Write-Host '      启动失败，错误日志尾部：' -ForegroundColor Red
    if (Test-Path $errLog) { Get-Content $errLog -Tail 20 | ForEach-Object { Write-Host "      $_" } }
    exit 1
}

$listenerId = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) |
    Select-Object -First 1 -ExpandProperty OwningProcess
Write-Host "      就绪：http://127.0.0.1:$Port  监听 PID $listenerId  （数据目录 $DataDir）" -ForegroundColor Green
if ($probe -and $probe -notlike 'ok *' -and -not $SkipPreflight) {
    Write-Host '      注意：服务已起，但出站预检未通过，数据同步仍会失败。' -ForegroundColor Yellow
}
exit 0
