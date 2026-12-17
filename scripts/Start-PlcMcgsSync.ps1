#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 18765,
    [Alias('Host')][ValidateSet('localhost','127.0.0.1','::1','[::1]')][string]$EngineHost = '127.0.0.1',
    [string]$PythonPath = $env:PLCMCGSSYNC_PYTHON,
    [ValidateRange(1,2147483)][int]$HealthTimeoutSeconds = 10,
    [ValidateRange(1,2147483)][int]$StartupTimeoutSeconds = 60,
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
$EngineHost = $EngineHost.Trim('[',']')
if ($EngineHost -eq 'localhost') { $EngineHost = '127.0.0.1' }
$address = if ($EngineHost -eq '::1') { '[::1]' } else { $EngineHost }
$healthUrl = 'http://{0}:{1}/api/health' -f $address,$Port
. "$root\packaging\Portable-Inventory.ps1"
if (-not $EngineOnly) {
    $app = Join-Path (Get-DesktopOutput $root -AllowDebug) 'PlcMcgsSync.App.exe'
}

function Get-EngineHealth {
    $request = [Net.WebRequest]::CreateHttp($healthUrl)
    $request.Proxy = $null
    $request.AllowAutoRedirect = $false
    $request.Timeout = $HealthTimeoutSeconds * 1000
    $request.ReadWriteTimeout = $request.Timeout
    $response = $null
    try {
        $response = $request.GetResponse()
        $reader = [IO.StreamReader]::new($response.GetResponseStream(), [Text.Encoding]::UTF8)
        try { $body = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($response.StatusCode -eq 200 -and $body.ok -is [bool] -and $body.ok -and
            $body.service -ceq 'PlcMcgsSync.Engine') { return $body }
    } catch {
        return $null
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

# 仅在 /api/health 已确认服务类型后查询该回环地址和端口的监听者。
function Get-EngineListener {
    try {
        $listeners = @(Get-NetTCPConnection -LocalAddress $EngineHost -LocalPort $Port -State Listen -ErrorAction Stop)
        $owners = @($listeners | Where-Object { $_.OwningProcess -gt 0 } | Select-Object -ExpandProperty OwningProcess -Unique)
        if ($owners.Count) {
            foreach ($id in $owners) { [pscustomobject]@{ ProcessId = $id; Source = 'CIM' } }
            return
        }
    } catch {
        # 精简版 Windows 可能缺少 NetTCPIP 模块或 CIM 提供程序。
    }
    try {
        # 监听行的对端是 0.0.0.0:0，不依赖系统语言下的状态名称。
        $rows = & "$env:SystemRoot\System32\netstat.exe" -ano 2>$null
        if ($LASTEXITCODE -eq 0) {
            $addressPattern = if ($EngineHost -eq '::1') { '\[::1\]' } else { '127\.0\.0\.1' }
            $pattern = '^\s*TCP\s+{0}:{1}\s+(?:0\.0\.0\.0|\[::\]):0\s+\S+\s+([1-9]\d*)\s*$' -f $addressPattern,$Port
            $owners = @(foreach ($row in $rows) {
                if ($row -match $pattern) { [int]$Matches[1] }
            })
            foreach ($id in ($owners | Select-Object -Unique)) {
                [pscustomobject]@{ ProcessId = $id; Source = 'netstat' }
            }
        }
    } catch {
        # 两种系统查询都不可用时保留已就绪的子进程，停止时仍须独立校验命令行。
    }
}

# 只做路径运算，不打开旧目录的文件。相对路径不能按本次启动的工作目录推断。
function Get-AbsoluteEnginePath($Path) {
    if ($Path -isnot [string] -or $Path -notmatch '^(?:[a-z]:[\\/]|[\\/]{2})') { return }
    try { return [IO.Path]::GetFullPath($Path) } catch { return }
}

function Get-EngineDirectoryFromDb($AbsolutePath) {
    if ($AbsolutePath) { return ([IO.Path]::GetDirectoryName($AbsolutePath) -replace '\\engine\\state$', '') }
}

function Get-RecordedEngineDirectory([int]$ProcessId, $ReportedDb) {
    if (-not [IO.File]::Exists("$prefix.owner.json")) { return }
    try {
        $owner = [IO.File]::ReadAllText("$prefix.owner.json") | ConvertFrom-Json
        if ($owner.pid -ne $ProcessId -or $owner.port -ne $Port -or
            ($ReportedDb -and (Get-AbsoluteEnginePath $owner.db) -ne $ReportedDb) -or
            ($owner.PSObject.Properties['host'] -and $owner.host -ne $EngineHost)) { return }
        # 复制的或过期的记录不能为复用的 PID 作证。
        $process = Get-Process -Id $ProcessId -ErrorAction Stop
        try {
            if ($owner.startTicks -eq $process.StartTime.ToUniversalTime().Ticks.ToString() -and
                $owner.project -is [string]) { return $owner.project }
        } finally { $process.Dispose() }
    } catch { return }
}

function Get-CommandEngineDirectory([int]$ProcessId, $ReportedDb) {
    $filter = "ProcessId = $ProcessId"
    try {
        $actual = Get-CimInstance -ClassName Win32_Process -Filter $filter -Property CommandLine -ErrorAction Stop
    } catch {
        try { $actual = Get-WmiObject -Class Win32_Process -Filter $filter -Property CommandLine -ErrorAction Stop }
        catch { return }
    }
    if (-not $actual -or -not $actual.CommandLine) { return }
    # 脚本与桌面端均使用 -m engine.cli serve。只解析参数，不执行命令行。
    $pattern = '^\s*(?:"(?<exe>[^"]+)"|(?<exe>[^"]+?\.exe)|(?<exe>\S+))' +
               '(?:\s+-(?:3|B|X\s*utf8))*\s+-m\s+engine\.cli\s+serve' +
               '(?:\s+--(?:port(?:\s+|=)(?<port>\d+)|host(?:\s+|=)\S+|' +
               'db(?:-path)?(?:\s+|=)(?:"(?<db>[^"]+)"|(?<db>[^"\s]+))))*\s*$'
    if ($actual.CommandLine -notmatch $pattern) { return }
    $exe = Get-AbsoluteEnginePath $Matches.exe
    $db = $Matches['db']
    if ($Matches['port'] -and $Matches['port'] -ne "$Port") { return }
    # 随包解释器和台账只要有一处指向旧目录就拒绝。系统 Python 本身不能证明归属。
    $portableRoot = $null
    if ($exe -match '^(.*)\\(?:runtime\\python|\.?venv\\Scripts)\\python\.exe$') {
        $portableRoot = $Matches[1]
        if (-not [string]::Equals($portableRoot, $root, [StringComparison]::OrdinalIgnoreCase)) { return $portableRoot }
    }
    if ($db -or $ReportedDb) {
        $absoluteDb = Get-AbsoluteEnginePath $db
        if ($ReportedDb -and $absoluteDb -ne $ReportedDb) { return }
        if ($portableRoot -and $absoluteDb -eq $DbPath) { return $portableRoot }
        return Get-EngineDirectoryFromDb $absoluteDb
    }
    return $portableRoot
}

function Assert-EngineDirectory($Health) {
    $hasDb = $Health.PSObject.Properties['db_path'] -and $Health.db_path
    $reportedDb = if ($hasDb) { Get-AbsoluteEnginePath $Health.db_path }
    $directory = Get-EngineDirectoryFromDb $reportedDb
    # 旧版没有 db_path。显式指定的外置台账也须由本目录的启动记录或随包解释器佐证。
    if (-not $hasDb -or ($reportedDb -eq $DbPath -and $directory -ne $root)) {
        $listeners = @(Get-EngineListener)
        if ($listeners.Count -eq 1) {
            $listenerId = $listeners[0].ProcessId
            $project = Get-RecordedEngineDirectory $listenerId $reportedDb
            if (-not $project) { $project = Get-CommandEngineDirectory $listenerId $reportedDb }
            if ($project) { $directory = $project }
        }
    }
    if ([string]::Equals($directory, $root, [StringComparison]::OrdinalIgnoreCase)) { return }
    if (-not $directory) { $directory = '无法核实' }
    throw ("端口 $Port 已有健康引擎，疑似旧目录为 $directory，当前目录为 $root。已拒绝复用，未停止任何进程。" +
           "请先核对旧 python.exe 的路径和命令行，在旧目录运行「停止-昆仑通态变量同步助手.cmd」停止旧服务。" +
           "自定义端口请在旧目录运行 .\scripts\Stop-PlcMcgsSync.ps1 -Port $Port，也可改用其他端口。")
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
            host = $EngineHost
        }
        [IO.File]::WriteAllText("$prefix.owner.json", ($owner | ConvertTo-Json -Compress))
        [IO.File]::WriteAllText("$prefix.pid", [string]$process.Id)
        $timer = [Diagnostics.Stopwatch]::StartNew()
        do {
            if ($process.HasExited) { throw "引擎提前退出，退出码 $($process.ExitCode)。" }
            # Windows 在端口尚未监听时可能延迟重试 TCP 连接。先等 bind，再发 HTTP。
            $listening = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            if ($listening.Port -contains $Port -and (Get-EngineHealth)) {
                $listeners = @(Get-EngineListener)
                if ($listeners.Count -gt 1 -or ($listeners.Count -and $listeners[0].ProcessId -ne $process.Id) -or $process.HasExited) {
                    throw '监听进程与刚启动的引擎不符。'
                }
                $listenerCheck = if ($listeners.Count) { $listeners[0].Source } else { 'health' }
                if ($listenerCheck -eq 'health') { Write-Host '系统未提供监听 PID，已核对服务身份与启动进程存活状态。' }
                Write-Host "引擎已就绪，PID $($process.Id)，台账 $DbPath"
                return [pscustomobject]@{ Started = $true; ProcessId = $process.Id; Port = $Port; ListenerCheck = $listenerCheck }
            }
            Start-Sleep -Milliseconds 200
        } while ($timer.Elapsed.TotalSeconds -lt $StartupTimeoutSeconds)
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
    $health = if (-not $DryRun) { Get-EngineHealth }
    if ($health) {
        # 目录冲突必须直接中止，不能被健康探测的异常处理吞掉后转入启动分支。
        Assert-EngineDirectory $health
        Write-Host "已复用健康引擎，沿用该进程当前的台账，未变更 DbPath 或 PID。"
        $result = [pscustomobject]@{ Started = $false; ProcessId = $null; Port = $Port }
    } else {
        if (-not $DryRun) { Assert-EnginePortFree }
        $python = Resolve-EnginePython $root $PythonPath
        if (-not [IO.File]::Exists("$root\engine\cli.py")) { throw '缺少同步引擎入口 engine/cli.py。' }
        $engineArgs = '-B -X utf8 -m engine.cli serve --port {0} --db "{1}"' -f $Port, $DbPath
        if ($EngineHost -ne '127.0.0.1') { $engineArgs += " --host $EngineHost" }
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
    $desktopArgs += ' --host {0} --db "{1}"' -f $EngineHost,$DbPath
    if ($PythonPath) { $desktopArgs += ' --python "{0}"' -f $PythonPath }
    $desktop = @{ FilePath = $app; WorkingDirectory = $root; ArgumentList = $desktopArgs }
    Write-Host ('"{0}" {1}' -f $app, $desktopArgs)
    if (-not $DryRun) { Start-Process @desktop }
}
if ($DryRun) { Write-Host 'DryRun 完成，仅验证解释器，未连接服务或启动应用。' }
else { $result }
