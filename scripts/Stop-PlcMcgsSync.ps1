#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(1, 65535)][int]$Port = 18765,
    [ValidateRange(1,2147483)][int]$TimeoutSeconds = 30,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$prefix = Join-Path $root "engine\state\engine.$Port"

function Get-EngineProcessIdentity([int]$ProcessId) {
    $filter = "ProcessId = $ProcessId"
    try {
        return Get-CimInstance -ClassName Win32_Process -Filter $filter -ErrorAction Stop
    } catch {
        # 缺少 CIM cmdlet 时仍只读查询指定进程。拿不到实际命令行就不能停止。
        try {
            $query = [System.Management.ManagementObjectSearcher]::new(
                "SELECT Name, ExecutablePath, CommandLine, ParentProcessId FROM Win32_Process WHERE $filter")
            try {
                $result = $query.Get()
                try {
                    foreach ($item in $result) {
                        return [pscustomobject]@{
                            ParentProcessId = $item.ParentProcessId
                            Name = $item.Name
                            ExecutablePath = $item.ExecutablePath
                            CommandLine = $item.CommandLine
                        }
                    }
                } finally { $result.Dispose() }
            } finally { $query.Dispose() }
        } catch {
            throw "无法核实 PID $ProcessId 的启动命令，已保留进程和记录。$($_.Exception.Message)"
        }
    }
}

function Test-RecordedCommand($Owner,$Actual) {
    if (-not $Actual -or $Actual.ExecutablePath -ne $Owner.python) { return $false }
    $hostArgs = ''
    if ($Owner.PSObject.Properties['host'] -and $Owner.host -eq '::1') { $hostArgs = ' --host ::1' }
    foreach ($options in '-B -X utf8','-B') {
        $arguments = '{0} -m engine.cli serve --port {1} --db "{2}"{3}' -f $options, $Port, $Owner.db,$hostArgs
        if (([string]$Actual.CommandLine).TrimEnd() -in @(('"{0}" {1}' -f $Owner.python,$arguments),
            ('{0} {1}' -f $Owner.python,$arguments))) { return $true }
    }
    return $false
}

function Test-DesktopCommand($Actual) {
    if (-not $Actual -or -not $Actual.ExecutablePath) { return $false }
    $exe = [regex]::Escape($Actual.ExecutablePath)
    $pattern = '^(?:"{0}"|{0}) -B -X utf8 -m engine\.cli serve --port {1}(?: --host ::1)?(?: --db (?:"[^"]+"|\S+))?$' -f $exe,$Port
    if ($Actual.CommandLine -notmatch $pattern) { return $false }
    if ($Actual.ExecutablePath -eq "$root\runtime\python\python.exe") { return $true }
    $parent = Get-EngineProcessIdentity $Actual.ParentProcessId
    if (-not $parent) { return $false }
    if ($parent.Name -eq 'py.exe') { $parent = Get-EngineProcessIdentity $parent.ParentProcessId }
    if (-not $parent) { return $false }
    return $parent.ExecutablePath -match ('^' + [regex]::Escape($root) +
        '\\app\\PlcMcgsSync\.App\\bin\\(?:Release|Debug)\\[^\\]+\\PlcMcgsSync\.App\.exe$')
}

if ($DryRun) {
    Write-Host "预览停止端口 $Port 的本项目服务，未查询或停止任何进程。"
    return
}
$mutex = [Threading.Mutex]::new($false, "Local\PlcMcgsSync.Engine.$Port")
$locked = $false
try {
    try { $locked = $mutex.WaitOne(35000) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw "端口 $Port 正在执行另一项启停操作。" }
    $recorded = Test-Path -LiteralPath "$prefix.pid" -PathType Leaf
    if ($recorded) {
        $number = [IO.File]::ReadAllText("$prefix.pid").Trim()
        if ($number -notmatch '^[1-9][0-9]{0,9}$') { throw "无效的 PID 文件 $prefix.pid" }
        $engineId = [int]$number
    } else {
        $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Where-Object { $_.LocalAddress -in '127.0.0.1','::1' } |
            Select-Object -ExpandProperty OwningProcess -Unique)
        if ($listeners.Count -ne 1) { Write-Host '未找到唯一的本机引擎。'; return }
        $engineId = $listeners[0]
    }
    $process = Get-Process -Id $engineId -ErrorAction SilentlyContinue
    if ($null -eq $process) {
        Write-Host "PID $engineId 已退出，清理过期记录。"
    } else {
        try {
            # 持有该进程的句柄直至退出，避免核对与终止之间 PID 被复用。
            $null = $process.Handle
            $actual = Get-EngineProcessIdentity -ProcessId $engineId
            if ($recorded) {
                $owner = [IO.File]::ReadAllText("$prefix.owner.json") | ConvertFrom-Json
                if ($owner.pid -ne $engineId -or $owner.port -ne $Port -or $owner.project -ne $root -or
                    $owner.startTicks -ne $process.StartTime.ToUniversalTime().Ticks.ToString() -or
                    -not [IO.Path]::IsPathRooted($owner.db) -or $owner.db -match '["\r\n]' -or
                    -not (Test-RecordedCommand $owner $actual)) {
                    throw "PID $engineId 与本项目的引擎启动记录不符，拒绝停止。"
                }
            } elseif (-not (Test-DesktopCommand $actual)) {
                throw '监听进程与本项目的桌面启动命令不符，已保留。'
            }
            # 新引擎消费进程专属退出事件，在 server_close 中完成台账清理。
            $event = $null
            if ([Threading.EventWaitHandle]::TryOpenExisting("Local\PlcMcgsSync.Stop.$engineId",[ref]$event)) {
                try { [void]$event.Set() } finally { $event.Dispose() }
            } elseif ($recorded) {
                # 兼容旧脚本创建的实例，仅允许处理完整启动记录对应的进程。
                $process.Kill()
            } else {
                throw '桌面端服务没有提供协作退出事件，已保留该进程。'
            }
            if (-not $process.WaitForExit($TimeoutSeconds * 1000)) { throw "PID $engineId 尚未退出，保留启动记录。" }
            Write-Host "引擎已停止，端口 $Port，PID $engineId。"
        } finally {
            $process.Dispose()
        }
    }
    if (-not $recorded) { return }
    if (Test-Path -LiteralPath "$prefix.owner.json") { Remove-Item -LiteralPath "$prefix.owner.json" -Force }
    Remove-Item -LiteralPath "$prefix.pid" -Force
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
