#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Json,
    [ValidateNotNullOrEmpty()][string]$ReportOut
)

Set-StrictMode -Version 1.0
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$programFiles64 = $env:ProgramW6432
if (-not $programFiles64) { $programFiles64 = $env:ProgramFiles }
$appDir = Join-Path $root 'app\PlcMcgsSync.App\bin\Release\net8.0-windows'
$pythonPath = Join-Path $root 'runtime\python\python.exe'
$usesEmbeddedPython = [IO.File]::Exists($pythonPath)
$embedded = [ordered]@{ python = $false; desktopRuntime = $false; bridge = $false }
$repoBridge = Join-Path $root 'bridges\mcgs-engineering'
$hasPointer = [IO.File]::Exists("$repoBridge\turnkey-location.json") -or
              [IO.File]::Exists("$repoBridge\bundle\bundle.json")
$skill = $env:MCGS_ENGINEERING_ROOT
if (-not $skill) {
    $skill = $repoBridge
    if (-not $hasPointer) {
        $installed = Join-Path $HOME '.codex\skills\mcgs-engineering'
        if ([IO.Directory]::Exists("$installed\scripts") -or -not [IO.Directory]::Exists("$repoBridge\scripts")) {
            $skill = $installed
        }
    }
}
if (-not [IO.Path]::IsPathRooted($skill)) { $skill = Join-Path $root $skill }
$usePortableBridge = [IO.Path]::GetFullPath($skill).TrimEnd('\') -eq $repoBridge -and $hasPointer
$checks = [Collections.Generic.List[object]]::new()

# 每项独立执行。缺少某个平台时保留其它平台和核心运行环境的检测结果。
function Invoke-Diagnostic {
    param([string]$Id, [string]$Name, [ValidateSet('WARN','FAIL')][string]$Severity,
          [string]$Suggestion, [scriptblock]$Probe)
    try {
        $detail = & $Probe
        $status = 'OK'
        $Suggestion = ''
    } catch {
        $detail = $_.Exception.Message
        $status = $Severity
    }
    $checks.Add([pscustomobject][ordered]@{
        id = $Id; name = $Name; status = $status; detail = [string]$detail; suggestion = $Suggestion
    })
}

function Assert-File([string]$Path) {
    if (-not [IO.File]::Exists($Path) -or [IO.FileInfo]::new($Path).Length -eq 0) {
        throw "文件不存在或为空 $Path"
    }
}

function Assert-FileDigest([string]$Path, [string]$Expected) {
    Assert-File $Path
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
    if ($actual -ne $Expected) { throw "SHA-256 不符，实际为 $actual，文件 $Path" }
}

# 从同一份数据文件读取发行要求。损坏时仍保留其余检测项及 JSON 报告。
$spec = $null
$specError = '清单内容为空。'
try {
    $spec = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'Portable-Requirements.psd1')
} catch {
    $specError = $_.Exception.Message
}

Invoke-Diagnostic engine 'Python 同步引擎' FAIL '请恢复 packaging\Portable-Requirements.psd1 及与该版本配套的完整 engine 目录。' {
    if (-not $spec) { throw "无法加载发行清单。$specError" }
    $modules = @($spec.RequiredEngineModules)
    if ($modules.Count -lt 71 -or 'engine/cli.py' -cnotin $modules -or
        'engine/bridge_paths.py' -cnotin $modules -or 'engine/adapters/hmi/G2SymbolProbe.cs' -cnotin $modules) {
        throw '引擎清单缺少启动入口、桥接路径模块、G2 探针或其他运行依赖。'
    }
    if (@($modules | Sort-Object -Unique).Count -ne $modules.Count) { throw '发行清单包含重复的引擎路径。' }
    $missing = @(foreach ($file in $modules) {
        if ($file -notmatch '^engine/(?:[\w.-]+/)*[\w.-]+\.(py|cs)$' -or $file -match '/\.\.?/') {
            throw "发行清单中存在无效的引擎路径 $file"
        }
        $path = Join-Path $root $file
        if (-not [IO.File]::Exists($path) -or [IO.FileInfo]::new($path).Length -eq 0) { $file }
    })
    if ($missing.Count) { throw "引擎文件缺失或为空 $($missing -join '，')" }
    $py = @($modules -cmatch '\.py$').Count
    "已核对 $($modules.Count) 个必需源文件，其中 $py 个为 Python 模块。"
}

