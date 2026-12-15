#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 18765,
    [ValidateNotNullOrEmpty()][string]$DbPath,
    [switch]$EngineOnly,
    [switch]$Minimized,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$state = Join-Path $root 'engine\state'
$prefix = Join-Path $state "engine.$Port"
$app = Join-Path $root 'app\PlcMcgsSync.App\bin\Release\net8.0-windows\PlcMcgsSync.App.exe'
$healthUrl = "http://127.0.0.1:$Port/api/health"

function Resolve-EnginePython {
    $embedded = Join-Path $root 'runtime\python\python.exe'
    if ([IO.File]::Exists($embedded)) { return $embedded }
    $system = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notmatch '\\Microsoft\\WindowsApps\\python\.exe$' } |
        Select-Object -First 1
    if (-not $system) { throw '未找到内置 Python 或 PATH 中可用的 Python 3.11+，已排除 WindowsApps 执行别名。' }
    return $system.Source
}

function Test-EngineHealth {
    $request = [Net.WebRequest]::CreateHttp($healthUrl)
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = 1200
    $request.ReadWriteTimeout = 1200
    $response = $null
    try {
        $response = $request.GetResponse()
        $reader = [IO.StreamReader]::new($response.GetResponseStream(), [Text.Encoding]::UTF8)
        try { $body = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        return ($response.StatusCode -eq 200 -and $body.ok -is [bool] -and $body.ok -and
                $body.service -ceq 'PlcMcgsSync.Engine')
    } catch {
        return $false
    } finally {
        if ($response) { $response.Dispose() }
    }
}

function Assert-EnginePortFree {
    if (Test-Path -LiteralPath "$prefix.pid") {
        throw "端口 $Port 已有 PID 记录但服务未就绪。请先用 Stop-PlcMcgsSync.ps1 -Port $Port 核验。"
    }
    if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $Port) {
        throw "端口 $Port 已占用，未识别到健康的 PlcMcgsSync.Engine。"
    }
}

# 仅在 /api/health 已确认本项目服务后调用。区分查不到 PID 和已查明 PID 不符。
function Get-EngineListenerStatus([int]$ProcessId) {
    try {
        $listeners = @(Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction Stop)
        if ($listeners.Count -gt 0) {
            if ($ProcessId -in $listeners.OwningProcess) { return 'CIM' }
            if (@($listeners.OwningProcess | Where-Object { $_ -gt 0 }).Count) { return 'Different' }
        }
    } catch {
        # 精简版 Windows 可能缺少 NetTCPIP 模块或 CIM 提供程序。
    }
    try {
        # 监听行的对端是 0.0.0.0:0，不依赖系统语言下的状态名称。
        $rows = & "$env:SystemRoot\System32\netstat.exe" -ano -p tcp 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pattern = '^\s*TCP\s+127\.0\.0\.1:{0}\s+0\.0\.0\.0:0\s+\S+\s+([1-9]\d*)\s*$' -f $Port
            $owners = @(foreach ($row in $rows) {
                if ($row -match $pattern) { [int]$Matches[1] }
            })
            if ($ProcessId -in $owners) { return 'netstat' }
            if ($owners.Count) { return 'Different' }
        }
    } catch {
        # 两种系统查询都不可用时保留已就绪的子进程，停止时仍须独立校验命令行。
    }
    return 'health'
}

function Start-LocalEngine {
    [void][IO.Directory]::CreateDirectory($state)
    $launch = @{
        FilePath = $python
        ArgumentList = $engineArgs
        WorkingDirectory = $root
        PassThru = $true
        WindowStyle = 'Hidden'
        RedirectStandardOutput = "$prefix.log"
        RedirectStandardError = "$prefix.err.log"
    }
    $process = Start-Process @launch
    try {
        # 保持数字 PID 可单独读取。另存进程身份，停止时独立核对实际系统命令行。
        $owner = [ordered]@{
            pid = $process.Id
            startTicks = $process.StartTime.ToUniversalTime().Ticks.ToString()
            project = $root
            python = $python
            port = $Port
            db = $DbPath
        }
        [IO.File]::WriteAllText("$prefix.owner.json", ($owner | ConvertTo-Json -Compress))
        [IO.File]::WriteAllText("$prefix.pid", [string]$process.Id)
        $timer = [Diagnostics.Stopwatch]::StartNew()
        do {
            if ($process.HasExited) { throw "引擎提前退出，退出码 $($process.ExitCode)。" }
            # Windows 在端口尚未监听时可能延迟重试 TCP 连接。先等 bind，再发 HTTP。
            $listening = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            if ($listening.Port -contains $Port -and (Test-EngineHealth)) {
                $listenerCheck = Get-EngineListenerStatus -ProcessId $process.Id
                if ($listenerCheck -eq 'Different' -or $process.HasExited) {
                    throw '监听进程与刚启动的引擎不符。'
                }
                if ($listenerCheck -eq 'health') { Write-Host '系统未提供监听 PID，已核对服务身份与启动进程存活状态。' }
                Write-Host "引擎已就绪，PID $($process.Id)，台账 $DbPath"
                return [pscustomobject]@{ Started = $true; ProcessId = $process.Id; Port = $Port; ListenerCheck = $listenerCheck }
            }
            Start-Sleep -Milliseconds 200
        } while ($timer.Elapsed.TotalSeconds -lt 30)
        throw "等待 $healthUrl 超时。"
    } catch {
        # 这里只回收本次 Start-Process 返回的对象，绝不按进程名或端口终止。
        if (-not $process.HasExited) { $process.Kill() }
        if ($process.WaitForExit(5000)) {
            Remove-Item -LiteralPath "$prefix.pid", "$prefix.owner.json" -Force -ErrorAction SilentlyContinue
        }
        throw "$($_.Exception.Message) 日志见 $prefix.log 和 $prefix.err.log"
    } finally {
        $process.Dispose()
    }
}

