#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$Json,
    [ValidateRange(1,65535)][int]$Port = 18765,
    [switch]$PackageOnly,
    [ValidateNotNullOrEmpty()][string]$ReportOut
)

Set-StrictMode -Version 1.0
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$programFiles64 = $env:ProgramW6432
if (-not $programFiles64) { $programFiles64 = $env:ProgramFiles }
. "$PSScriptRoot\Portable-Inventory.ps1"
$appDir = try { Get-DesktopOutput $root -AllowDebug } catch { $null }
$pythonPath = Join-Path $root 'runtime\python\python.exe'
$usesEmbeddedPython = [IO.File]::Exists($pythonPath)
$embedded = [ordered]@{ python = $false; desktopRuntime = $false; bridge = $false }
$repoBridge = Join-Path $root 'bridges\mcgs-engineering'
$hasPointer = [IO.File]::Exists("$repoBridge\turnkey-location.json") -or
              [IO.File]::Exists("$repoBridge\bundle\bundle.json")
$skill = $env:MCGS_ENGINEERING_ROOT
if (-not $skill) { $skill = $repoBridge }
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
    $modules = @(Get-EngineSource $root $spec)
    if ([IO.File]::Exists("$root\bundle-manifest.json") -or [IO.File]::Exists("$root\Verify-Bundle.ps1")) {
        $verified = (& "$root\Verify-Bundle.ps1" -BundleRoot $root -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -or -not $verified.ok) { throw "发行包校验失败 $($verified.errors -join '，')" }
        if ($verified.verifiedPython -ne @($modules -match '\.py$').Count) { throw '引擎源码清单不一致。' }
    }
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
        $pth = @(Get-ChildItem -LiteralPath "$root\runtime\python" -File -Filter 'python3*._pth')
        if (-not $pth.Count) { throw '缺少内置 Python 的相对模块路径配置。' }
        $code += '; import importlib.util; assert importlib.util.find_spec(''engine'') is not None'
    } else {
        $exe = Resolve-EnginePython $root
    }
    $script:diagnosticPython = $exe
    $output = Invoke-PythonProbe $exe $code
    if ($output -notmatch '^(\d+\.\d+\.\d+)\s+(\d+\.\d+\.\d+)$' -or [version]$Matches[1] -lt [version]'3.11') {
        throw "需要 Python 3.11+ 和 sqlite3，检测到 $output $exe"
    }
    $label = '系统'
    if ($usesEmbeddedPython) {
        $label = '内置'
        $embedded.python = $true
    }
    "$label Python $($Matches[1])，SQLite $($Matches[2])，$exe"
}

foreach ($module in 'capstone','PIL') {
    Invoke-Diagnostic $module $module WARN "仅在需要对应桥接功能时为当前解释器安装 $module。" {
        if (-not $diagnosticPython) { throw '未找到可用解释器。' }
        Invoke-PythonProbe $diagnosticPython "import site,sys; sys.path.extend(site.getsitepackages()); import $module; print($module.__version__)"
    }
}