# 两次只读探测都禁用用户站点、启动脚本、字节码写入和控制台窗口。
function Invoke-PythonProbe([string]$Exe, [string]$Code) {
    $info = [Diagnostics.ProcessStartInfo]::new($Exe, ('-I -S -B -X utf8 -c "{0}"' -f $Code))
    $info.WorkingDirectory = $root
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $child = [Diagnostics.Process]::Start($info)
    try {
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if (-not $child.WaitForExit(10000)) {
            $child.Kill()
            throw "解释器探测超过 10 秒 $exe"
        }
        if ($child.ExitCode -ne 0) { throw "Python 探测失败 $Exe $($stderr.GetAwaiter().GetResult().Trim())" }
        $stdout.GetAwaiter().GetResult().Trim()
    } finally { $child.Dispose() }
}

Invoke-Diagnostic python 'Python 与 sqlite3' FAIL '请重新完整解压绿色版，或将含 sqlite3 的 Python 3.11+ 加入 PATH。' {
    $code = "import sys,sqlite3; print(sys.version.split()[0], sqlite3.connect(':memory:').execute('select sqlite_version()').fetchone()[0])"
    if ($usesEmbeddedPython) {
        $exe = $pythonPath
        $expected = @('python314.zip', '.', 'Lib/site-packages', '../../', '../../bridges/mcgs-engineering/scripts')
        $paths = [IO.File]::ReadAllLines("$root\runtime\python\python314._pth")
        if (($paths -join '|') -cne ($expected -join '|')) { throw '内置 Python 的模块搜索路径不完整或已更改。' }
        $code += '; import capstone; from PIL import Image'
    } else {
        $cmd = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -notmatch '\\Microsoft\\WindowsApps\\python\.exe$' } | Select-Object -First 1
        if (-not $cmd) { throw '未找到内置 Python 或 PATH 中的 Python，已排除 WindowsApps 执行别名。' }
        $exe = $cmd.Source
    }
    $output = Invoke-PythonProbe $exe $code
    if ($output -notmatch '^(\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+)$' -or [version]$Matches[1] -lt [version]'3.11') {
        throw "需要 Python 3.11+ 和 sqlite3，检测到 $output $exe"
    }
    $label = '系统'
    if ($usesEmbeddedPython) {
        if ($Matches[1] -ne '3.14.7') { throw "内置 Python 版本不符，检测到 $output" }
        $label = '内置'
        $embedded.python = $true
    }
    "$label Python $($Matches[1])，SQLite $($Matches[2])，$exe"
}

