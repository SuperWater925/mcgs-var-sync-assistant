#requires -Version 7.0
# 仅对本机从当前版本构建的可信绿色包执行解压与启停验收。
[CmdletBinding()]
param([Parameter(Mandatory)][string]$ZipPath)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$archive = Get-Item -LiteralPath $ZipPath
if ($archive.PSIsContainer -or $archive.Extension -ne '.zip') { throw '需要绿色版 ZIP 文件。' }
$parent = Get-Item -LiteralPath $PSScriptRoot
if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '测试目录不能是重解析点。' }
$leaf = 'PlcMcgsSync-test-' + [guid]::NewGuid().ToString('N')
$work = Join-Path $parent.FullName $leaf
# 固定解压根目录的长度，保留中文、空格和普通盘符，严禁用长路径前缀规避本次验证。
$label = '全新 电脑模拟下载目录 中文路径解压回归测试'
$length = [Math]::Max(5, 109 - $work.Length - 1)
$root = Join-Path $work ($label.PadRight($length, [char]'长').Substring(0, $length).TrimEnd())
if ($root -notmatch '^[A-Za-z]:\\' -or $root.Length -lt 100 -or $root.Length -gt 115) {
    throw '请从更短的本地盘符目录运行，以便模拟 100 至 115 字符的解压路径。'
}
$profileDir = Join-Path $work '空白 用户'
$python = Join-Path $root 'runtime\python\python.exe'
$system = Join-Path $env:SystemRoot 'System32'
$shellDir = Join-Path $system 'WindowsPowerShell\v1.0'
$shell = Join-Path $shellDir 'powershell.exe'
$report = [ordered]@{ zipSha256 = (Get-FileHash -LiteralPath $archive.FullName).Hash; http = [ordered]@{} }

# 环境仅在子进程生效。保留系统工具与 Windows PowerShell 5.1，不继承外部安装和个人配置。
function Invoke-Isolated([string]$File, [string[]]$Arguments, [switch]$SpawnsEngine) {
    $info = [Diagnostics.ProcessStartInfo]::new($File)
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    # 后台服务可能继承 5.1 调用端的管道，启动回执改用隔离目录内的单独文件。
    if (-not $SpawnsEngine) {
        $info.RedirectStandardOutput = $info.RedirectStandardError = $true
        $info.StandardOutputEncoding = $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    }
    foreach ($arg in $Arguments) { $info.ArgumentList.Add($arg) }
    $childEnv = $info.Environment
    foreach ($key in @($childEnv.Keys)) {
        if ($key -match '^(MCGS|PLCMCGS|CONDA|PYTHON|DOTNET|COREHOST|VIRTUAL_ENV|PSMODULE|PSHOME|XDG_|CODEX|GEMINI)') {
            [void]$childEnv.Remove($key)
        }
    }
    $childEnv['PATH'] = "$system;$env:SystemRoot;$system\Wbem;$shellDir"
    $childEnv['PSModulePath'] = "$shellDir\Modules"
    $childEnv['USERPROFILE'] = $childEnv['HOME'] = $profileDir
    $childEnv['HOMEDRIVE'] = [IO.Path]::GetPathRoot($profileDir).TrimEnd('\')
    $childEnv['HOMEPATH'] = $profileDir.Substring($childEnv['HOMEDRIVE'].Length)
    $childEnv['LOCALAPPDATA'] = "$profileDir\AppData\Local"
    $childEnv['APPDATA'] = "$profileDir\AppData\Roaming"
    $childEnv['TEMP'] = $childEnv['TMP'] = $childEnv['TMPDIR'] = "$work\temp"
    $proc = [Diagnostics.Process]::Start($info)
    try {
        if (-not $SpawnsEngine) {
            $out = $proc.StandardOutput.ReadToEndAsync()
            $err = $proc.StandardError.ReadToEndAsync()
        }
        if (-not $proc.WaitForExit(150000)) {
            $proc.Kill()
            $null = $proc.WaitForExit(5000)
            throw "隔离命令超时 $File"
        }
        if ($SpawnsEngine) {
            if (Test-Path -LiteralPath "$work\temp\start-error.txt") { throw [IO.File]::ReadAllText("$work\temp\start-error.txt") }
            if ($proc.ExitCode) { throw "启动脚本异常退出 $($proc.ExitCode)" }
            return [IO.File]::ReadAllText("$work\temp\started.json")
        }
        if (-not $out.Wait(5000) -or -not $err.Wait(5000)) { throw "隔离输出管道未结束 $File" }
        $stdout = $out.GetAwaiter().GetResult().Trim()
        $stderr = $err.GetAwaiter().GetResult().Trim()
        if ($proc.ExitCode) { throw "隔离命令失败 $File ($($proc.ExitCode)) $stderr $stdout" }
        return $stdout
    } finally { $proc.Dispose() }
}

function Invoke-WindowsPS([string]$Command, [switch]$SpawnsEngine) {
    $preamble = @'
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if ($PSVersionTable.PSVersion.Major -ne 5 -or $PSVersionTable.PSVersion.Minor -ne 1) { throw 'Windows PowerShell 5.1 required' }
'@
    if ($SpawnsEngine) {
        $Command = 'try { $reply = ' + $Command + '
        [IO.File]::WriteAllText("$env:TEMP\started.json", $reply)
        } catch { [IO.File]::WriteAllText("$env:TEMP\start-error.txt", $_.Exception.Message); exit 1 }'
    }
    Invoke-Isolated -SpawnsEngine:$SpawnsEngine $shell @('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-Command',($preamble + [Environment]::NewLine + $Command))
}

