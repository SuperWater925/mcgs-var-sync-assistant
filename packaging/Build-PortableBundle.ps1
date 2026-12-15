#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()][string]$OutDir = (Join-Path ([IO.Path]::GetTempPath()) 'PlcMcgsSync-Portable'),
    [switch]$Zip,
    [switch]$Force,
    [switch]$Standalone,
    [string]$BridgeStagingDir
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$collector = 'collectors/TiaOpennessCollector/bin/Release/net48'
$app = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows'
$appFiles = @('exe','dll','deps.json','runtimeconfig.json') | ForEach-Object { "$app/PlcMcgsSync.App.$_" }
$requirements = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'Portable-Requirements.psd1')
$fixedHash = $requirements.CollectorSha256
$desktopHash = $requirements.AppSha256
if ($Standalone) {
    if ($PSVersionTable.PSVersion.Major -lt 7) { throw '全内置构建需要 PowerShell 7，使用绿色版仅需 Windows PowerShell 5.1。' }
    if ([string]::IsNullOrWhiteSpace($BridgeStagingDir)) { throw '全内置构建需要 -BridgeStagingDir。' }
    $desktopHash = $requirements.StandaloneAppSha256
} elseif ($BridgeStagingDir) { throw '仅 -Standalone 模式可以指定 -BridgeStagingDir。' }
$requiredEngineModules = $requirements.RequiredEngineModules
$verifier = Join-Path $PSScriptRoot 'Verify-Bundle.ps1'

# 兼容既有构建回执中的基础文件分组。这些路径也属于完整必需清单。
$baseEngineFiles = @(
    'engine/__init__.py'
    'engine/bridge_paths.py'
    'engine/cli.py'
    'engine/server.py'
    'engine/adapters/__init__.py'
    'engine/adapters/plc/__init__.py'
    'engine/adapters/plc/base.py'
    'engine/adapters/plc/simaticml.py'
    'engine/adapters/plc/tia_portal.py'
    'engine/adapters/hmi/__init__.py'
    'engine/adapters/hmi/base.py'
    'engine/adapters/hmi/mcgs_stu.py'
    'engine/adapters/hmi/mcgs_stu_bridge.py'
    'engine/core/__init__.py'
    'engine/core/diff_engine.py'
    'engine/core/naming.py'
    'engine/core/orchestrator.py'
    'engine/core/registry_db.py'
    'engine/core/rollback.py'
    'engine/core/watcher.py'
    'engine/ir/__init__.py'
    'engine/ir/models.py'
)

# Windows 解压时会拼接用户目录。该上限按 UTF-16 单元计，仅约束落盘的外层成员。
function Assert-RelativePathLength([string]$Relative) {
    if ($Relative.Length -gt 120) { throw "发行包相对路径超过 120 字符 $Relative" }
}

