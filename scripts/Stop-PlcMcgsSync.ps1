#requires -Version 5.1
[CmdletBinding()]
param([ValidateRange(1, 65535)][int]$Port = 18765)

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
                "SELECT Name, ExecutablePath, CommandLine FROM Win32_Process WHERE $filter")
            try {
                $result = $query.Get()
                try {
                    foreach ($item in $result) {
                        return [pscustomobject]@{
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

$mutex = [Threading.Mutex]::new($false, "Local\PlcMcgsSync.Engine.$Port")
$locked = $false
try {
    try { $locked = $mutex.WaitOne(35000) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw "端口 $Port 正在执行另一项启停操作。" }
    if (-not (Test-Path -LiteralPath "$prefix.pid" -PathType Leaf)) {
        Write-Host "端口 $Port 无本项目 PID 记录，未停止任何进程。"
        return
    }

    $number = [IO.File]::ReadAllText("$prefix.pid").Trim()
    if ($number -notmatch '^[1-9][0-9]{0,9}$') { throw "无效的 PID 文件 $prefix.pid" }
    $engineId = [int]$number
    $process = Get-Process -Id $engineId -ErrorAction SilentlyContinue
    if ($null -eq $process) {
        Write-Host "PID $engineId 已退出，清理过期记录。"
    } else {
        try {
            # 持有该进程的句柄直至退出，避免核对与终止之间 PID 被复用。
            $null = $process.Handle
            $owner = [IO.File]::ReadAllText("$prefix.owner.json") | ConvertFrom-Json
            $actual = Get-EngineProcessIdentity -ProcessId $engineId
            # 只核对解释器的身份，不执行 Python。系统版允许 PATH 顺序在启动后改变。
            $embedded = Join-Path $root 'runtime\python\python.exe'
            $interpreters = if ([IO.File]::Exists($embedded)) { $embedded } else {
                Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
                    Where-Object { $_.Source -notmatch '\\Microsoft\\WindowsApps\\python\.exe$' } |
                    Select-Object -ExpandProperty Source
            }
            # 兼容升级前未显式指定 UTF-8 的实例，两种格式均逐字核对完整命令行。
            $commands = @(foreach ($options in '-B -X utf8','-B') {
                $arguments = '{0} -m engine.cli serve --port {1} --db "{2}"' -f $options, $Port, $owner.db
                ('"{0}" {1}' -f $owner.python, $arguments)
                ('{0} {1}' -f $owner.python, $arguments)
            })
            if ($null -eq $actual -or $owner.pid -ne $engineId -or $owner.port -ne $Port -or $owner.project -ne $root -or
                $owner.startTicks -ne $process.StartTime.ToUniversalTime().Ticks.ToString() -or
                -not [IO.Path]::IsPathRooted($owner.db) -or $owner.db -match '["\r\n]' -or
                $owner.python -notin @($interpreters) -or
                $actual.Name -ne 'python.exe' -or $actual.ExecutablePath -ne $owner.python -or
                ([string]$actual.CommandLine).TrimEnd() -cnotin $commands) {
                throw "PID $engineId 与本项目的引擎启动记录不符，拒绝停止。"
            }
            $process.Kill()
            if (-not $process.WaitForExit(5000)) { throw "PID $engineId 未退出，保留 PID 记录。" }
            Write-Host "引擎已停止，端口 $Port，PID $engineId。"
        } finally {
            $process.Dispose()
        }
    }
    if (Test-Path -LiteralPath "$prefix.owner.json") { Remove-Item -LiteralPath "$prefix.owner.json" -Force }
    Remove-Item -LiteralPath "$prefix.pid" -Force
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