function Test-WindowsExtraction {
    # 仅枚举外包。Pro 内包的路径只在内存中使用，不应计入实际落盘路径。
    $expected = [Collections.Generic.Dictionary[string,long]]::new([StringComparer]::OrdinalIgnoreCase)
    $longest = ''
    $zip = [IO.Compression.ZipFile]::OpenRead($archive.FullName)
    try {
        foreach ($entry in $zip.Entries) {
            $relative = $entry.FullName
            $absolute = Join-Path $root $relative
            if ($relative -match '(^|/)(\.{0,2})(/|$)|[:\\\x00-\x1f]' -or $relative.Length -gt 120 -or
                $absolute.Length -gt 230 -or $absolute.Length -ge 260 -or $expected.ContainsKey($relative)) {
                throw "外包条目路径异常、重名或过长 $relative"
            }
            $expected.Add($relative, $entry.Length)
            if ($relative.Length -gt $longest.Length) { $longest = $relative }
        }
    } finally { $zip.Dispose() }

    # 在空目录内调用 Windows 自带解压命令。任何一项写入失败都应使验收失败。
    $quoted = $archive.FullName.Replace("'", "''")
    $null = Invoke-WindowsPS ("Expand-Archive -LiteralPath '$quoted' -DestinationPath . -ErrorAction Stop")
    $count = 0
    $maximum = 0
    foreach ($file in Get-ChildItem -LiteralPath $root -Recurse -Force -File) {
        $name = [IO.Path]::GetRelativePath($root, $file.FullName).Replace('\','/')
        if (-not $expected.ContainsKey($name) -or $expected[$name] -ne $file.Length -or
            $file.FullName -notmatch '^[A-Za-z]:\\' -or $file.FullName.Length -ge 260 -or
            $file.FullName.Length -gt 230 -or $file.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "实际落盘路径或文件大小不符 $name"
        }
        $maximum = [Math]::Max($maximum, $file.FullName.Length)
        [void]$expected.Remove($name)
        $count++
    }
    if ($expected.Count -or $maximum -ne $root.Length + 1 + $longest.Length) { throw '系统解压存在缺件或路径长度不符。' }
    $report.extraction = [ordered]@{
        tool = 'Windows PowerShell 5.1 Expand-Archive'; rootLength = $root.Length
        files = $count; longestPath = $longest; maxRelative = $longest.Length
        maxAbsolute = $maximum; belowMaxPath = ($maximum -lt 260)
    }
}

function Invoke-TestApi([string]$Route, [hashtable]$Body) {
    if ($port -eq 18765 -or -not $started.Started -or $started.Port -ne $port -or $engine.HasExited) {
        throw '禁止向非本次创建的实例发送请求。'
    }
    $options = @{
        Uri = "http://127.0.0.1:$port/api/$Route"; NoProxy = $true
        MaximumRedirection = 0; TimeoutSec = 90
    }
    if ($Body) {
        $options.Method = 'POST'
        $options.ContentType = 'application/json; charset=utf-8'
        $options.Body = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Depth 5 -Compress))
    }
    $reply = Invoke-WebRequest @options
    $data = $reply.Content | ConvertFrom-Json
    if ($reply.StatusCode -ne 200 -or $data.ok -isnot [bool] -or -not $data.ok) { throw "接口异常 $Route" }
    $method = if ($Body) { 'POST' } else { 'GET' }
    $report.http["$method $Route"] = [int]$reply.StatusCode
    return $data
}