if (-not $DbPath) { $DbPath = Join-Path $state 'registry.sqlite3' }
$DbPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DbPath)
if ($DbPath -match '["\r\n]|\\$' -or [IO.Directory]::Exists($DbPath)) {
    throw 'DbPath 必须指向一个数据库文件。'
}
if ($DbPath -in @("$prefix.log", "$prefix.err.log", "$prefix.pid", "$prefix.owner.json")) {
    throw '台账路径不能与启停文件重名。'
}
if (-not $EngineOnly -and -not (Test-Path -LiteralPath $app -PathType Leaf)) {
    throw "缺少 Release 桌面端 $app"
}

# 用端口互斥锁串行化启动、复用和停止，避免并发覆盖同一个 PID。
$mutex = $null
$locked = $false
try {
    if ($DryRun) {
        # 即使预览默认端口，也不请求正在工作的服务或占用启动互斥锁。
        Write-Host "预览 GET $healthUrl"
    } else {
        $mutex = [Threading.Mutex]::new($false, "Local\PlcMcgsSync.Engine.$Port")
        try { $locked = $mutex.WaitOne(35000) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (-not $locked) { throw "端口 $Port 正在执行另一项启停操作。" }
        Write-Host "GET $healthUrl"
    }
    if (-not $DryRun -and (Test-EngineHealth)) {
        Write-Host "已复用健康引擎，沿用该进程当前的台账，未变更 DbPath 或 PID。"
        $result = [pscustomobject]@{ Started = $false; ProcessId = $null; Port = $Port }
    } else {
        if (-not $DryRun) { Assert-EnginePortFree }
        $python = Resolve-EnginePython
        $version = [Diagnostics.FileVersionInfo]::GetVersionInfo($python)
        if ($version.FileMajorPart -lt 3 -or ($version.FileMajorPart -eq 3 -and $version.FileMinorPart -lt 11)) {
            throw "需要 Python 3.11+，请检查 $python"
        }
        $skill = $env:MCGS_ENGINEERING_ROOT
        if (-not $skill) {
            # 与 engine.bridge_paths 一致，优先使用随包的相对指针，源码版兼容本机安装。
            $repoBridge = Join-Path $root 'bridges\mcgs-engineering'
            $skill = $repoBridge
            if (-not [IO.File]::Exists("$repoBridge\turnkey-location.json") -and
                -not [IO.File]::Exists("$repoBridge\bundle\bundle.json")) {
                $installed = Join-Path $HOME '.codex\skills\mcgs-engineering'
                if ([IO.Directory]::Exists("$installed\scripts") -or -not [IO.Directory]::Exists("$repoBridge\scripts")) {
                    $skill = $installed
                }
            }
        }
        if (-not [IO.Path]::IsPathRooted($skill)) { $skill = Join-Path $root $skill }
        foreach ($file in @("$root\engine\cli.py", "$root\engine\bridge_paths.py", "$skill\scripts\tia_manifest_model.py", "$skill\scripts\plc_export_tia_tags.py")) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少引擎或解析依赖 $file。请重新完整解压绿色版，或检查 MCGS_ENGINEERING_ROOT 是否指向同版源码包的 bridges\mcgs-engineering。" }
        }
        $engineArgs = '-B -X utf8 -m engine.cli serve --port {0} --db "{1}"' -f $Port, $DbPath
        Write-Host "工作目录 $root"
        Write-Host ('"{0}" {1}' -f $python, $engineArgs)
        if (-not $DryRun) { $result = Start-LocalEngine }
    }
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}

if (-not $EngineOnly) {
    $desktopArgs = "--port $Port"
    if ($Minimized) { $desktopArgs += ' --minimized' }
    $desktop = @{ FilePath = $app; WorkingDirectory = $root; ArgumentList = $desktopArgs }
    Write-Host ('"{0}" {1}' -f $app, $desktopArgs)
    if (-not $DryRun) { Start-Process @desktop }
}
if ($DryRun) { Write-Host 'DryRun 完成，未连接服务，未启动进程，未写入文件。' }
else { $result }