Invoke-Diagnostic desktopRuntime '.NET 8+ Windows Desktop Runtime' FAIL '请重新完整解压绿色版，或安装 x64 版 .NET 8+ Windows Desktop Runtime 并检查 DOTNET_ROOT 设置。' {
    $config = [IO.File]::ReadAllText("$appDir\PlcMcgsSync.App.runtimeconfig.json") | ConvertFrom-Json
    $included = $config.runtimeOptions.includedFrameworks
    if ($included -or [IO.File]::Exists("$appDir\hostfxr.dll")) {
        foreach ($framework in 'Microsoft.NETCore.App','Microsoft.WindowsDesktop.App') {
            $entry = @($included | Where-Object { $_.name -eq $framework })
            if ($entry.Count -ne 1 -or [version]$entry[0].version -lt [version]'8.0') { throw "内置 $framework 版本声明缺失或低于 8.0。" }
        }
        foreach ($dll in 'hostfxr','hostpolicy','coreclr','System.Private.CoreLib','PresentationCore','PresentationFramework','WindowsBase','System.Windows.Forms') {
            Assert-File "$appDir\$dll.dll"
        }
        if ([Diagnostics.FileVersionInfo]::GetVersionInfo("$appDir\coreclr.dll").FileMajorPart -lt 8) {
            throw '内置 coreclr.dll 主版本不符。'
        }
        $embedded.desktopRuntime = $true
        return "内置 .NET $($entry[0].version) Windows Desktop Runtime（win-x64 自包含），$appDir"
    }
    $base = $env:DOTNET_ROOT_X64
    if (-not $base) { $base = $env:DOTNET_ROOT }
    if (-not $base) {
        $base = Get-ItemPropertyValue 'HKLM:\SOFTWARE\WOW6432Node\dotnet\Setup\InstalledVersions\x64' -Name InstallLocation -ErrorAction SilentlyContinue
    }
    if (-not $base) { $base = Join-Path $programFiles64 'dotnet' }
    $desktop = Join-Path $base 'shared\Microsoft.WindowsDesktop.App'
    $core = Join-Path $base 'shared\Microsoft.NETCore.App'
    $versions = @(Get-ChildItem -LiteralPath $desktop -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d+\.\d+\.\d+$' -and [version]$_.Name -ge [version]'8.0' -and [IO.File]::Exists("$($_.FullName)\PresentationFramework.dll") } |
        Sort-Object { [version]$_.Name } -Descending)
    $runtime = @(Get-ChildItem -LiteralPath $core -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d+\.\d+\.\d+$' -and [version]$_.Name -ge [version]'8.0' -and [IO.File]::Exists("$($_.FullName)\coreclr.dll") })
    if (-not $versions -or -not $runtime) { throw "$base 缺少 Microsoft.WindowsDesktop.App 8.0+ 或 Microsoft.NETCore.App 8.0+。" }
    $versions[0].FullName
}

Invoke-Diagnostic netFramework '.NET Framework 4.8' FAIL '请安装或启用 .NET Framework 4.8 或更高版本。' {
    # https://learn.microsoft.com/dotnet/framework/install/how-to-determine-which-versions-are-installed
    $release = Get-ItemPropertyValue 'HKLM:\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full' -Name Release
    if ($release -lt 528040) { throw "Release $release 低于 4.8 要求。" }
    $version = if ($release -ge 533320) { '4.8.1+' } else { '4.8' }
    "$version，Release $release"
}

Invoke-Diagnostic skill 'mcgs-engineering' WARN '请完整解压绿色版，或将 MCGS_ENGINEERING_ROOT 指向同版源码包的 bridges\mcgs-engineering。' {
    Assert-File "$skill\scripts\tia_manifest_model.py"
    Assert-File "$skill\scripts\plc_export_tia_tags.py"
    if ($usePortableBridge) { return "内置桥接脚本 $skill" }
    $skill
}

$bridgeSeverity = if ($usePortableBridge -or ($usesEmbeddedPython -and -not $env:MCGS_ENGINEERING_ROOT)) { 'FAIL' } else { 'WARN' }
Invoke-Diagnostic turnkey 'Stu + Pro 整合包' $bridgeSeverity '请核对桥接发布清单与对应的业务引擎，或设置 MCGS_ENGINEERING_ROOT。' {
    $locator = Join-Path $skill 'turnkey-location.json'
    Assert-File $locator
    $config = [IO.File]::ReadAllText($locator) | ConvertFrom-Json
    $bundle = [string]$config.bundle_root
    if (-not $bundle) { throw '缺少整合包路径。' }
    if (-not [IO.Path]::IsPathRooted($bundle)) {
        $bundle = [IO.Path]::GetFullPath((Join-Path $skill $bundle))
        if (-not $bundle.StartsWith($skill.TrimEnd('\') + '\',[StringComparison]::OrdinalIgnoreCase)) {
            throw '内置整合包路径越过桥接目录。'
        }
    }
    if ($usePortableBridge) {
        if (-not $embedded.python) { throw '内置 Python 未就绪。' }
        $code = 'from engine.bridge_paths import portable_bundle; bundle = portable_bundle(); assert bundle is not None; print(bundle)'
        $resolved = Invoke-PythonProbe $pythonPath $code
        if (-not $resolved) { throw '内置桥接自检没有返回有效目录。' }
    }
    $meta = [IO.File]::ReadAllText((Join-Path $bundle 'bundle.json')) | ConvertFrom-Json
    if (-not $config.release -or $meta.release -ne $config.release) { throw '整合包与指针的发行标识不一致。' }
    foreach ($component in @(
        @{ file=$meta.business_engine; sha=$config.packaged_engine_sha256; manifest='portable-engine-manifest.json' }
        @{ file=$meta.business_engines.stu; sha=$config.stu_engine_sha256; manifest='stu-engine-manifest.json' }
    )) {
        if (-not $component.file -or $component.file -match '(^|[\\/])\.{0,2}([\\/]|$)|:') { throw '无效的业务引擎相对路径。' }
        $path = Join-Path $bundle $component.file
        Assert-FileDigest $path $component.sha
        $record = [IO.File]::ReadAllText((Join-Path (Split-Path $path -Parent) $component.manifest)) | ConvertFrom-Json
        if ($record.sha256 -ne $component.sha -or $record.file -ne [IO.Path]::GetFileName($path)) {
            throw "业务引擎与自身清单不一致 $path"
        }
    }
    $embedded.bridge = $usePortableBridge
    "已核对 $($config.release) 的 Stu、Pro 引擎和发布清单，未连接编辑器。$bundle"
}

if (-not $PackageOnly) {
# 从文件和安装记录发现版本，只读取程序集标识，不加载厂商代码。
function Get-PublicApiFolders {
    if ($env:TIA_OPENNESS_DIR) { $env:TIA_OPENNESS_DIR }
    foreach ($base in @($programFiles64,[Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) | Where-Object { $_ } | Select-Object -Unique) {
        foreach ($dir in Get-ChildItem -LiteralPath "$base\Siemens\Automation" -Directory -Filter 'Portal*' -ErrorAction SilentlyContinue) {
            Join-Path $dir.FullName 'PublicAPI'
        }
    }
    foreach ($node in 'HKLM:\SOFTWARE','HKLM:\SOFTWARE\WOW6432Node') {
        $base = "$node\Siemens\Automation"
        $keys = @(Get-ChildItem -LiteralPath "$base\Openness" -Recurse -ErrorAction SilentlyContinue)
        $keys += @(Get-Item -Path "$base\_InstalledSW\TIAP*\Global","$node\Siemens\_InstalledSW\TIAP*\Global" -ErrorAction SilentlyContinue)
        foreach ($item in $keys) {
            foreach ($name in 'Siemens.Engineering.Base','Siemens.Engineering','Path','') {
                $path = $item.GetValue($name) -as [string]
                if (-not $path -or -not [IO.Path]::IsPathRooted($path)) { continue }
                if ([IO.File]::Exists($path)) { $path = Split-Path -Parent $path }
                if ([IO.Directory]::Exists("$path\PublicAPI")) { "$path\PublicAPI" }
                elseif ($item.Name -match '\\Openness\\') { $path }
            }
        }
    }
}

Invoke-Diagnostic publicApi 'TIA PublicAPI' WARN '如需在线采集，请安装目标工程对应版本的 Openness PublicAPI。' {
    $versions = @(foreach ($dir in (Get-PublicApiFolders | Sort-Object -Unique)) {
        foreach ($dll in Get-ChildItem -LiteralPath $dir -Filter 'Siemens.Engineering*.dll' -File -Depth 3 -ErrorAction SilentlyContinue) {
            if ($dll.BaseName -notin 'Siemens.Engineering','Siemens.Engineering.Base') { continue }
            try {
                $id = [Reflection.AssemblyName]::GetAssemblyName($dll.FullName)
                if ($id.Name -ne $dll.BaseName) { continue }
                if ($id.Name -like '*.Base') {
                    $step = [Reflection.AssemblyName]::GetAssemblyName("$($dll.DirectoryName)\Siemens.Engineering.Step7.dll")
                    if ($step.Name -ne 'Siemens.Engineering.Step7' -or $step.Version.ToString(2) -ne $id.Version.ToString(2)) { continue }
                }
                "$($id.Version) $($dll.DirectoryName)"
            } catch { continue }
        }
    })
    if (-not $versions) { throw '未找到可用的 TIA PublicAPI 组件。' }
    ($versions | Sort-Object -Unique) -join '，'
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
        foreach ($drive in [IO.DriveInfo]::GetDrives()) {
            if ($drive.DriveType -eq 'Fixed' -and $drive.IsReady) {
                $roots += [IO.Path]::Combine($drive.RootDirectory.FullName, $product.dir)
            }
        }
        $driverEnv = @{mcgsStu='MCGS_STU_DRIVERS';mcgsPro='MCGS_PRO_DRIVERS'}[$product.id]
        if ($driverEnv) {
            $driverDir = [Environment]::GetEnvironmentVariable($driverEnv)
            if ($driverDir) {
                $roots += [IO.Path]::GetFullPath([IO.Path]::Combine($driverDir, '..\..'))
            }
        }
        $names = @([IO.Path]::GetFileName($product.exe))
        if ($product.id -eq 'ifa') { $names += 'iFA接口工具.exe' }
        foreach ($name in $names) {
            $found = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($found) { return $found.Source }
        }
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

Invoke-Diagnostic port "127.0.0.1:$Port" WARN '请核对监听服务。健康的已有引擎可以复用，其他服务占用时可用启动参数 -Port 指定空闲端口。' {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    $bound = @($listeners | Where-Object { $_.Port -eq $Port -and $_.Address.ToString() -in '127.0.0.1','0.0.0.0','::','::1' })
    if ($bound) { throw "检测到监听 $($bound -join '，')，未连接服务。" }
    '未发现本机 TCP 监听。'
}

}

Invoke-Diagnostic collector 'TiaOpennessCollector.exe' FAIL '请恢复发行包内采集器及其配置文件。不要把 Siemens DLL 复制到输出目录。' {
    $dir = Join-Path $root 'collectors\TiaOpennessCollector\bin\Release\net48'
    $exe = Join-Path $dir 'TiaOpennessCollector.exe'
    Assert-File $exe
    Assert-File "$exe.config"
    $vendor = @(Get-ChildItem -LiteralPath $dir -File -Force -Recurse -Filter 'Siemens.*.dll')
    if ($vendor) { throw "输出目录存在厂商 DLL $($vendor.Name -join '，')" }
    if (-not $spec) { throw "无法加载发行清单。$specError" }
    "输出目录及子目录无 Siemens DLL，SHA-256 $((Get-FileHash -LiteralPath $exe).Hash)"
}

Invoke-Diagnostic app 'PlcMcgsSync.App.exe' FAIL '请恢复完整的 WPF Release 目录，包括 EXE、DLL、deps.json 和 runtimeconfig.json。' {
    $base = Join-Path $appDir 'PlcMcgsSync.App'
    foreach ($suffix in '.exe','.dll','.deps.json','.runtimeconfig.json') { Assert-File "$base$suffix" }
    foreach ($suffix in '.deps.json','.runtimeconfig.json') { $null = [IO.File]::ReadAllText("$base$suffix") | ConvertFrom-Json }
    if (-not $spec) { throw "无法加载发行清单。$specError" }
    "$base.exe，EXE SHA-256 $((Get-FileHash -LiteralPath "$base.exe").Hash)，DLL SHA-256 $((Get-FileHash -LiteralPath "$base.dll").Hash)"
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