# 驱动目录只声明兼容性，此处另行验证便携 DLL 与源码指纹，绝不连接编辑器。
$checkBridge = @'
import gzip, hashlib, json, os, platform, shutil, sqlite3, sys
from pathlib import Path
from importlib.metadata import version
import capstone, PIL
from PIL import Image
from engine import bridge_paths
from engine.adapters.hmi import stu_delete_capability as stu, native_aliases as pro

root = Path.cwd().resolve()
skill = root / 'bridges/mcgs-engineering'
assert sys.flags.isolated and platform.python_version() == '3.14.7'
assert Path(sys.executable).resolve() == root / 'runtime/python/python.exe'
assert not any(shutil.which(p) for p in ('python.exe', 'pwsh.exe', 'dotnet.exe'))
assert Path.home() == Path(os.environ['HOME']) and root.parent == Path.home().parent
assert all(Path(m.__file__).resolve().is_relative_to(root) for m in (stu, pro, capstone, PIL, Image))
assert bridge_paths.bridge_root() == skill

asset = skill / 'assets/pro-native-bridge'
stage = asset / 'delivery/source'
sys.path.insert(0, str(asset / 'portable-engine'))
sys.path.insert(0, str(asset / 'bootstrap'))
from portable_support import verified_source_files, declared_aliases
from materialize import verified_engine_inputs

# 禁止进程在校验时写出临时文件，即便随后会删除也要拦截。
def forbid_write(event, args):
    if event == 'open' and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        raise RuntimeError('Unexpected write during portable verification')
    if event in ('os.mkdir', 'os.rename', 'os.remove', 'os.rmdir'):
        raise RuntimeError('Unexpected filesystem change during portable verification')

sys.addaudithook(forbid_write)
assert (stage / 'pro-source-pack.zip').is_file()
assert not any(os.path.lexists(stage / name) for name in ('artifacts', 'sources'))
assert bridge_paths.portable_bundle() == skill / 'bundle'
manifest = json.loads((stage / 'source-and-dependency-manifest.json').read_bytes())
payload = verified_source_files(stage, manifest)
sources = {k for k in payload if k.startswith('sources/')}
artifacts = {k for k in payload if k.startswith('artifacts/')}
assert (len(sources), len(artifacts), len(payload)) == (178, 161, 339)
# 用预编译 DLL 的固定清单交叉验证公开资料，不连接或加载编辑器。
engine_bytes = (skill / 'bundle/engine/business/McgsEngineering.Portable.dll').read_bytes()
raw_manifest, checked, checked_files, _ = verified_engine_inputs(stage, engine_bytes, pro.PRO_LONG_ENGINE)
assert payload == checked_files and manifest == checked
original = json.loads(raw_manifest)
changed = [(a, b) for a, b in zip(original['owned_artifacts'], checked['owned_artifacts'], strict=True) if a != b]
assert len(changed) == 1
before, after = changed[0]
relative = before['task_relative_file']
assert relative.endswith('/strategy-product-capability-static-proof-0001.json')
assert declared_aliases(checked, {})[before['sha256']] == relative
assert json.loads(payload['artifacts/' + relative])['local_official_help']['path'] == ''
for row in checked['owned_artifacts']:
    data = payload['artifacts/' + row['task_relative_file']]
    assert hashlib.sha256(data).hexdigest() == row['sha256']
