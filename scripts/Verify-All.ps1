#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Rebuild,
    [switch]$IncludePackaging,
    [ValidateNotNullOrEmpty()][string]$ReportOut
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$collectorDir = Join-Path $root 'collectors\TiaOpennessCollector'
$collector = Join-Path $collectorDir 'bin\Release\net48\TiaOpennessCollector.exe'
. "$root\packaging\Portable-Inventory.ps1"
$requirements = Import-PowerShellDataFile -LiteralPath "$root\packaging\Portable-Requirements.psd1"
$python = Resolve-EnginePython $root
$rows = [Collections.Generic.List[object]]::new()
$report = [ordered]@{
    startedUtc = [DateTime]::UtcNow.ToString('o')
    rebuild = $Rebuild.IsPresent
    includePackaging = $IncludePackaging.IsPresent
    ok = $false
    checks = $rows
    evidence = [ordered]@{}
}
$evidence = $report.evidence

function Invoke-Check([string]$Name, [scriptblock]$Test) {
    Write-Host "[$Name]"
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $oldBridge = $env:MCGS_ENGINEERING_ROOT
    try {
        $env:MCGS_ENGINEERING_ROOT = Join-Path $root 'bridges\mcgs-engineering'
        $detail = & $Test
        $passed = $true
    } catch {
        $passed = $false
        $detail = $_.Exception.Message
        Write-Host "$detail $($_.ScriptStackTrace)" -ForegroundColor Red
    } finally {
        $env:MCGS_ENGINEERING_ROOT = $oldBridge
    }
    $rows.Add([pscustomobject]@{
        name = $Name; ok = $passed; elapsedMs = $timer.ElapsedMilliseconds; detail = [string]$detail
    })
}

# 直接运行控制台程序，同时读取两个管道。兼容 5.1 将 stderr 当作错误记录的行为。
function Invoke-Console([string]$File, [string]$Arguments, [int]$Timeout = 180, [string]$Scratch) {
    $info = [Diagnostics.ProcessStartInfo]::new($File, $Arguments)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.WorkingDirectory = $root
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    if ($File -eq $collector) {
        if ($Arguments -cne 'daemon') { throw '采集器验收仅允许启动独立 daemon。' }
        $info.RedirectStandardInput = $true
        $Timeout = 20
    }
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.EnvironmentVariables['PYTHONDONTWRITEBYTECODE'] = '1'
    $info.EnvironmentVariables['DOTNET_DISABLE_GUI_ERRORS'] = '1'
    $info.EnvironmentVariables['DOTNET_CLI_TELEMETRY_OPTOUT'] = '1'
    if ($Scratch) {
        $info.EnvironmentVariables['TEMP'] = $Scratch
        $info.EnvironmentVariables['TMP'] = $Scratch
        $info.WorkingDirectory = $Scratch
        $info.EnvironmentVariables['TMPDIR'] = $Scratch
        $info.EnvironmentVariables['LOCALAPPDATA'] = $Scratch
        [void][IO.Directory]::CreateDirectory((Join-Path $Scratch 'Temp'))
        $info.EnvironmentVariables.Remove('PYTHONPATH')
    }
    $child = [Diagnostics.Process]::Start($info)
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if ($File -eq $collector) {
            # 仅向新子进程的私有管道写入两行。保持 stdin 开启，确认由 shutdown 正常结束。
            $child.StandardInput.WriteLine('{"id":"verify-1","command":"ping"}')
            $child.StandardInput.WriteLine('{"id":"verify-2","command":"shutdown"}')
            $child.StandardInput.Flush()
        }
        if (-not $child.WaitForExit($Timeout * 1000)) {
            if ($PSVersionTable.PSVersion.Major -ge 7) { $child.Kill($true) }
            else { $child.Kill() }
            $child.WaitForExit()
            throw "$File $Arguments 超过 $Timeout 秒。"
        }
        $output = $stdout.GetAwaiter().GetResult()
        $diagnostic = $stderr.GetAwaiter().GetResult()
        if ($child.ExitCode -ne 0) {
            throw "$File $Arguments 退出码 $($child.ExitCode) $output $diagnostic"
        }
        if ($File -eq $collector) {
            return [pscustomobject]@{ ProcessId = $child.Id; Output = $output.Trim(); ExitCode = $child.ExitCode }
        }
        return ($output + "`n" + $diagnostic).Trim()
    } finally {
        try {
            if ($File -eq $collector -and -not $child.HasExited) {
                $child.Kill()
                $child.WaitForExit()
            }
        } finally { $child.Dispose() }
    }
}

