param(
    [switch]$CheckOnly,
    [switch]$LaunchLLBot,
    [int]$MaxRestarts = 4,
    [string]$LLBotExe = "",
    [string]$MagpieUrl = "http://127.0.0.1:3425/v1/models",
    [string]$LLBotHost = "127.0.0.1",
    [int]$LLBotPort = 3001
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$LogDir = Join-Path $RepoRoot "logs"
$script:LogFile = $null

function Get-CurrentLogFile {
    return (Join-Path $LogDir ("whale2-" + (Get-Date -Format "yyyyMMdd") + ".log"))
}

function Initialize-LogFile {
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    $script:LogFile = Get-CurrentLogFile
    # 只保留最近 10 份日志，避免长期挂机撑爆磁盘
    Get-ChildItem -Path $LogDir -Filter "whale2-*.log" |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 10 |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue }
}

function Write-Log {
    param(
        [string]$Message,
        [ValidateSet("INFO", "OK", "WARN", "ERROR")]
        [string]$Level = "INFO"
    )
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $line = "[$ts][$Level] $Message"
    $color = switch ($Level) {
        "ERROR" { "Red" }
        "WARN" { "Yellow" }
        "OK" { "Green" }
        default { "Gray" }
    }
    Write-Host $line -ForegroundColor $color
    if ($script:LogFile) {
        $script:LogFile = Get-CurrentLogFile
        Add-Content -LiteralPath $script:LogFile -Value $line -Encoding utf8
    }
}

function Test-Magpie {
    try {
        $iwrParams = @{
            Uri         = $MagpieUrl
            TimeoutSec  = 3
            ErrorAction = "Stop"
        }
        if ((Get-Command Invoke-WebRequest).Parameters.ContainsKey("NoProxy")) {
            $iwrParams["NoProxy"] = $true
        }
        if ((Get-Command Invoke-WebRequest).Parameters.ContainsKey("UseBasicParsing")) {
            $iwrParams["UseBasicParsing"] = $true
        }
        $resp = Invoke-WebRequest @iwrParams
        return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 300)
    }
    catch {
        return $false
    }
}

function Test-TcpPort {
    param(
        [string]$TargetHost,
        [int]$Port,
        [int]$TimeoutMs = 1500
    )
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync($TargetHost, $Port)
        if ($task.Wait($TimeoutMs) -and $client.Connected) {
            return $true
        }
        return $false
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
    }
}

