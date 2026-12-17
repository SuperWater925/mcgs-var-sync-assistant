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
. "$PSScriptRoot\Portable-Inventory.ps1"
$appDir = Get-DesktopOutput $root
$app = $appDir.Substring($root.Length + 1).Replace('\','/')
$appFiles = @('exe','dll','deps.json','runtimeconfig.json') | ForEach-Object { "$app/PlcMcgsSync.App.$_" }
$requirements = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'Portable-Requirements.psd1')
$verifier = Join-Path $PSScriptRoot 'Verify-Bundle.ps1'
if ($Standalone) {
    if (-not $BridgeStagingDir) { throw '全内置构建需要 -BridgeStagingDir。' }
    . "$PSScriptRoot\Portable-AllowList.ps1"
} elseif ($BridgeStagingDir) { throw '仅 -Standalone 模式可以指定 -BridgeStagingDir。' }

function Assert-AppRelease {
    foreach ($relative in $appFiles) {
        $item = Get-Item -LiteralPath (Join-Path $root $relative) -Force
        if (-not $item.Length -or (Test-RedirectedEntry $item)) { throw "无效的桌面端构件 $relative" }
    }
    $base = Join-Path $appDir 'PlcMcgsSync.App'
    $runtime = [IO.File]::ReadAllText("$base.runtimeconfig.json") | ConvertFrom-Json
    $deps = [IO.File]::ReadAllText("$base.deps.json") | ConvertFrom-Json
    if ($runtime.runtimeOptions.tfm -notmatch '^net(\d+\.\d+)' -or [version]$Matches[1] -lt [version]'8.0' -or
        $deps.runtimeTarget.name -notlike ".NETCoreApp,Version=v$($Matches[1])*") {
        throw "桌面端配置与 .NET 运行目标不一致 $appDir"
    }
}

function Assert-Collector([string]$Base) {
    $directory = Join-Path $Base $collector
    if (Get-ChildItem -LiteralPath $directory -File -Force -Recurse -Filter 'Siemens.*.dll') {
        throw "采集器输出目录混入 Siemens DLL，停止打包。请核对 $directory"
    }
}

function Assert-Package([string]$Path) {
    $result = (& $verifier -BundleRoot $Path -Strict -Json) | ConvertFrom-Json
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
        if (-not $old.PSIsContainer -or (Test-RedirectedEntry $old)) {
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
foreach ($sourceTree in @('app','engine','collectors','tests','docs','scripts','bridges','packaging')) {
    if (($destination + '\').StartsWith("$root\$sourceTree\", [StringComparison]::OrdinalIgnoreCase)) {
        throw "输出目录不能位于源码树 $sourceTree 中。"
    }
}
$zipPath = "$destination.zip"
if ($Zip) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
}
$engineSources = @(Get-EngineSource $root $requirements)
foreach ($legalFile in 'LICENSE', 'THIRD_PARTY_NOTICES.md') {
    $item = [IO.FileInfo]::new((Join-Path $root $legalFile))
    if (-not $item.Exists -or -not $item.Length -or (Test-RedirectedEntry $item)) {
        throw "发行包缺少有效的 $legalFile"
    }
}
$bridgeLicense = Join-Path $root 'bridges/mcgs-engineering/LICENSE'
if ([IO.File]::Exists($bridgeLicense) -and
    (Get-FileHash -LiteralPath $bridgeLicense).Hash -ne (Get-FileHash -LiteralPath (Join-Path $root 'LICENSE')).Hash) {
    throw '桥接与仓库根目录的许可证内容不一致。'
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
    'packaging/Portable-Inventory.ps1'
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
        $paths += 'packaging/Portable-AllowList.ps1','packaging/Portable-AllowList.json'
        $paths += @(Get-PortablePayloadAllowList -DesktopPath $app)
    } else {
        $paths += $appFiles
    }
    $longest = 'bundle-manifest.json'
    foreach ($path in $paths) {
        if ($path.Length -gt $longest.Length) { $longest = $path }
    }
    foreach ($path in ($paths | Sort-Object)) {
        $source = if ($path -eq 'Verify-Bundle.ps1') { $verifier }
            elseif ($path -cin $requirements.Launchers) { Join-Path $PSScriptRoot "launchers/$path" }
            elseif ($Standalone -and $path -match '^(app|runtime|bridges)/') { Join-Path $payload $path }
            else { Join-Path $root $path }
        $target = Join-Path $stage $path
        $inputFile = Get-Item -LiteralPath $source -Force
        if ($inputFile.Length -le 0 -and $path -in ($appFiles + $engineSources)) { throw "文件为空 $source" }
        if (Test-RedirectedEntry $inputFile) { throw "拒绝打包链接 $source" }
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
    if (Compare-Object $engineSources @(Get-EngineSource $root $requirements)) {
        throw '复制期间引擎源码清单有变化，请重新构建。'
    }
    $hashes = @{}
    foreach ($record in $records) { $hashes[$record.path] = $record.sha256 }
    $manifest = [ordered]@{
        schema = 'PlcMcgsSync.portable/v1'
        standalone = $Standalone.IsPresent
        generatedUtc = [DateTime]::UtcNow.ToString('o')
        fileCount = $records.Count
        totalBytes = $byteCount
        engineModules = $engineSources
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
        collectorSha256 = $hashes["$collector/TiaOpennessCollector.exe"]
        licenseSha256 = $hashes['LICENSE']
        requiredEngineModules = $engineSources
        pythonSources = @($engineSources -match '\.py$').Count
        appExeSha256 = $hashes["$app/PlcMcgsSync.App.exe"]
        standalone = $Standalone.IsPresent
        appSha256 = $hashes["$app/PlcMcgsSync.App.dll"]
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
            (Test-RedirectedEntry $scratch)) {
            throw "临时目录身份不符，保留 $work"
        }
        Remove-Item -LiteralPath $scratch.FullName -Force -Recurse
    }
}
