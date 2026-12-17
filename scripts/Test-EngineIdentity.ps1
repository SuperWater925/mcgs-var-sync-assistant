#requires -Version 5.1
[CmdletBinding()]
param([string]$PythonPath)

# 真实监听进程的启停和复用。模拟健康响应、命令行的矩阵见 packaging/test_start_directory.py。
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
. "$repo\packaging\Portable-Inventory.ps1"
$python = Resolve-EnginePython $repo $PythonPath
$spec = Import-PowerShellDataFile "$repo\packaging\Portable-Requirements.psd1"
$parent = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).ProviderPath.TrimEnd('\')
$name = 'PlcMcgsSync-' + [guid]::NewGuid().ToString('N')
$work = Join-Path $parent $name
$root = Join-Path $work '同步 助手'
$other = Join-Path $work '另一 目录'
$start = "$root\scripts\Start-PlcMcgsSync.ps1"
$db = Join-Path $work '外置 台账.sqlite3'
$started = $null
$savedEnv = @{}

function Assert-Rejected([scriptblock]$Action, [string]$Expected) {
    try { $null = & $Action } catch {
        if (-not $_.Exception.Message.Contains($Expected)) { throw }
        return
    }
    throw "未拒绝无效输入，应提示 $Expected"
}

function Test-ManualEngine {
    # 直接运行真实 CLI，采用系统分配的端口，不给启动器提供 PID 或归属记录。
    $ledger = Join-Path $work '命令行 = 台账.sqlite3'
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $python
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.Arguments = ('-B -X utf8 -m engine.cli --db "{0}" --collector="{1}\采集器 示例.exe" ' +
        'serve --port 0 --allow-real-binding A --host localhost --allow-real-binding=B') -f $ledger,$work
    $child = [Diagnostics.Process]::Start($info)
    try {
        $line = $child.StandardOutput.ReadLineAsync()
        if (-not $line.Wait(20000) -or -not $line.Result) { throw '未收到 CLI 就绪响应。' }
        $ready = $line.Result | ConvertFrom-Json
        if (-not $ready.ok -or $ready.port -le 0 -or $ready.port -eq 18765) { throw 'CLI 临时端口无效。' }
        $reuse = & $start -EngineOnly -Port $ready.port -DbPath $ledger
        if ($reuse.Started) {
            & "$root\scripts\Stop-PlcMcgsSync.ps1" -Port $ready.port
            throw '启动器未复用手工 CLI 引擎。'
        }
        if ($reuse.ProcessId -ne $child.Id -or $reuse.DbPath -ne $ledger -or -not $reuse.InstanceId -or
            -not [IO.File]::Exists($ledger)) { throw '复用的 CLI 身份或台账不符。' }
        $stop = [Threading.EventWaitHandle]::OpenExisting("Local\PlcMcgsSync.Stop.$($child.Id)")
        try { [void]$stop.Set() } finally { $stop.Dispose() }
        if (-not $child.WaitForExit(12000) -or $child.ExitCode -ne 0 -or
            [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $ready.port) {
            throw '手工 CLI 引擎未正常关闭。'
        }
        return $reuse
    } finally {
        if (-not $child.HasExited) { $child.Kill(); $child.WaitForExit() }
        $child.Dispose()
    }
}

[void][IO.Directory]::CreateDirectory($work)
Push-Location -LiteralPath $work
try {
    foreach ($key in 'TMPDIR','TEMP','TMP','LOCALAPPDATA','USERPROFILE','HOME') {
        $savedEnv[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $work, 'Process')
    }
    $launchers = @('packaging/Portable-Inventory.ps1','scripts/Start-PlcMcgsSync.ps1')
    foreach ($folder in $root,$other) {
        $files = $launchers
        if ($folder -eq $root) { $files += @('scripts/Stop-PlcMcgsSync.ps1') + @(Get-EngineSource $repo $spec) }
        foreach ($relative in $files) {
            $target = Join-Path $folder $relative
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
            [IO.File]::Copy((Join-Path $repo $relative), $target)
        }
    }
    $invalid = @($root, '不存在\', '不存在/', '  ', 'x.', 'a?.sqlite3', 'a*.db', 'x:stream:db',
        'NUL.sqlite3', 'CON', 'bad|name', 'env:TEMP', "$start\leaf.db", 'a\..', 'a\.', ('a' + [char]9 + 'b'),
        'NUL\..\file.db', 'abc.\..\file.db', 'file.db:stream', 'C:\..\file.db', '\\.\local\file.db')
    foreach ($bad in $invalid) {
        Assert-Rejected { & $start -Port 18766 -EngineOnly -DryRun -DbPath $bad } 'DbPath'
    }
    if (Test-Path -LiteralPath "$root\engine\state") { throw '预览产生运行数据。' }

    $manual = Test-ManualEngine
    do {
        $socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
        try { $socket.Start(); $port = $socket.LocalEndpoint.Port } finally { $socket.Stop() }
    } while ($port -eq 18765)
    $prefix = "$root\engine\state\engine.$port"
    $started = & $start -EngineOnly -Port $port -DbPath '.\外置 台账.sqlite3' -PythonPath $python
    if (-not $started.Started -or $started.DbPath -ne $db -or -not [IO.File]::Exists($db)) {
        throw '未在临时端口启动使用指定外置台账的引擎。'
    }
    $owner = [IO.File]::ReadAllText("$prefix.owner.json") | ConvertFrom-Json
    if ($owner.pid -ne $started.ProcessId -or $owner.python -ne $python -or $owner.db -ne $db) {
        throw '回读的 PID、台账或解释器不一致。'
    }
    $mismatch = Join-Path $work '其他.sqlite3'
    Assert-Rejected { & $start -EngineOnly -Port $port -DbPath $mismatch } '-DbPath'
    Assert-Rejected { & "$other\scripts\Start-PlcMcgsSync.ps1" -EngineOnly -Port $port -DbPath $db } 'code_root'
    if ([IO.File]::Exists($mismatch)) { throw '错误创建了其他台账。' }
    $explicit = & $start -EngineOnly -Port $port -DbPath $db.ToUpperInvariant()
    $implicit = & {
        function Get-NetTCPConnection { throw 'Simulated NetTCPIP failure' }
        & $start -EngineOnly -Port $port
    }
    foreach ($reuse in $explicit,$implicit) {
        if ($reuse.Started -or $reuse.DbPath -ne $db -or $reuse.ProcessId -ne $started.ProcessId -or
            -not $reuse.InstanceId -or $reuse.InstanceId -cne $started.InstanceId) { throw '未复用原引擎。' }
    }
    if ($implicit.ListenerCheck -cne 'netstat') { throw '未通过 netstat 回退核实监听进程。' }
} finally {
    Pop-Location
    foreach ($key in $savedEnv.Keys) { [Environment]::SetEnvironmentVariable($key, $savedEnv[$key], 'Process') }
    if ($started -and $started.Started) {
        & "$root\scripts\Stop-PlcMcgsSync.ps1" -Port $port
        if ([IO.File]::Exists("$prefix.pid") -or [IO.File]::Exists("$prefix.owner.json") -or
            [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $port) {
            throw '临时引擎未完全退出。'
        }
    }
    $item = Get-Item -LiteralPath $work -Force
    if ($item.Parent.FullName -ne $parent -or $item.Name -ne $name -or (Test-RedirectedEntry $item)) {
        throw "临时目录身份不符，保留 $work"
    }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
}
[pscustomobject]@{
    PowerShell = $PSVersionTable.PSVersion.ToString()
    Port = $port
    ProcessId = $started.ProcessId
    Listener = $started.ListenerCheck
    Fallback = $implicit.ListenerCheck
    ManualCliPort = $manual.Port
    ManualCliProcessId = $manual.ProcessId
    InvalidPathsRejected = $invalid.Count
    IdentityConflictsRejected = 2
    Reused = 3
    Cleaned = -not (Test-Path -LiteralPath $work)
}