# 仅清理本次分配且父路径和目录名都吻合的隔离目录，保留旧回执和并行任务的文件。
function Remove-TestDirectory([string]$Parent, [string]$Leaf) {
    $resolvedParent = (Resolve-Path -LiteralPath $Parent).ProviderPath
    $path = Join-Path $resolvedParent $Leaf
    if (-not (Test-Path -LiteralPath $path)) { return }
    $item = Get-Item -LiteralPath $path -Force
    if ($Leaf -notmatch '^PlcMcgsSync-[a-f0-9]{32}$' -or
        $item.Parent.FullName -ne $resolvedParent.TrimEnd('\') -or $item.Name -ne $Leaf -or
        (Test-RedirectedEntry $item)) {
        throw "临时目录身份不符，保留 $path"
    }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
    if (Test-Path -LiteralPath $path) { throw "未能清理 $path" }
}

function Copy-CheckSources([string]$Workspace) {
    foreach ($relative in Get-EngineSource $root $requirements) {
        $target = Join-Path $Workspace $relative
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
        [IO.File]::Copy((Join-Path $root $relative), $target)
    }
}

function Get-AssemblyReferences([byte[]]$Image) {
    # UiCheck 将 TrayService.cs 作为文本资源嵌入。只检查 CLR 引用表，不执行目标程序集。
    if ($PSVersionTable.PSEdition -eq 'Desktop') {
        $assembly = [Reflection.Assembly]::ReflectionOnlyLoad($Image)
        foreach ($reference in $assembly.GetReferencedAssemblies()) { $reference.Name }
        return
    }
    $stream = [IO.MemoryStream]::new($Image, $false)
    try {
        $pe = [Reflection.PortableExecutable.PEReader]::new($stream)
        try {
            $metadata = [Reflection.Metadata.PEReaderExtensions]::GetMetadataReader($pe)
            foreach ($handle in $metadata.AssemblyReferences) {
                $reference = $metadata.GetAssemblyReference($handle)
                $metadata.GetString($reference.Name)
            }
        } finally { $pe.Dispose() }
    } finally { $stream.Dispose() }
}

function Invoke-IsolatedTest([string]$File, [string]$Arguments) {
    $leaf = 'PlcMcgsSync-' + [Guid]::NewGuid().ToString('N')
    $parent = [IO.Path]::GetTempPath().TrimEnd('\')
    $work = Join-Path $parent $leaf
    $null = New-Item -Path $work -ItemType Directory
    try {
        if ($File -in $selfTest,$uiCheck) {
            $name = [IO.Path]::GetFileNameWithoutExtension($File)
            $project = "app\$name"
            $target = Join-Path $work $project
            [void][IO.Directory]::CreateDirectory($target)
            # SelfTest 以 csproj 定位报告输出位置。整个 app\.tmp 仅存在于本次隔离副本。
            [IO.File]::Copy("$root\$project\$name.csproj", "$target\$name.csproj")
            $bin = Split-Path -Parent $File
            foreach ($ext in 'exe','dll','deps.json','runtimeconfig.json') {
                [IO.File]::Copy("$bin\$name.$ext", "$target\$name.$ext")
            }
            # 旧版 UiCheck 会实例化窗口。两个自检程序都必须是无桌面框架依赖的控制台版本。
            $config = [IO.File]::ReadAllText("$target\$name.runtimeconfig.json") | ConvertFrom-Json
            $bytes = [IO.File]::ReadAllBytes("$target\$name.dll")
            $refs = @(Get-AssemblyReferences $bytes)
            if ($config.runtimeOptions.framework.name -cne 'Microsoft.NETCore.App' -or
                -not $refs.Count -or ($refs -match '^(PresentationFramework|PresentationCore|System\.Windows\.Forms)(\.|$)')) {
                throw "$name 未通过无桌面依赖检查，拒绝运行。"
            }
            $File = Join-Path $target "$name.exe"
        } elseif ($File -notin $collector,$python) {
            throw "未授权的验收程序 $File"
        }
        return Invoke-Console $File $Arguments -Timeout 360 -Scratch $work
    } finally {
        Remove-TestDirectory $parent $leaf
    }
}

function Invoke-EngineApi([string]$Route, [hashtable]$Body) {
    if ($port -eq 18765 -or -not $started.Started -or $started.Port -ne $port) {
        throw '拒绝访问非本轮启动的服务。'
    }
    $options = @{
        Uri = "http://127.0.0.1:$port/api/$Route"
        UseBasicParsing = $true
        Headers = @{ 'X-PlcMcgsSync-Instance-Id' = $started.InstanceId }
        MaximumRedirection = 0
        TimeoutSec = 90
    }
    if ($PSVersionTable.PSVersion.Major -ge 7) { $options.NoProxy = $true }
    if ($Body) {
        $options.Method = 'POST'
        $options.ContentType = 'application/json; charset=utf-8'
        $options.Body = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 6 -Compress))
    }
    $value = Invoke-RestMethod @options
    if ($value.ok -isnot [bool] -or -not $value.ok) { throw "接口 $Route 未返回 ok=true。" }
    return $value
}

