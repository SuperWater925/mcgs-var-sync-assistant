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
$collectorHash = '7CED8714A4FA5D84D2463917631C480A457409B6DF5302C1CD2C2EEEF73F2CCF'
$selfTest = Join-Path $root 'app\PlcMcgsSync.SelfTest\bin\Release\net8.0-windows\PlcMcgsSync.SelfTest.exe'
$uiCheck = Join-Path $root 'app\PlcMcgsSync.UiCheck\bin\Release\net8.0-windows\PlcMcgsSync.UiCheck.exe'
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
if ($python -match '\\Microsoft\\WindowsApps\\python\.exe$') { throw '请使用已安装的 Python，不能使用商店别名。' }
$app = Join-Path $root 'app\PlcMcgsSync.App\bin\Release\net8.0-windows\PlcMcgsSync.App.exe'
$appDll = [IO.Path]::ChangeExtension($app, '.dll')
$appExeHash = 'FDEB2A6BBD24B2E63A3C66AF5589195513810EC68F40EC1B9B25F3FA79CD6BF6'
$appHash = '65DAA9CB73BEB0935A684D2612834C3FB58669570B605DA8D7ADF9AD9C159E3F'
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
        ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "临时目录身份不符，保留 $path"
    }
    Remove-Item -LiteralPath $item.FullName -Recurse -Force
    if (Test-Path -LiteralPath $path) { throw "未能清理 $path" }
}

# 只复制引擎源码和仓库夹具。单测运行器另行准备桥接源码副本。
function Copy-CheckSources([string]$Workspace, [switch]$WithTests) {
    $folders = @('engine', 'engine\core', 'engine\ir', 'engine\adapters',
                 'engine\adapters\hmi', 'engine\adapters\plc')
    if ($WithTests) { $folders += 'tests' }
    foreach ($folder in $folders) {
        $target = Join-Path $Workspace $folder
        [void][IO.Directory]::CreateDirectory($target)
        foreach ($item in Get-ChildItem -LiteralPath (Join-Path $root $folder) -File) {
            if ($item.Extension -ne '.py' -and "$folder\$($item.Name)" -cne 'engine\adapters\hmi\G2SymbolProbe.cs') { continue }
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "拒绝复制链接 $item" }
            [IO.File]::Copy($item.FullName, (Join-Path $target $item.Name))
        }
    }
    if ($WithTests) {
        foreach ($item in Get-ChildItem -LiteralPath "$root\tests\fixtures" -Recurse -File) {
            if ($item.Extension -notin '.xml','.json','.csv','.tsv','.xlsx') { continue }
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "拒绝复制链接 $item" }
            $file = Join-Path $Workspace $item.FullName.Substring($root.Length + 1)
            [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($file))
            [IO.File]::Copy($item.FullName, $file)
        }
        [IO.File]::Copy("$PSScriptRoot\Run-IsolatedTests.py", "$Workspace\Run-IsolatedTests.py")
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
    $work = Join-Path $PSScriptRoot $leaf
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
            $messages = if ($File -eq $uiCheck) {
                'PASS  XAML contracts + non-modal review (static only)'
                'PASS  System notifications  |  shared status bar + tray menu (static only)'
                'PASS  Always on top  |  shared status bar + tray menu (static only)'
                'PASS  Dialog owners  |  project editor, confirmations and pickers (static only)'
            } else {
                'PASS  plain Chinese and service messages'
                'PASS  notification preferences + tray menu and balloons'
                'PASS  always on top + shared preferences and tray'
            }
            $even = [Text.Encoding]::Unicode.GetString($bytes)
            $odd = [Text.Encoding]::Unicode.GetString($bytes, 1, $bytes.Length - 1)
            foreach ($message in $messages) {
                if (-not $even.Contains($message) -and -not $odd.Contains($message)) {
                    throw "$name 缺少新版无头检查标记 $message，拒绝运行。"
                }
            }
            $File = Join-Path $target "$name.exe"
        } elseif ($File -eq $python) {
            Copy-CheckSources $work -WithTests
        } elseif ($File -ne $collector) {
            throw "未授权的验收程序 $File"
        }
        return Invoke-Console $File $Arguments -Timeout 360 -Scratch $work
    } finally {
        Remove-TestDirectory $PSScriptRoot $leaf
    }
}