assert not sources.intersection({'sources/NativeAbiTargetProfiles.cs', 'sources/NativeEngineeringDeliveryLayout.cs',
                                 'sources/NativePortableRuntime.cs'})
with gzip.open(asset / 'abi-adapter/catalogs/reference.json.gz', 'rb') as stream:
    catalog = json.load(stream)
profiles = catalog['profiles']
assert catalog['schema'] == 'mcgs-native-reference-catalog/v1'
assert len(profiles) == len({p['relative_path'] for p in profiles}) == 126
for profile in profiles:
    raw = payload['artifacts/' + profile['relative_path']]
    assert hashlib.sha256(raw).hexdigest() == profile['reference_sha256']
    json.loads(raw)
assert Path(bridge_paths.powershell_executable()).name.lower() == 'powershell.exe'
assert stu._release() == (skill / 'scripts/turnkey.py', skill / 'bundle')
assert pro.check_online_budget('mcgs_pro', [{'var_name': 'X'*256}], engine_sha256=pro.PRO_LONG_ENGINE)
try:
    pro.check_online_budget('mcgs_pro', [{'var_name': 'X'*257}], engine_sha256=pro.PRO_LONG_ENGINE)
except ValueError:
    pass
else:
    raise AssertionError('Pro accepted 514 bytes')
print(json.dumps(dict(python=platform.python_version(), sqlite=sqlite3.sqlite_version,
                      capstone=version("capstone"), capstoneModule=capstone.__version__, pillow=PIL.__version__, stuV2=stu.ENGINE_SHA256,
                      sources=len(sources), artifacts=len(artifacts), packVerified=len(payload),
                      abiVerified=len(profiles), publicProofVerified=True, memoryOnly=True,
                      pro512=pro.PRO_LONG_ENGINE, rejected514=True, isolated=True)))
'@