function Test-EngineRoundTrip {
    # 源码、启动脚本和运行态同处本次副本，连 PID 和日志也不写入正式 engine/state。
    $leaf = 'PlcMcgsSync-' + [Guid]::NewGuid().ToString('N')
    $parent = [IO.Path]::GetTempPath().TrimEnd('\')
    $work = Join-Path $parent $leaf
    $db = Join-Path $work '临时 台账.sqlite3'
    $hmi = Join-Path $work 'scan.MCS'
    $source = Join-Path $root 'tests\fixtures\generic_plc\siemens.csv'
    $csv = Join-Path $work 'siemens.csv'
    $started = $null
    $run = [ordered]@{ source = 'tests/fixtures/generic_plc/siemens.csv'; cleaned = $false; stopped = $false }
    $evidence.endToEnd = $run
    $null = New-Item -Path $work -ItemType Directory
    try {
        Copy-CheckSources $work
        [void][IO.Directory]::CreateDirectory("$work\packaging")
        [IO.File]::Copy("$root\packaging\Portable-Inventory.ps1", "$work\packaging\Portable-Inventory.ps1")
        $launchers = Join-Path $work 'scripts'
        [void][IO.Directory]::CreateDirectory($launchers)
        foreach ($name in 'Start-PlcMcgsSync.ps1','Stop-PlcMcgsSync.ps1') {
            [IO.File]::Copy("$PSScriptRoot\$name", "$launchers\$name")
        }
        $csvHash = (Get-FileHash -LiteralPath $source).Hash
        [IO.File]::Copy($source, $csv)
        $null = Invoke-Console $python ('-I -S -B -X utf8 "{0}\New-ScanFixture.py" "{1}"' -f $PSScriptRoot, $hmi) -Scratch $work
        $run.fixtureSha256 = (Get-FileHash -LiteralPath $hmi).Hash
        do {
            $socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
            try {
                $socket.Start()
                $port = $socket.LocalEndpoint.Port
            } finally { $socket.Stop() }
        } while ($port -eq 18765)
        $run.port = $port
        $prefix = Join-Path $work "engine\state\engine.$port"
        # 仅为本次启动的子进程指定临时目录，随后立即还原本 PowerShell 进程的环境。
        $savedTemp = @{}
        try {
            foreach ($key in 'TEMP','TMP','TMPDIR') {
                $savedTemp[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
                [Environment]::SetEnvironmentVariable($key, $work, 'Process')
            }
            $started = & "$launchers\Start-PlcMcgsSync.ps1" -EngineOnly -Port $port -DbPath $db -PythonPath $python
        } finally {
            foreach ($key in $savedTemp.Keys) {
                [Environment]::SetEnvironmentVariable($key, $savedTemp[$key], 'Process')
            }
        }
        if (-not $started.Started) { throw '临时端口已被占用，禁止向复用的服务写入。' }
        $run.pid = $started.ProcessId
        $run.listenerCheck = $started.ListenerCheck
        if ($run.listenerCheck -cnotin 'CIM','netstat','health') { throw '未核实临时引擎的监听状态。' }
        $reuse = & "$launchers\Start-PlcMcgsSync.ps1" -EngineOnly -Port $port -DbPath $db -PythonPath $python
        if ($reuse.Started -or [IO.File]::ReadAllText("$prefix.pid") -ne [string]$run.pid -or
            -not [IO.File]::Exists($db) -or -not [IO.File]::Exists("$prefix.log")) {
            throw '重复启动未复用原进程，或 PID、日志、隔离台账不匹配。'
        }
        $run.reused = $true
        $health = Invoke-EngineApi 'health'
        $legacy = $health.PSObject.Properties['simulated']
        if ($health.instance_id -cne $started.InstanceId -or $health.version -cne '0.1.0' -or
            $health.service -cne 'PlcMcgsSync.Engine' -or ($legacy -and $legacy.Value -ne $false) -or
            $health.active_watchers.Count -ne 0 -or (Invoke-EngineApi 'bindings').bindings.Count -ne 0) {
            throw '服务身份、执行模式或初始台账不符合独立验收要求。'
        }
        $run.service = $health.service
        $run.version = $health.version
        $run.healthVerified = $true
        $catalog = Invoke-EngineApi 'drivers?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_mode=auto'
        $decision = $catalog.compatibility
        if ($decision.compatible -isnot [bool] -or -not $decision.compatible -or
            $decision.real_write_supported -isnot [bool] -or -not $decision.real_write_supported -or
            $decision.resolved_driver -cne 'siemens_s7plus') { throw '博图与 Stu 的 S7Plus 兼容性回执异常。' }
        $run.driverCompatibility = $decision
        $cpus = Invoke-EngineApi 'plc/inspect-cpus' @{ plc_platform = 'tabular_plc'; plc_project_path = $csv }
        if ($cpus.cpu_count -ne 1 -or $cpus.cpus.Count -ne 1 -or $cpus.access_mode -cne 'offline' -or
            $cpus.recommended_cpu -cne 'siemens' -or $cpus.cpus[0].name -cne $cpus.recommended_cpu -or
            $cpus.cpus[0].tag_table_count -ne 3 -or $cpus.cpus[0].db_count -ne 1) {
            throw '本地 CSV 的 CPU 探测结果与夹具不符。'
        }
        $run.cpu = $cpus.recommended_cpu
        $run.cpuCount = $cpus.cpu_count
        $devices = Invoke-EngineApi 'hmi/inspect-devices' @{
            hmi_project_path = $hmi; hmi_platform = 'mcgs_stu'; plc_platform = 'tabular_plc'
        }
        $device = $devices.devices[0]
        if ($devices.device_count -ne 1 -or $devices.project_sha256 -ne $run.fixtureSha256 -or
            $device.driver_id -cne 'siemens_smart200' -or $device.device_name -cne '设备0' -or
            $device.device_row -ne '1' -or $device.channel_count -ne 1 -or
            -not $device.compatible -or $device.real_write_supported) { throw 'SMART 夹具设备识别结果异常。' }
        $run.deviceDriver = $device.driver_id
        # 留空 CPU、略去 hmi_mode，核验默认选择。只读驱动不会发布工程或调用在线编辑器。
        $binding = (Invoke-EngineApi 'bindings' @{
            name = '离线扫描验收'; plc_platform = 'tabular_plc'; plc_project_path = $csv; plc_cpu = ''
            hmi_platform = 'mcgs_stu'; hmi_project_path = $hmi; hmi_device = $device.device_name
            hmi_driver = $device.driver_id; hmi_options = @{ device_row = $device.device_row }
            sync_policy = 'option_a'; auto_watch_enabled = $false
        }).binding
        $id = $binding.binding_id
        if (-not $id -or $id -match '[/\\?#]' -or $binding.auto_watch_enabled -or $binding.hmi_mode -cne 'auto' -or
            $binding.hmi_driver -cne $device.driver_id -or $binding.real_write_supported) {
            throw '绑定的执行模式、驱动或监控状态异常。'
        }
        $run.bindingId = $id
        $run.hmiMode = $binding.hmi_mode
        $scan = Invoke-EngineApi "bindings/$id/scan" @{ trigger = 'manual'; auto_execute_safe = $false }
        $plan = $scan.plan
        $run.runId = $scan.run_id
        $run.mode = $scan.execution_mode
        $run.tags = $scan.collection.tag_count
        $run.matched = $scan.adoptable_count
        $run.add = $plan.summary.by_action.ADD
        if ($scan.resolved_cpu -cne $run.cpu -or $run.mode -cne 'read_only' -or $scan.real_write_supported -or
            $scan.native_compile_verified -or $scan.receipt.project_sha256 -ne $run.fixtureSha256 -or
            $null -ne $scan.auto_applied_result -or $plan.binding_id -ne $id -or
            -not $run.runId -or $plan.run_id -ne $run.runId -or $plan.hmi_mode -cne 'auto' -or
            $run.tags -ne 11 -or $scan.channel_count -ne 1 -or $scan.variable_count -ne 1 -or
            $run.matched -ne 1 -or $run.add -ne 10 -or $plan.summary.total_items -ne $run.add -or
            $plan.items.Count -ne $run.add -or @($plan.items | Where-Object { $_.action -cne 'ADD' }).Count) {
            throw "扫描结果与已知夹具不符 $($run | ConvertTo-Json -Depth 4 -Compress)"
        }
        $history = (Invoke-EngineApi "bindings/$id/runs").runs
        if ($history.Count -ne 1 -or $history[0].run_id -ne $run.runId -or
            $history[0].plan.run_id -ne $run.runId -or $history[0].plan.binding_id -ne $id -or
            $history[0].execution_mode -cne $run.mode -or $history[0].status -ne 'planned' -or
            $history[0].applied_ids.Count -ne 0 -or
            ($history[0].plan.items | ConvertTo-Json -Depth 12 -Compress) -cne ($plan.items | ConvertTo-Json -Depth 12 -Compress) -or
            ($history[0].plan.summary | ConvertTo-Json -Depth 6 -Compress) -cne ($plan.summary | ConvertTo-Json -Depth 6 -Compress) -or
            (Invoke-EngineApi "bindings/$id/backups").backups.Count -ne 0) {
            throw '计划与运行历史不一致或出现意外提交。'
        }
        if ((Get-FileHash -LiteralPath $hmi).Hash -ne $run.fixtureSha256 -or
            (Get-FileHash -LiteralPath $csv).Hash -ne $csvHash -or (Get-FileHash -LiteralPath $source).Hash -ne $csvHash) {
            throw '只读扫描期间输入摘要发生变化。'
        }
        $run.inputsUnchanged = $true
        $run.historyVerified = $true
    } finally {
        try {
            if ($started -and $started.Started) {
                & "$launchers\Stop-PlcMcgsSync.ps1" -Port $port
                if ((Get-Process -Id $started.ProcessId -ErrorAction SilentlyContinue) -or
                    (Test-Path -LiteralPath "$prefix.pid") -or (Test-Path -LiteralPath "$prefix.owner.json") -or
                    ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $port)) {
                    throw "临时端口 $port 仍有进程、监听或 PID 记录。"
                }
                $run.stopped = $true
            }
        } finally {
            if (-not $started -or -not $started.Started -or $run.stopped) {
                Remove-TestDirectory $parent $leaf
                $run.cleaned = $true
            }
        }
    }
    return "端口 $port，S7Plus 兼容，CPU $($run.cpu)，auto → $($run.mode)，$($run.tags) 个标签，匹配 $($run.matched)，新增 $($run.add)，已回读、停机并清理"
}

if ($Rebuild) {
    Invoke-Check 'Release 构建' {
        $dotnet = (Get-Command dotnet.exe -CommandType Application | Select-Object -First 1).Source
        foreach ($project in @('app\PlcMcgsSync.App\PlcMcgsSync.App.csproj',
                                'app\PlcMcgsSync.SelfTest\PlcMcgsSync.SelfTest.csproj',
                                'app\PlcMcgsSync.UiCheck\PlcMcgsSync.UiCheck.csproj')) {
            Write-Host (Invoke-Console $dotnet "build $project -c Release --no-incremental --nologo" 300)
        }
        '仅构建桌面端和自检程序，沿用已有采集器'
    }
}

$selfTest = Join-Path (Get-DesktopOutput $root 'PlcMcgsSync.SelfTest') 'PlcMcgsSync.SelfTest.exe'
$uiCheck = Join-Path (Get-DesktopOutput $root 'PlcMcgsSync.UiCheck') 'PlcMcgsSync.UiCheck.exe'
$app = Join-Path (Get-DesktopOutput $root) 'PlcMcgsSync.App.exe'
$appDll = [IO.Path]::ChangeExtension($app, '.dll')

Invoke-Check 'A 采集器' {
    if (-not [IO.File]::Exists($collector)) { throw "缺少 Release 采集器 $collector" }
    $evidence.collectorSha256 = (Get-FileHash -LiteralPath $collector -Algorithm SHA256).Hash
    $dlls = @(Get-ChildItem -LiteralPath (Split-Path -Parent $collector) -File -Force -Recurse -Filter 'Siemens.*.dll')
    if ($dlls.Count) { throw "采集器目录包含厂商 DLL $($dlls.Name -join ', ')" }
    $pipe = Invoke-IsolatedTest $collector 'daemon'
    $lines = @($pipe.Output -split '\r?\n')
    if ($lines.Count -ne 3) { throw "常驻采集器应返回 3 行 JSON，实际 $($lines.Count) 行。" }
    $ready, $pong, $bye = foreach ($line in $lines) {
        $reply = $line | ConvertFrom-Json
        if ($reply.ok -isnot [bool] -or -not $reply.ok) { throw "采集器管道检查失败 $line" }
        $reply
    }
    $schema = 'tia-openness-collector/v1'
    if ($ready.schema -cne $schema -or $ready.command -cne 'daemon' -or $ready.event -cne 'ready' -or
        $ready.pid -ne $pipe.ProcessId -or $ready.installed_versions -isnot [array]) {
        throw '采集器就绪回执或进程身份不符。'
    }
    if ($pong.schema -cne $schema -or $pong.command -cne 'ping' -or $pong.id -cne 'verify-1' -or
        $pong.pid -ne $pipe.ProcessId -or $pong.attached_sessions -isnot [array] -or $pong.attached_sessions.Count -ne 0) {
        throw '采集器 ping 回执异常或发现意外连接。'
    }
    if ($bye.command -cne 'shutdown' -or $bye.id -cne 'verify-2' -or $pipe.ExitCode -ne 0) {
        throw '采集器 shutdown 未确认。'
    }
    $evidence.daemon = [ordered]@{
        pid = $pipe.ProcessId; installedVersions = $ready.installed_versions
        ready = $true; ping = $true; attachedSessions = $pong.attached_sessions.Count
        shutdown = $true; exitCode = $pipe.ExitCode
    }
    "已记录本次采集器 SHA-256，无 Siemens DLL。daemon PID $($pipe.ProcessId)，ready → ping（零附着）→ shutdown，退出 0"
}

Invoke-Check 'B 引擎单测' {
    $evidence.testScope = '独立引擎与桥接源码副本、仓内夹具及可选的空白模板，不加载现场工程或原厂运行包。'
    $output = Invoke-IsolatedTest $python ('-B -X utf8 "{0}\Run-IsolatedTests.py"' -f $PSScriptRoot)
    $result = ($output -split '\r?\n' | Select-Object -Last 1) | ConvertFrom-Json
    if ($result.schema -ne 'PlcMcgsSync.unittest/v1' -or -not $result.ok -or -not $result.isolated -or
        $result.tests -ne $result.discovered -or $result.tests -le $result.skipped) {
        throw '隔离测试发现与实际执行不一致。'
    }
    $evidence.isolatedBridge = $result.isolated
    $evidence.tests = $result.tests
    $evidence.skipped = $result.skipped
    $evidence.passed = $result.tests - $result.skipped
    $evidence.skipDetails = @($output -split '\r?\n' | Where-Object { $_ -match '\.\.\. skipped ' })
    $message = "引擎 $($evidence.passed)/$($evidence.tests)，跳过 $($evidence.skipped) 项。"
    $bridgeLog = Invoke-IsolatedTest $python ('-B -X utf8 "{0}\Run-IsolatedTests.py" --bridge' -f $PSScriptRoot)
    $bridge = ($bridgeLog -split '\r?\n' | Select-Object -Last 1) | ConvertFrom-Json
    if ($bridge.schema -ne 'PlcMcgsSync.unittest/v1' -or -not $bridge.bridge -or -not $bridge.isolated -or
        -not $bridge.ok -or $bridge.tests -ne $bridge.discovered -or $bridge.tests -le $bridge.skipped) {
        throw '桥接隔离测试发现与实际执行不一致。'
    }
    $evidence.bridge = [ordered]@{
        tests = $bridge.tests; passed = $bridge.tests - $bridge.skipped; skipped = $bridge.skipped
        skipDetails = @($bridgeLog -split '\r?\n' | Where-Object { $_ -match '\.\.\. skipped ' })
    }
    $message += "桥接 $($evidence.bridge.passed)/$($bridge.tests)，跳过 $($bridge.skipped) 项。"
    $message
}

# 以真实子进程退出码为准，同时保留各版本输出的完整自检记录。
Invoke-Check 'C 离线契约' {
    $evidence.appExeSha256 = (Get-FileHash -LiteralPath $app).Hash
    $evidence.appSha256 = (Get-FileHash -LiteralPath $appDll).Hash
    $output = Invoke-IsolatedTest $selfTest ''
    if (-not $output) { throw 'SelfTest 未输出任何自检记录。' }
    $evidence.selfTest = $output
    if ($output -match 'offline (\d+) checks\s*\|\s*(\d+) mock HTTP exchanges') {
        $evidence.offlineChecks = [int]$Matches[1]
        $evidence.mockExchanges = [int]$Matches[2]
    }
    $output -split '\r?\n' | Select-Object -Last 1
}

Invoke-Check 'C 静态 XAML' {
    $output = Invoke-IsolatedTest $uiCheck ''
    if (-not $output) { throw 'UiCheck 未输出任何静态检查记录。' }
    $evidence.uiCheck = $output
    if ($output -match 'UiCheck\s*\|\s*(\d+) checks') { $evidence.uiChecks = [int]$Matches[1] }
    if ($output -match '(\d+) XAML captions') { $evidence.xamlCaptions = [int]$Matches[1] }
    $output -split '\r?\n' | Select-Object -Last 1
}

Invoke-Check 'E 启停与扫描' { Test-EngineRoundTrip }
if ($IncludePackaging) {
    Invoke-Check 'J 只读体检' {
        $doctor = (& "$root\packaging\Doctor.ps1" -Json) | ConvertFrom-Json
        $evidence.doctor = $doctor.summary
        if ($LASTEXITCODE -ne 0 -or $doctor.schema -cne 'PlcMcgsSync.Doctor/v1' -or
            $doctor.root -ne $root -or $doctor.ok -isnot [bool] -or -not $doctor.ok -or
            $doctor.summary.FAIL -ne 0 -or $doctor.summary.OK -lt 1 -or
            $doctor.checks.Count -ne ($doctor.summary.OK + $doctor.summary.WARN)) {
            throw '环境体检未通过，请运行 packaging\Doctor.ps1 查看修复建议。'
        }
        "OK $($doctor.summary.OK)，WARN $($doctor.summary.WARN)，FAIL 0"
    }
    Invoke-Check 'J 便携包与隔离快捷方式' {
        $bundle = (& "$root\packaging\Test-PortableBundle.ps1") | ConvertFrom-Json
        $evidence.packaging = $bundle
        if ($LASTEXITCODE -ne 0 -or $bundle.CollectorSha256 -ne $evidence.collectorSha256 -or
            $bundle.AppSha256 -ne $evidence.appSha256 -or $bundle.AppExeSha256 -ne $evidence.appExeSha256 -or
            $bundle.LicenseSha256 -ne (Get-FileHash -LiteralPath "$root\LICENSE").Hash -or
            -not $bundle.ThirdPartyNoticesVerified -or $bundle.MissingLegalFilesRejected -ne $bundle.LegalFiles -or
            $bundle.LegalManifestOmissionsRejected -ne $bundle.LegalFiles -or -not $bundle.TamperRejected -or
            -not $bundle.UndeclaredModuleRejected -or -not $bundle.UnsafePathsRejected -or -not $bundle.RuntimeProtected -or
            $bundle.EngineSources -ne @(Get-EngineSource $root $requirements).Count -or
            $bundle.MissingModulesRejected -ne $bundle.EngineSources -or
            $bundle.ManifestOmissionsRejected -ne $bundle.EngineSources -or
            -not $bundle.Utf8Preview -or -not $bundle.LaunchersVerified -or
            -not $bundle.StandardReleaseVerified -or -not $bundle.EngineOnlyDryRun -or
            -not $bundle.StartDryRun -or -not $bundle.TrayMinimized -or
            $bundle.ShortcutsReadBackAndRemoved -ne $bundle.ShortcutsPlanned -or -not $bundle.Cleaned) {
            throw '便携包校验、托盘参数或临时目录清理回执不完整。'
        }
        "已校验 $($bundle.Verified) 个文件，含 $($bundle.RequiredEngineModules) 个必需模块，已清理"
    }
}
Invoke-Check 'A/C 哈希复核' {
    $evidence.collectorSha256After = (Get-FileHash -LiteralPath $collector -Algorithm SHA256).Hash
    $evidence.appExeSha256After = (Get-FileHash -LiteralPath $app -Algorithm SHA256).Hash
    $evidence.appSha256After = (Get-FileHash -LiteralPath $appDll -Algorithm SHA256).Hash
    if ($evidence.collectorSha256After -cne $evidence.collectorSha256 -or $evidence.appExeSha256After -cne $evidence.appExeSha256 -or
        $evidence.appSha256After -cne $evidence.appSha256) {
        throw '采集器、桌面端 EXE 或 DLL 的 SHA-256 在验收过程中发生变化。'
    }
    "采集器 $($evidence.collectorSha256After)，桌面端 EXE $($evidence.appExeSha256After)，DLL $($evidence.appSha256After)"
}

$report.finishedUtc = [DateTime]::UtcNow.ToString('o')
$failed = @($rows | Where-Object { -not $_.ok }).Count
$report.ok = $failed -eq 0
$table = $rows | Select-Object @{n='检查项';e={$_.name}}, @{n='结果';e={if ($_.ok) {'通过'} else {'失败'}}},
    @{n='毫秒';e={$_.elapsedMs}}, @{n='详情';e={$_.detail}}
Write-Host ($table | Format-Table -AutoSize -Wrap | Out-String -Width 160)
Write-Host "无头验收共 $($rows.Count) 项，通过 $($rows.Count - $failed) 项，失败 $failed 项。"
if ($ReportOut) {
    $path = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReportOut)
    if ([IO.Path]::GetExtension($path) -ne '.json') { throw 'ReportOut 请选择 .json 文件。' }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($path))
    [IO.File]::WriteAllText($path, ($report | ConvertTo-Json -Depth 10))
    Write-Host "验收报告 $path"
}
if (-not $report.ok) { exit 1 }
exit 0