Invoke-Diagnostic desktopRuntime '.NET 8 Windows Desktop Runtime' FAIL '请重新完整解压绿色版，或安装 x64 版 .NET 8 Windows Desktop Runtime 并检查 DOTNET_ROOT 设置。' {
    $config = [IO.File]::ReadAllText("$appDir\PlcMcgsSync.App.runtimeconfig.json") | ConvertFrom-Json
    $included = $config.runtimeOptions.includedFrameworks
    if ($included -or [IO.File]::Exists("$appDir\hostfxr.dll")) {
        foreach ($framework in 'Microsoft.NETCore.App','Microsoft.WindowsDesktop.App') {
            $entry = @($included | Where-Object { $_.name -eq $framework })
            if ($entry.Count -ne 1 -or $entry[0].version -ne '8.0.21') { throw "内置 $framework 8.0.21 版本声明缺失或不匹配。" }
        }
        foreach ($dll in 'hostfxr','hostpolicy','coreclr','System.Private.CoreLib','PresentationCore','PresentationFramework','WindowsBase','System.Windows.Forms') {
            Assert-File "$appDir\$dll.dll"
        }
        if ([Diagnostics.FileVersionInfo]::GetVersionInfo("$appDir\coreclr.dll").FileMajorPart -ne 8) {
            throw '内置 coreclr.dll 主版本不符。'
        }
        $embedded.desktopRuntime = $true
        return "内置 .NET 8.0.21 Windows Desktop Runtime（win-x64 自包含），$appDir"
    }
    $base = $env:DOTNET_ROOT_X64
    if (-not $base) { $base = $env:DOTNET_ROOT }
    if (-not $base) {
        $base = Get-ItemPropertyValue 'HKLM:\SOFTWARE\WOW6432Node\dotnet\Setup\InstalledVersions\x64' -Name InstallLocation -ErrorAction SilentlyContinue
    }
    if (-not $base) { $base = Join-Path $programFiles64 'dotnet' }
    $desktop = Join-Path $base 'shared\Microsoft.WindowsDesktop.App'
    $core = Join-Path $base 'shared\Microsoft.NETCore.App'
    $versions = @(Get-ChildItem -LiteralPath $desktop -Directory -Filter '8.0.*' -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^8\.0\.\d+$' -and [IO.File]::Exists("$($_.FullName)\PresentationFramework.dll") } |
        Sort-Object { [version]$_.Name } -Descending)
    $runtime = @(Get-ChildItem -LiteralPath $core -Directory -Filter '8.0.*' -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^8\.0\.\d+$' -and [IO.File]::Exists("$($_.FullName)\coreclr.dll") })
    if (-not $versions -or -not $runtime) { throw "$base 缺少 Microsoft.WindowsDesktop.App 8.0 或 Microsoft.NETCore.App 8.0。" }
    $versions[0].FullName
}

Invoke-Diagnostic netFramework '.NET Framework 4.8' FAIL '请安装或启用 .NET Framework 4.8 或更高版本。' {
    # https://learn.microsoft.com/dotnet/framework/install/how-to-determine-which-versions-are-installed
    $release = Get-ItemPropertyValue 'HKLM:\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full' -Name Release
    if ($release -lt 528040) { throw "Release $release 低于 4.8 要求。" }
    $version = if ($release -ge 533320) { '4.8.1+' } else { '4.8' }
    "$version，Release $release"
}

Invoke-Diagnostic skill 'mcgs-engineering' FAIL '请完整解压绿色版，或将 MCGS_ENGINEERING_ROOT 指向同版源码包的 bridges\mcgs-engineering。' {
    Assert-File "$skill\scripts\tia_manifest_model.py"
    Assert-File "$skill\scripts\plc_export_tia_tags.py"
    if ($usePortableBridge) { return "内置桥接脚本 $skill" }
    $skill
}

$bridgeSeverity = if ($usePortableBridge -or ($usesEmbeddedPython -and -not $env:MCGS_ENGINEERING_ROOT)) { 'FAIL' } else { 'WARN' }
Invoke-Diagnostic turnkey 'Stu + Pro 整合包' $bridgeSeverity '请完整解压绿色版并核对 Verify-Bundle.ps1，或检查自定义桥接目录与配套的 1214pros7plus_online_delete_v2 整合包。' {
    $expectedRelease = '1214pros7plus_online_delete_v2'
    $stuHash = '29A367732DF11CF2EC843023C289E7D8EE16247F019E5CC69B79B2BF71584F8C'
    $stuSource = '03640E3217D160C086E218867DF74C970D10BAC7B0EC0684CC166DA863CE9477'
    $proHash = 'E71ADBB8104367A487E963AD05721738E10456DEA0702F374C4647A6CAB4BA83'
    $locator = Join-Path $skill 'turnkey-location.json'
    if (-not [IO.File]::Exists($locator)) {
        throw '只有桥接源码或缺少本机整合包指针，无法验证在线工程能力。'
    }
    Assert-File $locator
    $config = [IO.File]::ReadAllText($locator) | ConvertFrom-Json
    $bundle = [string]$config.bundle_root
    if ($usePortableBridge) {
        if (-not $embedded.python) { throw '内置 Python 校验未通过，无法核对随包桥接。' }
        if ($bundle -cne 'bundle') { throw '绿色版要求 bundle_root 使用本目录内的相对路径 bundle。' }
        # 绿色版要求所有 Pro 校验资料都来自内包，禁止缺件时回退到同名散文件。
        # portable_bundle() 使用定版清单逐项核对 ZIP 成员路径、长度和 SHA-256，全程不解压到磁盘。
        Assert-File "$skill\assets\pro-native-bridge\delivery\source\pro-source-pack.zip"
        $code = @(
            'import os,zipfile'
            'from engine.bridge_paths import portable_bundle'
            'from pathlib import Path'
            "skill = Path.cwd() / 'bridges/mcgs-engineering'"
            "source = skill / 'assets/pro-native-bridge/delivery/source'"
            "assert not any(os.path.lexists(source / name) for name in ('sources', 'artifacts')), 'Unexpected loose Pro files'"
            'bundle = portable_bundle()'
            "assert bundle == (skill / 'bundle').resolve()"
            "pack = zipfile.ZipFile(source / 'pro-source-pack.zip')"
            'members = pack.namelist()'
            'pack.close()'
            "print(len(members), sum(n.startswith('sources/') for n in members), sum(n.startswith('artifacts/') for n in members))"
        ) -join '; '
        if ((Invoke-PythonProbe $pythonPath $code) -cne '339 178 161') { throw '内置 pro-source-pack.zip 应含 178 份源码和 161 份校验资料。' }
        Assert-FileDigest "$skill\assets\pro-native-bridge\abi-adapter\catalogs\reference.json.gz" '6272DDC5F3634DEF952F7EF6436803103F123A0DE97F66091DD81B0985DB527F'
        $embedded.bridge = $true
        return "内置 $expectedRelease，Stu v2 与 Pro 512B 桥接文件、pro-source-pack.zip 内 339/339 项均已校验，未连接编辑器。$skill\bundle"
    }
    if ($bundle -notmatch '^[A-Za-z]:[\\/]') { throw "$locator 未指定本机整合包的绝对路径。" }
    if ($config.schema -ne 1 -or $config.release -cne $expectedRelease -or $config.stu_engine_sha256 -ne $stuHash -or
        $config.stu_engine_source_sha256 -ne $stuSource -or $config.packaged_engine_sha256 -ne $proHash) {
        throw "技能指针版本 $($config.release) 或业务引擎摘要与 $expectedRelease 不匹配。"
    }
    # 引擎会同时读取默认双端指针和显式指定的技能根。不要用单端成功代表 v2 已就绪。
    $pointer = $config | ConvertTo-Json -Depth 12 -Compress
    $installs = @("$HOME\.codex\skills\mcgs-engineering", "$HOME\.gemini\config\skills\mcgs-engineering")
    $peers = @($installs | Where-Object { [IO.File]::Exists((Join-Path $_ 'turnkey-location.json')) })
    if ($skill -in $installs -or $peers.Count) { $peers = $installs }
    foreach ($base in $peers) {
        $peer = Join-Path $base 'turnkey-location.json'
        Assert-File $peer
        $peerInfo = [IO.File]::ReadAllText($peer) | ConvertFrom-Json
        if (($peerInfo | ConvertTo-Json -Depth 12 -Compress) -cne $pointer) {
            throw "Stu v2 技能指针不一致，请核对 $peer 和 $locator"
        }
    }
    $manifest = Join-Path $bundle 'bundle.json'
    Assert-File $manifest
    $meta = [IO.File]::ReadAllText($manifest) | ConvertFrom-Json
    $families = @($meta.products | ForEach-Object { $_.family })
    if ('stu' -notin $families -or 'pro' -notin $families -or -not $meta.business_engine -or -not $meta.business_engines.stu) {
        throw "$manifest 缺少 Stu 或 Pro 的产品与业务引擎声明。"
    }
    if ($meta.release -ne $expectedRelease -or
        $meta.business_engine.Replace('\','/') -ne 'engine/business/McgsEngineering.Portable.dll' -or
        $meta.business_engines.stu.Replace('\','/') -ne 'engine/business/stu/McgsStuBusinessEngine.dll') {
        throw "整合包 $manifest 的版本或业务引擎声明与 $expectedRelease 不匹配。"
    }
    Assert-FileDigest (Join-Path $bundle $meta.business_engine) $proHash
    Assert-FileDigest (Join-Path $bundle $meta.business_engines.stu) $stuHash
    # 按 Stu 的约定对排序后的 [文件名, 摘要] 数组求哈希，忽略清单缩进与行尾。
    $stuManifest = Join-Path $bundle 'engine/business/stu/stu-engine-manifest.json'
    Assert-File $stuManifest
    $stu = [IO.File]::ReadAllText($stuManifest) | ConvertFrom-Json
    if ($stu.family -cne 'stu' -or $stu.file -cne 'McgsStuBusinessEngine.dll' -or $stu.sha256 -ne $stuHash) {
        throw "Stu v2 引擎声明不匹配 $stuManifest"
    }
    [string[]]$rows = @(foreach ($row in $stu.sources) {
        ConvertTo-Json -InputObject @($row.file, $row.sha256) -Compress
    })
    [Array]::Sort($rows, [StringComparer]::Ordinal)
    $bytes = [Text.Encoding]::UTF8.GetBytes(('[' + ($rows -join ',') + ']'))
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-','') }
    finally { $sha.Dispose() }
    if ($actual -ne $stuSource) { throw "Stu v2 源码清单摘要不匹配 $stuManifest" }
    $package = Join-Path $skill 'references\package-files.sha256.json'
    Assert-FileDigest $package $meta.source_package_sha256
    $files = ([IO.File]::ReadAllText($package) | ConvertFrom-Json).files
    foreach ($name in 'run.ps1','scripts/turnkey.py','scripts/stu_native_client.py',
        'scripts/stu_project_lifecycle.py','scripts/sync_plc_to_hmi_online.py') {
        $record = @($files | Where-Object { $_.file -eq $name })
        if ($record.Count -ne 1) { throw "技能清单缺少唯一记录 $name" }
        Assert-FileDigest (Join-Path $skill $name) $record[0].sha256
    }
    "已核对 $expectedRelease 整合包指针、Stu v2 零关闭增删改及原地改名所需的引擎、Pro 长名引擎、源码清单和关键脚本。仅检查磁盘文件，未连接编辑器。$bundle"
}

# 对照采集器搜索路径，只读取程序集名称，不加载厂商代码，不枚举博图会话。
function Get-PublicApiFolders([version]$Api) {
    $portal = if ($Api.Minor) { '15_1' } else { $Api.Major }
    "$programFiles64\Siemens\Automation\Portal V$portal\PublicAPI"
    $key = "HKLM:\SOFTWARE\Siemens\Automation\Openness\$($Api.ToString(2))\PublicAPI"
    if (-not (Test-Path -LiteralPath $key)) { return }
    $keys = @(Get-Item -LiteralPath $key) + @(Get-ChildItem -LiteralPath $key -Recurse -Depth 2)
    foreach ($item in $keys) {
        if ($item.Name -match '\\net(?!48)\d') { continue }
        foreach ($name in @('Siemens.Engineering.Base', 'Siemens.Engineering', 'Path', '')) {
            $path = $item.GetValue($name) -as [string]
            if (-not $path -or -not [IO.Path]::IsPathRooted($path)) { continue }
            if ([IO.File]::Exists($path)) { $path = Split-Path -Parent $path }
            if ([IO.Directory]::Exists($path)) { $path }
        }
    }
}

function Test-ApiAssembly([string]$Directory, [string]$Name, [version]$Api) {
    $dll = "$Directory\$Name.dll"
    if (-not [IO.File]::Exists($dll)) { return $false }
    try {
        $id = [Reflection.AssemblyName]::GetAssemblyName($dll)
        return $id.Name -ceq $Name -and $id.Version.ToString(3) -eq $Api.ToString(3)
    } catch { return $false }
}

function Find-PublicApi([version]$Api, $Locations) {
    $label = if ($Api.Major -eq 14) { 'V14 SP1' } elseif ($Api.Minor) { 'V15.1' } else { "V$($Api.Major)" }
    # 新版 Portal 也可能带有旧版 API。以程序集标识为准，不能只看安装目录。
    $folders = foreach ($installed in $Locations.Keys) {
        if ($installed -lt $Api) { continue }
        foreach ($folder in $Locations[$installed]) {
            if ($folder -match '^(.*\\PublicAPI)(?:\\|$)') { "$($Matches[1])\$label" }
            $folder
        }
    }
    foreach ($folder in ($folders | Select-Object -Unique)) {
        foreach ($dir in @("$folder\net48", $folder)) {
            if ((Test-ApiAssembly $dir 'Siemens.Engineering' $Api) -or
                ((Test-ApiAssembly $dir 'Siemens.Engineering.Base' $Api) -and
                 (Test-ApiAssembly $dir 'Siemens.Engineering.Step7' $Api))) {
                return "$label $dir"
            }
        }
    }
}

Invoke-Diagnostic publicApi 'TIA PublicAPI V14 SP1–V21' WARN '如需在线采集，请安装目标工程对应版本的 Openness PublicAPI。已有导出可离线解析。' {
    $locations = [ordered]@{}
    foreach ($version in '14.0.1','15.0.0','15.1.0','16.0.0','17.0.0','18.0.0','19.0.0','20.0.0','21.0.0') {
        $locations[[version]$version] = @(Get-PublicApiFolders $version)
    }
    $versions = @(foreach ($api in $locations.Keys) { Find-PublicApi $api $locations })
    if (-not $versions) { throw '未找到采集器可用的 V14 SP1–V21 PublicAPI 组件。' }
    $versions -join '，'
}

Invoke-Diagnostic opennessGroup 'Siemens TIA Openness 本地组' WARN '如需连接博图，请由管理员核对当前账户的组成员资格。更改后重新登录。' {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $group = "$env:COMPUTERNAME\Siemens TIA Openness"
        $principal = [Security.Principal.WindowsPrincipal]::new($identity)
        if (-not $principal.IsInRole($group)) { throw "当前登录令牌未包含 $group。" }
        '当前登录令牌已包含此组。未检查采集器应用授权。'
    } finally { $identity.Dispose() }
}

# 同时检查默认目录和卸载信息中的自定义目录，绝不执行卸载命令。
$uninstall = 'Microsoft\Windows\CurrentVersion\Uninstall'
$installed = @(Get-ItemProperty -Path "HKLM:\SOFTWARE\$uninstall\*", "HKLM:\SOFTWARE\WOW6432Node\$uninstall\*", "HKCU:\SOFTWARE\$uninstall\*" -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match 'McgsStu|McgsPro|iFA Evolution' })
$products = @(
    @{ id='mcgsStu'; name='McgsStu'; dir='McgsStu'; exe='Program\McgsSetStu.exe' }
    @{ id='mcgsPro'; name='McgsPro'; dir='McgsPro'; exe='Program\McgsSetPro.exe' }
    @{ id='ifa'; name='iFA Evolution'; dir='Inovance\iFA Evolution'; exe='Bin\iFA.exe' }
)
foreach ($product in $products) {
    Invoke-Diagnostic $product.id $product.name WARN "使用此平台前请确认 $($product.name) 已安装且可读取 $($product.exe)。" {
        $programFiles32 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
        $roots = @("$env:SystemDrive\$($product.dir)", "$programFiles64\$($product.dir)", "$programFiles32\$($product.dir)")
        foreach ($record in $installed) {
            if ($record.DisplayName -notlike "*$($product.name)*") { continue }
            if ($record.InstallLocation) { $roots += $record.InstallLocation }
            if ($record.UninstallString -match '^"?(.+?)\\Program\\') { $roots += $Matches[1] }
        }
        foreach ($dir in ($roots | Select-Object -Unique)) {
            $exe = [IO.Path]::Combine($dir, $product.exe)
            if ([IO.File]::Exists($exe)) { return $exe }
        }
        throw "未在默认位置或安装记录中找到 $($product.exe)。"
    }
}

Invoke-Diagnostic port '127.0.0.1:18765' WARN '请核对监听服务。健康的已有引擎可以复用，其他服务占用时可用启动参数 -Port 指定空闲端口。' {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    $bound = @($listeners | Where-Object { $_.Port -eq 18765 -and $_.Address.ToString() -in '127.0.0.1','0.0.0.0','::' })
    if ($bound) { throw "检测到监听 $($bound -join '，')，未连接服务。" }
    '未发现本机 TCP 监听。'
}

Invoke-Diagnostic collector 'TiaOpennessCollector.exe' FAIL '请恢复发行包内已定版的采集器及其配置文件。不要把 Siemens DLL 复制到输出目录。' {
    $dir = Join-Path $root 'collectors\TiaOpennessCollector\bin\Release\net48'
    $exe = Join-Path $dir 'TiaOpennessCollector.exe'
    Assert-File $exe
    Assert-File "$exe.config"
    $vendor = @(Get-ChildItem -LiteralPath $dir -File -Force -Recurse -Filter 'Siemens.*.dll')
    if ($vendor) { throw "输出目录存在厂商 DLL $($vendor.Name -join '，')" }
    if (-not $spec) { throw "无法加载发行清单。$specError" }
    Assert-FileDigest $exe $spec.CollectorSha256
    "输出目录及子目录无 Siemens DLL，SHA-256 $($spec.CollectorSha256)"
}

Invoke-Diagnostic app 'PlcMcgsSync.App.exe' FAIL '请恢复完整的 WPF Release 目录，包括 EXE、DLL、deps.json 和 runtimeconfig.json。' {
    $base = Join-Path $root 'app\PlcMcgsSync.App\bin\Release\net8.0-windows\PlcMcgsSync.App'
    foreach ($suffix in '.exe','.dll','.deps.json','.runtimeconfig.json') { Assert-File "$base$suffix" }
    foreach ($suffix in '.deps.json','.runtimeconfig.json') { $null = [IO.File]::ReadAllText("$base$suffix") | ConvertFrom-Json }
    if (-not $spec) { throw "无法加载发行清单。$specError" }
    Assert-FileDigest "$base.exe" $spec.AppExeSha256
    $appHash = if ($embedded.desktopRuntime) { $spec.StandaloneAppSha256 } else { $spec.AppSha256 }
    Assert-FileDigest "$base.dll" $appHash
    "$base.exe，EXE SHA-256 $($spec.AppExeSha256)，DLL SHA-256 $appHash"
}

$summary = [ordered]@{ OK = 0; WARN = 0; FAIL = 0 }
foreach ($check in $checks) { $summary[$check.status]++ }
$result = [ordered]@{
    schema = 'PlcMcgsSync.Doctor/v1'
    generatedUtc = [DateTime]::UtcNow.ToString('o')
    root = $root
    ok = $summary.FAIL -eq 0
    summary = $summary
    embedded = $embedded
    checks = $checks
}
if ($Json -or $ReportOut) { $output = $result | ConvertTo-Json -Depth 5 }
if ($ReportOut) {
    $target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ReportOut)
    if ([IO.Path]::GetExtension($target) -ne '.json') { throw '请将 -ReportOut 指向 .json 报告文件。' }
    if ([IO.File]::Exists($target)) {
        $old = [IO.File]::ReadAllText($target) | ConvertFrom-Json
        if ($old.schema -ne $result.schema) { throw "拒绝覆盖非 Doctor 报告文件 $target" }
    }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
    [IO.File]::WriteAllText($target, $output, [Text.UTF8Encoding]::new($false))
}
if ($Json) { Write-Output $output }
else {
    foreach ($check in $checks) {
        Write-Output ("[{0}] {1}  {2}" -f $check.status, $check.name, $check.detail)
        if ($check.suggestion) { Write-Output "    建议  $($check.suggestion)" }
    }
    Write-Output "合计  OK $($summary.OK)  WARN $($summary.WARN)  FAIL $($summary.FAIL)"
}
if (-not $result.ok) { exit 1 }
exit 0