$null = New-Item -Path $work -ItemType Directory
$engine = $prefix = $started = $null
try {
    foreach ($dir in $root, "$profileDir\AppData\Local", "$profileDir\AppData\Roaming", "$work\temp") {
        $null = [IO.Directory]::CreateDirectory($dir)
    }
    Test-WindowsExtraction
    $verified = (& "$PSScriptRoot\Verify-Bundle.ps1" -BundleRoot $root -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -or -not $verified.ok -or -not $verified.standalone) { throw "解压校验失败 $($verified.errors)" }
    $manifest = [IO.File]::ReadAllText("$root\bundle-manifest.json") | ConvertFrom-Json
    if ($verified.verified -ne $manifest.fileCount -or @($manifest.files.path -cmatch '^engine/.+\.py$').Count -ne 70) {
        throw '清单核验数或引擎源码计数不符。'
    }
    $winResult = Invoke-WindowsPS '& .\Verify-Bundle.ps1 -Json' | ConvertFrom-Json
    if (-not $winResult.ok -or -not $winResult.standalone -or $winResult.verified -ne $verified.verified) {
        throw 'Windows PowerShell 5.1 未能验证完整绿色包。'
    }
    $report.verifiedWindowsPS = $winResult.verified
    $report.verified = $verified.verified
    $report.bridge = Invoke-Isolated $python @('-I','-B','-X','utf8','-c',$checkBridge) | ConvertFrom-Json
    $diagnosis = Invoke-WindowsPS '& .\packaging\Doctor.ps1 -Json' | ConvertFrom-Json
    if (-not $diagnosis.ok -or $diagnosis.summary.FAIL -or -not $diagnosis.embedded.python -or
        -not $diagnosis.embedded.desktopRuntime -or -not $diagnosis.embedded.bridge) { throw '体检未识别内置组件。' }
    foreach ($key in 'python','desktopRuntime','skill','turnkey') {
        $check = @($diagnosis.checks | Where-Object { $_.id -eq $key })
        if ($check.Count -ne 1 -or $check[0].status -ne 'OK' -or $check[0].detail -notmatch '内置') {
            throw "体检未通过 $key"
        }
    }
    $report.doctor = $diagnosis.summary
    $report.warnings = @($diagnosis.checks | Where-Object { $_.status -eq 'WARN' } | Select-Object -ExpandProperty id)
    $report.embedded = $diagnosis.embedded
    $repo = Split-Path $PSScriptRoot -Parent
    $csv = Join-Path $work 'siemens.csv'
    $hmi = Join-Path $work '内置 只读.MCS'
    [IO.File]::Copy("$repo\tests\fixtures\generic_plc\siemens.csv", $csv)
    $null = Invoke-Isolated $python @('-I','-B','-X','utf8',"$repo\scripts\New-ScanFixture.py",$hmi)
    $inputHashes = (Get-FileHash -LiteralPath $csv,$hmi).Hash -join ','
    do {
        $socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
        try { $socket.Start(); $port = $socket.LocalEndpoint.Port } finally { $socket.Stop() }
    } while ($port -eq 18765)
    $report.port = $port
    if (Test-Path -LiteralPath "$root\engine\state") { throw '包中已含运行态文件。' }
    $prefix = Join-Path $root "engine\state\engine.$port"
    # 只在本次启动的 5.1 子进程模拟 CIM 提供程序异常。netstat、Python、HTTP 均为实测。
    $startupProbe = @'
& {
    $global:listenerQueryFailures = 0
    function Get-NetTCPConnection {
        $global:listenerQueryFailures++
        throw 'Simulated NetTCPIP CIM failure'
    }
    $result = & .\scripts\Start-PlcMcgsSync.ps1 -EngineOnly -Port __PORT__ 6>$null
    $result | Add-Member -NotePropertyName CimFailureCount -NotePropertyValue $global:listenerQueryFailures -PassThru |
        ConvertTo-Json -Compress
}
'@
    $started = Invoke-WindowsPS -SpawnsEngine ($startupProbe.Replace('__PORT__', [string]$port)) | ConvertFrom-Json
    if (-not $started.Started -or $started.Port -ne $port) { throw '禁止复用其他服务。' }
    $engine = Get-Process -Id $started.ProcessId
    $owner = [IO.File]::ReadAllText("$prefix.owner.json") | ConvertFrom-Json
    if ($owner.pid -ne $engine.Id -or $engine.Path -ne $python -or $owner.python -ne $python -or
        $owner.project -ne $root -or $owner.db -ne "$root\engine\state\registry.sqlite3" -or
        $owner.startTicks -ne $engine.StartTime.ToUniversalTime().Ticks.ToString()) { throw '内置解释器或隔离台账身份不符。' }
    if ($started.CimFailureCount -lt 1 -or $started.ListenerCheck -cne 'netstat') {
        throw '未验证 CIM 查询失败后通过 netstat 核实监听进程。'
    }
    # 由独立验收进程回读实际命令行，不能仅凭脚本预览或启动记录认定启用了 UTF-8。
    $actual = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $($engine.Id)"
    $arguments = '-B -X utf8 -m engine.cli serve --port {0} --db "{1}"' -f $port, $owner.db
    $commands = @(('"{0}" {1}' -f $python, $arguments), ('{0} {1}' -f $python, $arguments))
    if ($engine.HasExited -or $actual.ExecutablePath -ne $python -or
        ([string]$actual.CommandLine).TrimEnd() -cnotin $commands) {
        throw '内置引擎实际启动命令行与 UTF-8 参数约定不符。'
    }
    $report.cimFailureCount = $started.CimFailureCount
    $report.listenerCheck = $started.ListenerCheck
    $report.utf8CommandVerified = $true
    $report.pid = $engine.Id
    $report.interpreter = [IO.Path]::GetRelativePath($root, $engine.Path)
    $health = Invoke-TestApi 'health'
    if ($health.service -cne 'PlcMcgsSync.Engine' -or $health.active_watchers.Count -or
        (Invoke-TestApi 'bindings').bindings.Count) { throw '临时台账或引擎身份异常。' }
    $report.drivers = (Invoke-TestApi 'drivers').drivers.Count
    foreach ($platform in 'mcgs_stu','mcgs_pro') {
        $matrix = (Invoke-TestApi "drivers?plc_platform=tia_portal&hmi_platform=$platform&hmi_mode=auto").compatibility
        if (-not $matrix.compatible -or -not $matrix.real_write_supported -or $matrix.resolved_driver -ne 'siemens_s7plus') {
            throw "S7Plus 兼容检查失败 $platform"
        }
    }
    $device = (Invoke-TestApi 'hmi/inspect-devices' @{
        hmi_project_path = $hmi; hmi_platform = 'mcgs_stu'; plc_platform = 'tabular_plc'
    }).devices[0]
    if ($device.driver_id -ne 'siemens_smart200' -or $device.real_write_supported) { throw '只读样本识别失败。' }
    $binding = (Invoke-TestApi 'bindings' @{
        name = '绿色包只读扫描'; plc_platform = 'tabular_plc'; plc_project_path = $csv; plc_cpu = ''
        hmi_platform = 'mcgs_stu'; hmi_project_path = $hmi; hmi_device = $device.device_name
        hmi_driver = $device.driver_id; hmi_options = @{device_row = $device.device_row}
        sync_policy = 'option_a'; auto_watch_enabled = $false
    }).binding
    $id = $binding.binding_id
    if ($binding.real_write_supported -or $binding.auto_watch_enabled -or $id -notmatch '^[a-zA-Z0-9_-]+$') { throw '只读绑定异常。' }
    $scan = Invoke-TestApi "bindings/$id/scan" @{ trigger = 'manual'; auto_execute_safe = $false }
    $runs = (Invoke-TestApi "bindings/$id/runs").runs
    if ($scan.execution_mode -ne 'read_only' -or $scan.real_write_supported -or $null -ne $scan.auto_applied_result -or
        $scan.collection.tag_count -ne 11 -or $scan.adoptable_count -ne 1 -or $scan.plan.summary.by_action.ADD -ne 10 -or
        $runs.Count -ne 1 -or $runs[0].run_id -ne $scan.run_id -or $runs[0].status -ne 'planned' -or $runs[0].applied_ids.Count -or
        ((Get-FileHash -LiteralPath $csv,$hmi).Hash -join ',') -ne $inputHashes) { throw '只读扫描、台账回读或输入摘要不符。' }
    $report.scan = @{mode = $scan.execution_mode; tags = $scan.collection.tag_count; matched = $scan.adoptable_count
        add = $scan.plan.summary.by_action.ADD; historyVerified = $true; inputsUnchanged = $true}
    $stage = Join-Path $root 'bridges/mcgs-engineering/assets/pro-native-bridge/delivery/source'
    if ($report.http.Count -ne 9 -or (Test-Path -LiteralPath "$stage\sources") -or
        (Test-Path -LiteralPath "$stage\artifacts")) { throw '接口验收不完整或 Pro 资料意外落盘。' }
} finally {
    try {
        if ($prefix -and (Test-Path -LiteralPath "$prefix.pid")) {
            $null = Invoke-WindowsPS "& .\scripts\Stop-PlcMcgsSync.ps1 -Port $port"
            if (($engine -and -not $engine.WaitForExit(5000)) -or (Test-Path -LiteralPath "$prefix.pid") -or
                (Test-Path -LiteralPath "$prefix.owner.json") -or
                [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $port) {
                throw "端口 $port 或启动记录未释放。"
            }
            $report.stopped = $true
        } elseif ($started -and $started.Started) { throw '隔离服务缺少所属 PID 记录。' }
    } finally {
        if ($engine) { $engine.Dispose() }
    }
    $scratch = Get-Item -LiteralPath $work -Force
    if ($scratch.Parent.FullName -ne $parent.FullName -or $scratch.Name -ne $leaf -or
        $leaf -notmatch '^PlcMcgsSync-test-[a-f0-9]{32}$' -or $scratch.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw '拒绝清理异常测试目录。'
    }
    Remove-Item -LiteralPath $scratch.FullName -Recurse -Force
    if (Test-Path -LiteralPath $work) { throw '隔离解压目录清理失败。' }
    $report.cleaned = $true
}
$report | ConvertTo-Json -Depth 6