function Assert-AppMarkers([string]$Dll, [string]$ExpectedHash = $requirements.AppSha256) {
    # 只读字节。标识符位于元数据中，字符串常量可能是未对齐的 UTF-16LE。
    $bytes = [IO.File]::ReadAllBytes($Dll)
    $symbols = [Text.Encoding]::UTF8.GetString($bytes)
    foreach ($caption in $requirements.AppWordingMarkers) {
        if (-not $symbols.Contains($caption)) { throw "桌面端缺少新版界面文字 $caption，停止打包 $Dll" }
    }
    foreach ($marker in $requirements.AppInterfaceMarkers) {
        if (-not $symbols.Contains($marker)) { throw "桌面端缺少新版接口标记 $marker，停止打包 $Dll" }
    }
    $aligned = [Text.Encoding]::Unicode.GetString($bytes)
    $shifted = [Text.Encoding]::Unicode.GetString($bytes, 1, $bytes.Length - 1)
    foreach ($marker in $requirements.AppStringMarkers) {
        if (-not $aligned.Contains($marker) -and -not $shifted.Contains($marker)) {
            throw "桌面端缺少托盘或偏好设置标记 $marker，停止打包 $Dll"
        }
    }
    foreach ($marker in 'DemoEngine','--demo') {
        if ($symbols.Contains($marker) -or $aligned.Contains($marker) -or $shifted.Contains($marker)) {
            throw "桌面端包含已废弃的标记 $marker，停止打包 $Dll"
        }
    }
    $exe = [IO.Path]::ChangeExtension($Dll, '.exe')
    if ((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne $requirements.AppExeSha256) {
        throw "桌面端 EXE 与定版 SHA-256 不符，停止打包 $exe"
    }
    if ((Get-FileHash -LiteralPath $Dll -Algorithm SHA256).Hash -ne $ExpectedHash) {
        throw "桌面端 DLL 与定版 SHA-256 不符，停止打包 $Dll"
    }
}

function Assert-AppRelease {
    # 固定从标准 Release 目录取四件套，禁止通过联接或符号链接改指其它构建。
    $dir = $root
    foreach ($part in $app.Split('/')) {
        $dir = Join-Path $dir $part
        if (-not [IO.Directory]::Exists($dir) -or
            ([IO.File]::GetAttributes($dir) -band [IO.FileAttributes]::ReparsePoint)) {
            throw "缺少标准 Release 目录或存在重解析点 $dir"
        }
    }
    foreach ($file in $appFiles) {
        $entry = [IO.FileInfo]::new((Join-Path $root $file))
        if (-not $entry.Exists -or $entry.Length -eq 0 -or
            ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "缺少标准 Release 运行文件、文件为空或为链接 $file"
        }
    }
    $base = Join-Path $dir 'PlcMcgsSync.App'
    Assert-AppMarkers "$base.dll"
    $runtime = [IO.File]::ReadAllText("$base.runtimeconfig.json") | ConvertFrom-Json
    $deps = [IO.File]::ReadAllText("$base.deps.json") | ConvertFrom-Json
    if ($runtime.runtimeOptions.tfm -ne 'net8.0' -or
        'Microsoft.WindowsDesktop.App' -notin $runtime.runtimeOptions.frameworks.name -or
        $deps.runtimeTarget.name -notlike '.NETCoreApp,Version=v8.0*') {
        throw "标准 Release 目录中的配置与 .NET 8 桌面端不符 $dir"
    }
}

function Assert-Collector([string]$Base) {
    $directory = Join-Path $Base $collector
    $exe = Join-Path $directory 'TiaOpennessCollector.exe'
    if ((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne $fixedHash) {
        throw "采集器 SHA-256 与定版不符，停止打包。请核对 $exe"
    }
    if (Get-ChildItem -LiteralPath $directory -File -Force -Recurse -Filter 'Siemens.*.dll') {
        throw "采集器输出目录混入 Siemens DLL，停止打包。请核对 $directory"
    }
}

function Get-EngineSource([string]$Path) {
    foreach ($entry in Get-ChildItem -LiteralPath $Path -Force) {
        if ($entry.Name -in @('__pycache__', 'state', '.smoke', '.tmp', '.snapshots', '.venv', 'logs') -or
            $entry.Name -like '*.sqlite3*' -or $entry.Name -like '*.state' -or
            $entry.Name.StartsWith('.')) { continue }
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "引擎目录包含不应随包分发的链接 $($entry.FullName)"
        }
        if ($entry.PSIsContainer) { Get-EngineSource $entry.FullName }
        else {
            $relative = $entry.FullName.Substring($root.Length + 1).Replace('\', '/')
            if ($entry.Extension -eq '.py' -or $relative -cin $requiredEngineModules) { $relative }
        }
    }
}

function Assert-Package([string]$Path) {
    $result = (& $verifier -BundleRoot $Path -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $result.ok) {
        throw "校验未通过，保留原目录 $Path。$($result.errors -join '，')"
    }
}

function New-PackageZip([string]$FileName) {
    $archive = [IO.Compression.ZipFile]::Open($FileName, [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($relative in @($records.path) + 'bundle-manifest.json') {
            $file = Join-Path $stage $relative
            [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile(
                $archive, $file, $relative, [IO.Compression.CompressionLevel]::Optimal)
        }
    } finally { $archive.Dispose() }
}

# -Force 可更新完整的旧发行包，不能清空用户目录或已经产生台账的工作副本。
function Assert-Output {
    if (Test-Path -LiteralPath $destination) {
        $old = Get-Item -LiteralPath $destination -Force
        if (-not $old.PSIsContainer -or ($old.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "输出目标须为普通目录 $destination"
        }
        if (Get-ChildItem -LiteralPath $destination -Force) {
            if (-not $Force) { throw '输出目录已有文件。请选择新目录或用 -Force 更新已校验的旧包。' }
            if (-not [IO.File]::Exists((Join-Path $destination 'bundle-manifest.json'))) {
                throw '目标目录不是本工具的发行包，已保留原内容。'
            }
            Assert-Package $destination
        }
    }
    if ($Zip -and (Test-Path -LiteralPath $zipPath)) {
        if (-not $Force) { throw "ZIP 已存在 $zipPath，请选择新路径或传 -Force。" }
        $previous = [IO.Compression.ZipFile]::OpenRead($zipPath)
        try {
            if (-not $previous.GetEntry('bundle-manifest.json') -or -not $previous.GetEntry('Verify-Bundle.ps1')) {
                throw "拒绝覆盖不属于本工具的 ZIP $zipPath"
            }
        } finally { $previous.Dispose() }
    }
}

$provider = $null
$drive = $null
$resolved = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir, [ref]$provider, [ref]$drive)
if ($provider.Name -ne 'FileSystem' -or [string]::IsNullOrWhiteSpace($OutDir)) { throw '请选择本地文件夹。' }
$destination = [IO.Path]::GetFullPath($resolved).TrimEnd('\')
if ($destination.Length -le [IO.Path]::GetPathRoot($resolved).Length -or
    ($root + '\').StartsWith($destination + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw '不能在卷根、源码根或其上级目录生成发行包。'
}
foreach ($sourceTree in @('app','engine','collectors','tests','docs','scripts','bridges')) {
    if (($destination + '\').StartsWith("$root\$sourceTree\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "输出目录不能位于源码树 $sourceTree 中。"
    }
}
$zipPath = "$destination.zip"
if ($Zip) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
}
$engineSources = @(Get-EngineSource (Join-Path $root 'engine'))
foreach ($relative in $engineSources) { Assert-RelativePathLength $relative }
if (-not $requiredEngineModules.Count -or
    @($requiredEngineModules | Sort-Object -Unique).Count -ne $requiredEngineModules.Count -or
    @($baseEngineFiles | Where-Object { $_ -cnotin $requiredEngineModules }).Count) {
    throw '便携包必需模块清单为空、记录重复或缺少基础文件。'
}
$missingModules = @($requiredEngineModules | Where-Object { $_ -cnotin $engineSources })
if ($missingModules.Count) { throw "缺少必需引擎模块，停止打包。$($missingModules -join '，')" }
# 新增源码也要经过逐项缺件测试，不能只靠递归收集就进入发行包。
$unlisted = @($engineSources | Where-Object { $_ -cnotin $requiredEngineModules })
if ($unlisted.Count) { throw "发现未列入必需清单的引擎文件，请更新 Portable-Requirements.psd1。$($unlisted -join '，')" }
foreach ($legalFile in 'LICENSE', 'THIRD_PARTY_NOTICES.md') {
    $item = [IO.FileInfo]::new((Join-Path $root $legalFile))
    if (-not $item.Exists -or $item.Length -eq 0 -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "发行包缺少有效的 $legalFile"
    }
}
if ((Get-FileHash -LiteralPath (Join-Path $root 'LICENSE') -Algorithm SHA256).Hash -ne $requirements.LicenseSha256) {
    throw 'LICENSE 与 GNU AGPL-3.0 定版摘要不符。'
}
Assert-Collector $root
Assert-AppRelease
Assert-Output

# 使用白名单保留运行时依赖，避免打入调试符号、工程快照、授权数据和开发工具。
$paths = @(
    "$collector/TiaOpennessCollector.exe"
    "$collector/TiaOpennessCollector.exe.config"
    $requirements.Launchers
    'scripts/Start-PlcMcgsSync.ps1'
    'scripts/Stop-PlcMcgsSync.ps1'
    'packaging/Doctor.ps1'
    'packaging/Portable-Requirements.psd1'
    'packaging/Install-Shortcuts.ps1'
    'packaging/README.md'
    'LICENSE'
    'THIRD_PARTY_NOTICES.md'
    'README.md'
    'docs/ARCHITECTURE_AND_SPEC.md'
    'Verify-Bundle.ps1'
    $engineSources
)
$parent = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination)).FullName
$workName = '.PlcMcgsSync-build-' + [Guid]::NewGuid().ToString('N')
$work = Join-Path $parent $workName
$stage = Join-Path $work 'bundle'
$archivePath = Join-Path $work 'bundle.zip'
$backup = Join-Path $work 'previous'
$backupZip = Join-Path $work 'previous.zip'
$records = [Collections.Generic.List[object]]::new()
$byteCount = [long]0
$preserveWork = $false
$null = New-Item -ItemType Directory -Path $work
try {
    $payload = Join-Path $work 'payload'
    if ($Standalone) {
        & "$PSScriptRoot\New-StandalonePayload.ps1" -WorkDir $work -DesktopPath $app -BridgeStagingDir $BridgeStagingDir
        $paths += @(Get-ChildItem -LiteralPath $payload -Recurse -Force -File | ForEach-Object {
            $_.FullName.Substring($payload.Length + 1).Replace('\','/')
        })
    } else {
        $paths += $appFiles
    }
    $longest = 'bundle-manifest.json'
    foreach ($path in $paths) {
        Assert-RelativePathLength $path
        if ($path.Length -gt $longest.Length) { $longest = $path }
    }
    foreach ($path in ($paths | Sort-Object)) {
        $source = if ($path -eq 'Verify-Bundle.ps1') { $verifier }
            elseif ($path -cin $requirements.Launchers) { Join-Path $PSScriptRoot "launchers/$path" }
            elseif ($Standalone -and $path -match '^(app|runtime|bridges)/') { Join-Path $payload $path }
            else { Join-Path $root $path }
        $target = Join-Path $stage $path
        $inputFile = Get-Item -LiteralPath $source -Force
        if ($inputFile.Length -le 0 -and $inputFile.Name -notin '__init__.py','py.typed') { throw "文件为空 $source" }
        if ($inputFile.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "拒绝打包链接 $source" }
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
        [IO.File]::Copy($source, $target, $false)
        $length = [IO.FileInfo]::new($target).Length
        $hash = (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash
        if ($hash -ne (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash) {
            throw "复制期间源文件发生变化 $source"
        }
        $records.Add([pscustomobject]@{path = $path; bytes = $length; sha256 = $hash})
        $byteCount += $length
    }
    Assert-Collector $stage
    Assert-AppMarkers (Join-Path $stage "$app/PlcMcgsSync.App.dll") $desktopHash
    $manifest = [ordered]@{
        schema = 'PlcMcgsSync.portable/v1'
        standalone = $Standalone.IsPresent
        generatedUtc = [DateTime]::UtcNow.ToString('o')
        fileCount = $records.Count
        totalBytes = $byteCount
        files = $records.ToArray()
    }
    $manifestPath = Join-Path $stage 'bundle-manifest.json'
    [IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))
    Assert-Package $stage
    if ($Zip) { New-PackageZip $archivePath }
    Assert-Collector $root

    # 同一父目录内完成替换。发生冲突时恢复原包，恢复失败则保留备份路径。
    Assert-Output
    $published = $false
    try {
        if ([IO.Directory]::Exists($destination)) { [IO.Directory]::Move($destination, $backup) }
        if ($Zip -and [IO.File]::Exists($zipPath)) { [IO.File]::Move($zipPath, $backupZip) }
        [IO.Directory]::Move($stage, $destination)
        $published = $true
        if ($Zip) { [IO.File]::Move($archivePath, $zipPath) }
    } catch {
        $preserveWork = $true
        try {
            if ($published) { [IO.Directory]::Move($destination, $stage) }
            if ([IO.Directory]::Exists($backup)) { [IO.Directory]::Move($backup, $destination) }
            if ([IO.File]::Exists($backupZip)) { [IO.File]::Move($backupZip, $zipPath) }
            $preserveWork = $false
        } catch { throw "还原未完成，请保留并核对 $work。$($_.Exception.Message)" }
        throw
    }
    $summary = [ordered]@{
        outDir = $destination
        longestRelativePath = $longest
        maxRelativeLength = $longest.Length
        fileCount = $records.Count
        totalBytes = $byteCount
        collectorSha256 = $fixedHash
        licenseSha256 = $requirements.LicenseSha256
        requiredEngineModules = $requiredEngineModules
        pythonSources = @($engineSources -cmatch '\.py$').Count
        baseEngineFiles = $baseEngineFiles
        appDriverApiMarkers = $true
        appReleaseMarkersVerified = $true
        appWordingMarkersVerified = $true
        appExeSha256 = $requirements.AppExeSha256
        standalone = $Standalone.IsPresent
        appSha256 = $desktopHash
        appNotificationMarkersVerified = $true
        appAlwaysOnTopMarkersVerified = $true
        manifestSha256 = (Get-FileHash -LiteralPath (Join-Path $destination 'bundle-manifest.json')).Hash
    }
    if ($Zip) {
        $summary.zip = $zipPath
        $summary.zipBytes = [IO.FileInfo]::new($zipPath).Length
        $summary.zipSha256 = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash
    }
    [pscustomobject]$summary
} finally {
    if (-not $preserveWork) {
        $scratch = Get-Item -LiteralPath $work -Force
        if ($scratch.Parent.FullName -ne $parent -or $scratch.Name -ne $workName -or
            ($scratch.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "临时目录身份不符，保留 $work"
        }
        Remove-Item -LiteralPath $scratch.FullName -Force -Recurse
    }
}