function Start-LLBotIfNeeded {
    if (-not (Test-Path -LiteralPath $LLBotExe)) {
        Write-Log "未找到 LLBot 可执行文件：$LLBotExe" "ERROR"
        return $false
    }
    Write-Log "尝试通过 explorer.exe 拉起 LLBot：$LLBotExe" "INFO"
    Start-Process -FilePath "explorer.exe" -ArgumentList "`"$LLBotExe`"" | Out-Null
    for ($i = 1; $i -le 30; $i++) {
        Start-Sleep -Seconds 1
        if (Test-TcpPort -TargetHost $LLBotHost -Port $LLBotPort) {
            Write-Log "LLBot 已就绪（等待 ${i}s）" "OK"
            return $true
        }
    }
    Write-Log "LLBot 拉起后 30 秒内仍未监听 ${LLBotHost}:${LLBotPort}" "ERROR"
    return $false
}

function Invoke-Preflight {
    $ok = $true
    Write-Log "开始联检 | repo=$RepoRoot"

    $envPath = Join-Path $RepoRoot ".env"
    if (Test-Path -LiteralPath $envPath) {
        Write-Log ".env 存在" "OK"
    }
    else {
        Write-Log ".env 缺失：请先 Copy-Item .env.example .env 并填好配置" "ERROR"
        $ok = $false
    }

    if (Test-Magpie) {
        Write-Log "magpie 在线：$MagpieUrl" "OK"
    }
    else {
        Write-Log "magpie 不可达：$MagpieUrl（请确认本地代理已启动）" "ERROR"
        $ok = $false
    }

    if (Test-TcpPort -TargetHost $LLBotHost -Port $LLBotPort) {
        Write-Log "LLBot OneBot 11 WS 在线：${LLBotHost}:${LLBotPort}" "OK"
    }
    elseif ($LaunchLLBot) {
        Write-Log "LLBot 未监听 ${LLBotHost}:${LLBotPort}，按 -LaunchLLBot 尝试拉起" "WARN"
        if (-not (Start-LLBotIfNeeded)) {
            $ok = $false
        }
    }
    else {
        Write-Log "LLBot 未监听 ${LLBotHost}:${LLBotPort}（请先启动 LLBot，或加 -LaunchLLBot）" "ERROR"
        $ok = $false
    }

    if ($ok) {
        Write-Log "联检通过" "OK"
    }
    else {
        Write-Log "联检未通过，请按上面提示处理后再启动" "ERROR"
    }
    return $ok
}

Initialize-LogFile
Write-Log "=== start-all.ps1 启动 ==="

if (-not (Invoke-Preflight)) {
    if ($CheckOnly) {
        exit 1
    }
    Write-Log "联检失败，拒绝启动主循环（可用 -CheckOnly 单独体检）" "ERROR"
    exit 1
}

if ($CheckOnly) {
    Write-Log "-CheckOnly：体检完成，未启动主循环" "OK"
    exit 0
}

$runScript = Join-Path $PSScriptRoot "run.ps1"
$backoffs = @(2, 5, 15, 60)
$attempt = 0
$restartTimestamps = [System.Collections.Generic.List[datetime]]::new()
$exitCode = 0

while ($true) {
    Write-Log "拉起主循环：.\scripts\run.ps1 run" "INFO"
    $startedAt = Get-Date
    # PS 7.4+ 在 ErrorActionPreference=Stop 下会把子进程 stderr / 非零退出码直接抛成终止异常，
    # 因此子进程调用期间临时切回 Continue 并关闭原生命令异常，确保正常拿到 $LASTEXITCODE 进入退避重试。
    $prevEap = $ErrorActionPreference
    $prevNative = $PSNativeCommandUseErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $PSNativeCommandUseErrorActionPreference = $false
        & $runScript run 2>&1 | ForEach-Object {
            $text = if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.ToString() } else { "$_" }
            $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $text
            Write-Host $line
            $script:LogFile = Get-CurrentLogFile
            Add-Content -LiteralPath $script:LogFile -Value $line -Encoding utf8
        }
        $exitCode = if ($null -eq $LASTEXITCODE) { 0 } else { [int]$LASTEXITCODE }
    }
    finally {
        $ErrorActionPreference = $prevEap
        $PSNativeCommandUseErrorActionPreference = $prevNative
    }
    $elapsedSec = [int]((Get-Date) - $startedAt).TotalSeconds

    if ($exitCode -eq 0) {
        Write-Log "主循环正常退出（exit=0），本次守护结束，不再重启。" "OK"
        break
    }

    # 长跑后再崩，退避档位重新从 2 秒起，避免一次偶发崩溃后一直等 60 秒
    if ($elapsedSec -gt 300) {
        $attempt = 0
    }

    $windowStart = (Get-Date).AddMinutes(-30)
    $restartTimestamps.Add((Get-Date))
    $recent = @($restartTimestamps | Where-Object { $_ -ge $windowStart })
    $restartTimestamps.Clear()
    foreach ($item in $recent) { $restartTimestamps.Add($item) }

    if ($recent.Count -gt $MaxRestarts) {
        Write-Log "熔断：30 分钟内异常退出 $($recent.Count) 次（上限 $MaxRestarts 次），停止自动重启。" "ERROR"
        Write-Log "请检查 .env / magpie / LLBot 后手动执行 .\scripts\start-all.ps1。" "ERROR"
        exit 1
    }

    $delay = $backoffs[[Math]::Min($attempt, $backoffs.Count - 1)]
    $attempt++
    Write-Log "主循环异常退出（exit=$exitCode，运行 ${elapsedSec}s），${delay}s 后进行第 $($recent.Count) 次重启…" "WARN"
    Start-Sleep -Seconds $delay
}

exit $exitCode