function Invoke-EngineApi([string]$Route, [hashtable]$Body) {
    if ($port -eq 18765 -or -not $started.Started -or $started.Port -ne $port) {
        throw '拒绝访问非本轮启动的服务。'
    }
    $options = @{
        Uri = "http://127.0.0.1:$port/api/$Route"
        UseBasicParsing = $true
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
    $work = Join-Path $PSScriptRoot $leaf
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
            $started = & "$launchers\Start-PlcMcgsSync.ps1" -EngineOnly -Port $port -DbPath $db
        } finally {
            foreach ($key in $savedTemp.Keys) {
                [Environment]::SetEnvironmentVariable($key, $savedTemp[$key], 'Process')
            }
        }
        if (-not $started.Started) { throw '临时端口已被占用，禁止向复用的服务写入。' }
        $run.pid = $started.ProcessId
        $run.listenerCheck = $started.ListenerCheck
        if ($run.listenerCheck -cnotin 'CIM','netstat','health') { throw '未核实临时引擎的监听状态。' }
        $reuse = & "$launchers\Start-PlcMcgsSync.ps1" -EngineOnly -Port $port -DbPath $db
        if ($reuse.Started -or [IO.File]::ReadAllText("$prefix.pid") -ne [string]$run.pid -or
            -not [IO.File]::Exists($db) -or -not [IO.File]::Exists("$prefix.log")) {
            throw '重复启动未复用原进程，或 PID、日志、隔离台账不匹配。'
        }
        $run.reused = $true
        $health = Invoke-EngineApi 'health'
        $legacy = $health.PSObject.Properties['simulated']
        if ($health.service -cne 'PlcMcgsSync.Engine' -or ($legacy -and $legacy.Value -ne $false) -or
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
        if ($id -notmatch '^[a-zA-Z0-9_-]+$' -or $binding.auto_watch_enabled -or $binding.hmi_mode -cne 'auto' -or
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
                Remove-TestDirectory $PSScriptRoot $leaf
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
        '仅构建桌面端和自检程序，沿用定版采集器'
    }
}

Invoke-Check 'A 采集器' {
    if (-not [IO.File]::Exists($collector)) { throw "缺少 Release 采集器 $collector" }
    $evidence.collectorSha256 = (Get-FileHash -LiteralPath $collector -Algorithm SHA256).Hash
    if ($evidence.collectorSha256 -ne $collectorHash) { throw '采集器与定版 SHA-256 不符，拒绝运行。' }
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
    "定版 SHA-256 一致，无 Siemens DLL。daemon PID $($pipe.ProcessId)，ready → ping（零附着）→ shutdown，退出 0"
}

Invoke-Check 'B 引擎单测' {
    $evidence.testScope = '独立引擎与桥接源码副本、仓内夹具，不加载外部工程或原厂运行包。'
    $output = Invoke-IsolatedTest $python '-B -X utf8 Run-IsolatedTests.py'
    $run = [regex]::Match($output, '(?m)^Ran ([1-9]\d*) tests? in ')
    $ok = [regex]::Match($output, '(?m)^OK(?: \(skipped=(\d+)\))?\z')
    if (-not $run.Success -or -not $ok.Success) {
        throw "未确认全部单测通过 $output"
    }
    if ($output -notmatch '(?m)^Isolated repository bridge verified\s*$') {
        throw '未确认单测使用仓内桥接源码副本。'
    }
    $evidence.isolatedBridge = $true
    $sourceCases = @(
        'test_checkout_installed_and_explicit_precedence_without_cached_mix'
        'test_incomplete_override_never_leaks_into_a_different_release'
        'test_no_external_inputs_no_sample_or_collector_probe'
        'test_rebuild_once_only_for_transport_fault'
        'test_tampered_executables_are_rejected'
        'test_relocated_and_independent_of_cwd_and_cache'
        'test_prepare_and_pro_sync_use_isolated_current_interpreter_without_path'
        'test_verify_and_prepare_both_families_without_runtime_media_or_global_cache'
        'test_complete_zip_and_doctor_validate_the_same_in_memory_files'
        'test_zip_only_reads_long_names_without_creating_directories'
        'test_partial_zip_and_loose_file_keep_strict_byte_identity'
        'test_loose_publisher_without_profiles_never_claims_complete_package'
        'test_missing_corrupt_duplicate_or_oversized_members_are_rejected'
        'test_unsafe_extra_members_never_get_ignored'
        'test_link_reparse_and_non_regular_members_are_never_used'
    )
    # 实物开关关闭时也必须执行 v2 混合批次、版本及编译 ID 防错检查。
    $v2Cases = @(
        'test_v2_s7plus_mixed_and_cascade'
        'test_v2_freetag_mixed_and_keep_alias'
        'test_invalidated_v2_receipt_or_release_cannot_authorize_a_middle_delete'
        'test_no_fallback_to_name_for_uncompiled_or_stale_user_slots'
        'test_referenced_replacements_are_blocked_even_if_manual'
        'test_s7_aaaa_becomes_dddd_before_bbbb'
        'test_freetag_aaaa_becomes_dddd_before_bbbb'
        'test_final_jet_rejects_unexpected_reorder'
    )
    foreach ($case in ($sourceCases + $v2Cases)) {
        if ($output -notmatch ('(?m)^' + [regex]::Escape($case) + ' \([^\r\n]*\) \.\.\. ok\s*$')) {
            throw "未确认关键契约检查通过 $case"
        }
    }
    $evidence.sourceCases = $sourceCases
    $evidence.stuV2Cases = $v2Cases
    $evidence.tests = [int]$run.Groups[1].Value
    $evidence.skipped = [int]$ok.Groups[1].Value
    $evidence.passed = $evidence.tests - $evidence.skipped
    if ($evidence.tests -lt 819 -or $evidence.passed -lt 778) {
        throw "测试发现不完整，共 $($evidence.tests) 项，实际通过 $($evidence.passed) 项。"
    }
    if ($evidence.skipped) {
        $evidence.skipDetails = @($output -split '\r?\n' | Where-Object { $_ -match '\.\.\. skipped ' })
    }
    "共 $($evidence.tests) 项，通过 $($evidence.passed) 项，跳过 $($evidence.skipped) 项，Stu v2 契约 $($v2Cases.Count) 项，仓内桥接与 G2 契约 $($sourceCases.Count) 项"
}

Invoke-Check 'C 离线契约' {
    foreach ($file in @($app, $appDll, $selfTest)) {
        if (-not [IO.File]::Exists($file)) { throw "缺少 Release 产物 $file" }
    }
    $evidence.appExeSha256 = (Get-FileHash -LiteralPath $app -Algorithm SHA256).Hash
    if ($evidence.appExeSha256 -cne $appExeHash) { throw '桌面端 EXE 不符合定版 Release SHA-256。' }
    $evidence.appSha256 = (Get-FileHash -LiteralPath $appDll -Algorithm SHA256).Hash
    if ($evidence.appSha256 -cne $appHash) { throw '桌面端 DLL 不符合定版 Release SHA-256。' }
    $image = [IO.File]::ReadAllBytes($appDll)
    $metadata = [Text.Encoding]::UTF8.GetString($image)
    foreach ($marker in 'EngineLauncher','ResolvePython','CreateStartInfo','EnsureLocalServiceConnectedAsync','WaitForHealthAsync','ReadErrorTailAsync','IsConnectionRefused',
                         '系统消息提醒','get_SystemNotificationsEnabled','set_SystemNotificationsEnabled','ToggleSystemNotifications',
                         '窗口置顶', 'get_AlwaysOnTop', 'set_AlwaysOnTop', 'ToggleAlwaysOnTop', 'add_AlwaysOnTopClicked', 'set_Topmost') {
        if (-not $metadata.Contains($marker)) { throw "桌面端缺少服务启动或界面标记 $marker" }
    }
    $even = [Text.Encoding]::Unicode.GetString($image)
    $odd = [Text.Encoding]::Unicode.GetString($image, 1, $image.Length - 1)
    foreach ($marker in 'runtime','python','python.exe','\Microsoft\WindowsApps\python.exe','-B','-X','utf8','-m','engine.cli','serve','--port',
                         '弹出系统消息','system_notifications_enabled','ui-settings.json','窗口置顶','always_on_top') {
        if (-not $even.Contains($marker) -and -not $odd.Contains($marker)) { throw "桌面端缺少服务启动、托盘或偏好设置标记 $marker" }
    }
    $evidence.engineLauncherVerified = $true
    $evidence.appNotificationMarkersVerified = $true
    $evidence.appAlwaysOnTopMarkersVerified = $true
    $output = Invoke-IsolatedTest $selfTest ''
    foreach ($marker in '12/12 routes','no network','2/2 routes','CPU inspection',
                          'tray + orphan cleanup + adopt-baseline','review, references and native names',
                          'execution modes','execution evidence','preview and one-click sync',
                          'review selection and filtered header states','plain Chinese and service messages') {
        if (-not $output.Contains($marker)) { throw "离线契约缺少 $marker，回执 $output" }
    }
    if ($output -notmatch '(?m)^PASS\s+notification preferences \+ tray menu and balloons\s*\|\s*([1-9]\d*) checks\s*$') {
        throw '未核实系统消息设置、托盘菜单和提示行为的离线检查。'
    }
    $evidence.notificationChecks = [int]$Matches[1]
    if ($output -notmatch '(?m)^PASS\s+always on top \+ shared preferences and tray\s*\|\s*([1-9]\d*) checks\s*$') {
        throw '缺少窗口置顶、偏好保存及托盘联动的自检回执。'
    }
    $evidence.alwaysOnTopChecks = [int]$Matches[1]
    if ($output -notmatch '(?m)^PASS\s+portable Python \+ service startup\s*\|\s*([1-9]\d*) checks\s*\|\s*no network or service process\s*$' -or
        [int]$Matches[1] -lt 33) {
        throw '缺少桌面端内置 Python 选择与服务启动的 33 项检查。'
    }
    $evidence.launcherChecks = [int]$Matches[1]
    if ($output -notmatch 'PASS\s+offline (\d+) checks\s*\|\s*(\d+) mock HTTP exchanges' -or
        [int]$Matches[1] -lt 1352 -or [int]$Matches[2] -lt 1) {
        throw "离线自检断言或请求计数不足 $output"
    }
    $evidence.offlineChecks = [int]$Matches[1]
    $evidence.mockExchanges = [int]$Matches[2]
    "共 $($evidence.offlineChecks) 项断言，含 $($evidence.launcherChecks) 项服务启动检查、$($evidence.notificationChecks) 项系统消息检查和 $($evidence.alwaysOnTopChecks) 项置顶检查，$($evidence.mockExchanges) 次进程内 HTTP 契约交换，已清理"
}

Invoke-Check 'C 静态 XAML' {
    $output = Invoke-IsolatedTest $uiCheck ''
    if ($output -notmatch '(?m)^PASS\s+XAML contracts \+ non-modal review \(static only\)\s*$' -or
        $output -notmatch '(?m)^PASS\s+System notifications\s*\|\s*shared status bar \+ tray menu \(static only\)\s*$' -or
        $output -notmatch '(?m)^PASS\s+Always on top\s*\|\s*shared status bar \+ tray menu \(static only\)\s*$' -or
        $output -notmatch '(?m)^PASS\s+Dialog owners\s*\|\s*project editor, confirmations and pickers \(static only\)\s*$' -or
        $output -notmatch '(?m)^PASS\s+(\d+) XAML captions and hints\s*\|\s*plain Chinese\s*$' -or
        [int]$Matches[1] -lt 167) { throw "静态 XAML、双开关、弹窗归属或文案检查回执异常 $output" }
    $evidence.staticXaml = $true
    $evidence.notificationToggleStatic = $true
    $evidence.alwaysOnTopToggleStatic = $true
    $evidence.dialogOwnersStatic = $true
    $evidence.xamlCaptions = [int]$Matches[1]
    $evidence.nonModalReview = $true
    "XAML、非模态交互、底栏和托盘双开关、弹窗归属、$($evidence.xamlCaptions) 处中文文案检查通过，未实例化窗口，已清理"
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
        if ($LASTEXITCODE -ne 0 -or $bundle.CollectorSha256 -ne $collectorHash -or
            $bundle.AppSha256 -ne $appHash -or -not $bundle.AppWordingMarkersVerified -or
            $bundle.AppExeSha256 -ne $appExeHash -or -not $bundle.AppNotificationMarkersVerified -or
            -not $bundle.AppAlwaysOnTopMarkersVerified -or $bundle.AppHashMismatchesRejected -ne 2 -or -not $bundle.UnlistedSourceRejected -or
            $bundle.LicenseSha256 -ne '8486A10C4393CEE1C25392769DDD3B2D6C242D6EC7928E1414EFFF7DFB2F07EF' -or
            -not $bundle.ThirdPartyNoticesVerified -or $bundle.MissingLegalFilesRejected -ne 2 -or
            $bundle.LegalManifestOmissionsRejected -ne 2 -or
            $bundle.PythonSources -lt 70 -or $bundle.RequiredEngineModules -ne ($bundle.PythonSources + 1) -or
            $bundle.Verified -lt $bundle.RequiredEngineModules -or
            $bundle.EngineSources -ne $bundle.RequiredEngineModules -or
            $bundle.MissingModulesRejected -ne $bundle.RequiredEngineModules -or
            $bundle.ManifestOmissionsRejected -ne $bundle.RequiredEngineModules -or
            -not $bundle.AppReleaseMarkersVerified -or
            -not $bundle.EngineLauncherVerified -or -not $bundle.Utf8Preview -or
            -not $bundle.PathLimitVerified -or $bundle.MaxRelativeLength -gt 120 -or
            -not $bundle.LaunchersVerified -or -not $bundle.StandardReleaseVerified -or -not $bundle.EngineOnlyDryRun -or
            -not $bundle.StartDryRun -or -not $bundle.TrayMinimized -or
            $bundle.ShortcutsReadBackAndRemoved -ne 2 -or -not $bundle.Cleaned) {
            throw '便携包校验、托盘参数或临时目录清理回执不完整。'
        }
        "已校验 $($bundle.Verified) 个文件，含 $($bundle.RequiredEngineModules) 个必需模块，已清理"
    }
}
Invoke-Check 'A/C 哈希复核' {
    $evidence.collectorSha256After = (Get-FileHash -LiteralPath $collector -Algorithm SHA256).Hash
    $evidence.appExeSha256After = (Get-FileHash -LiteralPath $app -Algorithm SHA256).Hash
    $evidence.appSha256After = (Get-FileHash -LiteralPath $appDll -Algorithm SHA256).Hash
    if ($evidence.collectorSha256After -cne $collectorHash -or $evidence.appExeSha256After -cne $appExeHash -or
        $evidence.appSha256After -cne $appHash) {
        throw '采集器、桌面端 EXE 或 DLL 的 SHA-256 与定版不符。'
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
