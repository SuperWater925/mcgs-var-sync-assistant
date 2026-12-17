#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()][string]$BundleRoot = $PSScriptRoot,
    [switch]$Strict,
    [ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ManifestSha256,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$collectorPath = 'collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe'
$requirementsPath = 'packaging/Portable-Requirements.psd1'
$errorsFound = [Collections.Generic.List[string]]::new()
$expected = @{}
$verified = 0
$verifiedPython = 0
$verifiedCollector = $null
$longest = 'bundle-manifest.json'
$standalone = $false
$ignored = 0
$bytes = [long]0

function Assert-RelativeName([string]$Path) {
    if (-not $Path -or $Path -match '(^|/)\.{0,2}(/|$)|[ .](/|$)|[:\\\x00-\x1f<>|?*"]|(^|/)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$|/)') {
        throw "无效的相对路径 $Path"
    }
}

function Test-RuntimeData([string]$Name) {
    return $Name -match '^(?:engine/(?:state|logs)|logs)(?:/|$)|^(?:engine/)?[^/]+\.log(?:\.\d+)?$'
}

# 只在内存中逐项校验内包。发布脱敏记录保留 DLL 所绑定的原始清单。
function Assert-ProSourceArchive([string]$Directory) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $contract = Join-Path $Directory 'source-and-dependency-manifest.json'
    $source = [IO.File]::ReadAllText($contract) | ConvertFrom-Json
    $members = @{}
    foreach ($row in $source.sources) { $members.Add("sources/$($row.name)", $row.sha256) }
    foreach ($row in $source.owned_artifacts) { $members.Add("artifacts/$($row.task_relative_file)", $row.sha256) }
    $public = Join-Path $Directory 'pro-source-public.json'
    if ([IO.File]::Exists($public)) {
        $redactions = [IO.File]::ReadAllText($public) | ConvertFrom-Json
        if ($redactions.schema -ne 'mcgs-public-proof/v1' -or
            $redactions.source_manifest_sha256 -ne (Get-FileHash -LiteralPath $contract).Hash) {
            throw 'Pro 脱敏记录与源码清单不符。'
        }
        $seen = @{}
        foreach ($row in $redactions.files) {
            $seen.Add($row.path,$true)
            if ($row.path -notmatch '^artifacts/.+\.json$' -or -not $members.ContainsKey($row.path) -or
                $members[$row.path] -ne $row.origin_sha256) { throw "无效的 Pro 脱敏记录 $($row.path)" }
            $members[$row.path] = $row.sha256
        }
    }
    $zip = [IO.Compression.ZipFile]::OpenRead((Join-Path $Directory 'pro-source-pack.zip'))
    try {
        foreach ($entry in $zip.Entries) {
            $name = $entry.FullName
            Assert-RelativeName $name
            if (-not $members.ContainsKey($name)) { throw "Pro 内包存在重复或未声明的文件 $name" }
            $stream = $entry.Open()
            $sha = [Security.Cryptography.SHA256]::Create()
            try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
            finally { $sha.Dispose(); $stream.Dispose() }
            if ($actual -ne $members[$name]) { throw "Pro 内包 SHA-256 不符 $name" }
            $members.Remove($name)
        }
        if ($members.Count) { throw "Pro 内包未包含全部清单文件 $($members.Keys -join '，')" }
    } finally { $zip.Dispose() }
}

# 仅在外层文件已逐一校验后读取内部声明，不运行所选包中的脚本、Python 或 DLL。
function Assert-BridgeContracts([string]$Skill, $Records) {
    $index = @{}
    foreach ($item in $Records) { $index[$item.path] = $item.sha256 }
    function Read-Contract([string]$Relative) {
        Assert-RelativeName $Relative
        if (-not $index.ContainsKey($Relative)) { throw "缺少组件清单 $Relative" }
        [IO.File]::ReadAllText((Join-Path $root $Relative)) | ConvertFrom-Json
    }
    function Assert-Component([string]$Relative, [string]$Hash) {
        Assert-RelativeName $Relative
        if (-not $index.ContainsKey($Relative) -or $index[$Relative] -ne $Hash) {
            throw "组件声明与外层清单不一致 $Relative"
        }
    }
    $location = Read-Contract "$Skill/turnkey-location.json"
    $bundlePath = "$Skill/$($location.bundle_root)"
    $bundleInfo = Read-Contract "$bundlePath/bundle.json"
    if ($bundleInfo.portable -ne $true -or -not $location.release -or $bundleInfo.release -cne $location.release) {
        throw '便携桥接位置与发行描述不一致。'
    }
    $transport = "$bundlePath/$($bundleInfo.bridge_artifacts)"
    $shared = Read-Contract "$transport/portable-bridge-manifest.json"
    if (-not $shared.contract -or $shared.identity.release -cne $shared.contract) { throw '桥接协议不一致。' }
    $components = @{}
    foreach ($row in $shared.artifacts) {
        $components.Add($row.file,$true)
        Assert-Component "$transport/$($row.file)" $row.sha256
    }
    foreach ($key in 'client_file','bridge_file','hook_file') {
        if (-not $components.ContainsKey($shared.identity.$key)) { throw "缺少桥接构件 $key" }
    }
    $proFile = "$bundlePath/$($bundleInfo.business_engine)"
    $stuFile = "$bundlePath/$($bundleInfo.business_engines.stu)"
    Assert-Component $proFile $location.packaged_engine_sha256
    Assert-Component $stuFile $location.stu_engine_sha256
    $pro = Read-Contract ($proFile.Substring(0,$proFile.LastIndexOf('/') + 1) + 'portable-engine-manifest.json')
    $stu = Read-Contract ($stuFile.Substring(0,$stuFile.LastIndexOf('/') + 1) + 'stu-engine-manifest.json')
    if ($pro.file -ne [IO.Path]::GetFileName($proFile) -or $stu.file -ne [IO.Path]::GetFileName($stuFile) -or
        $stu.family -ne 'stu' -or -not $stu.sources) { throw '业务引擎声明的文件名或来源不一致。' }
    Assert-Component $proFile $pro.sha256
    Assert-Component $stuFile $stu.sha256
    $inputs = @{
        source_manifest_sha256 = 'delivery/source/source-and-dependency-manifest.json'
        source_catalog_sha256 = 'abi-adapter/catalogs/source-addresses.json'
    }
    foreach ($key in $inputs.Keys) {
        if ($pro.$key -ne $location.source_contract.$key) { throw "Pro 来源声明不一致 $key" }
        Assert-Component "$Skill/assets/pro-native-bridge/$($inputs[$key])" $pro.$key
    }
    $sources = @{}
    foreach ($row in $stu.sources) {
        $sources.Add($row.file,$true)
        Assert-Component "$Skill/$($row.file)" $row.sha256
    }
}

function Get-ContentDigest([IO.FileInfo]$Entry) {
    $stream = $Entry.OpenRead()
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '')
    } finally { $sha.Dispose(); $stream.Dispose() }
}

# 只对实际枚举出的本地文件求哈希。不使用清单提供的路径打开文件。
function Get-PackageFile([string]$Directory) {
    # Windows PowerShell 5.1 的文件系统提供程序可能会截短深目录，用 .NET 逐层检查。
    foreach ($item in [IO.DirectoryInfo]::new($Directory).EnumerateFileSystemInfos()) {
        $name = $item.FullName.Substring($root.Length + 1).Replace('\', '/')
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and
            (Get-Item -LiteralPath $item.FullName -Force).LinkType -in 'SymbolicLink','Junction') {
            throw "包内路径重定向到其他位置 $name"
        }
        if (Test-RuntimeData $name) {
            if ($Strict) { throw "发行目录含运行数据，已保留 $name" }
            $script:ignored++
            continue
        }
        if ($item -is [IO.DirectoryInfo]) { Get-PackageFile $item.FullName }
        else { $item }
    }
}

try {
    # 总是使用与校验器同一发行版的纯数据清单，不能由 -BundleRoot 提供代码。
    $specFile = Join-Path $PSScriptRoot 'Portable-Requirements.psd1'
    if (-not [IO.File]::Exists($specFile)) { $specFile = Join-Path $PSScriptRoot $requirementsPath }
    if (-not [IO.File]::Exists($specFile) -or
        (Get-Item -LiteralPath $specFile -Force).LinkType -in 'SymbolicLink','Junction') {
        throw "缺少可信的便携包必要项定义 $requirementsPath"
    }
    $spec = Import-PowerShellDataFile -LiteralPath $specFile
    $folder = Get-Item -LiteralPath $BundleRoot -Force
    if (-not $folder.PSIsContainer) { throw '请选择解压目录。' }
    $root = $folder.FullName.TrimEnd('\')
    $manifestPath = Join-Path $root 'bundle-manifest.json'
    $files = @(Get-PackageFile $root)
    if ($ManifestSha256 -and (Get-FileHash -LiteralPath $manifestPath).Hash -ne $ManifestSha256) {
        throw '构建回执与发行清单的 SHA-256 不符。'
    }
    $manifest = [IO.File]::ReadAllText($manifestPath) | ConvertFrom-Json
    if ($manifest.schema -cne 'PlcMcgsSync.portable/v1' -or $manifest.files -isnot [array] -or
        $manifest.fileCount -ne $manifest.files.Count -or $manifest.files.Count -lt 1) {
        throw '清单格式或文件计数错误。'
    }
    if ($manifest.PSObject.Properties['standalone']) {
        if ($manifest.standalone -isnot [bool]) { throw '发行类型字段格式错误。' }
        $standalone = $manifest.standalone
    }
    foreach ($record in $manifest.files) {
        $relative = $record.path
        if ($relative -isnot [string] -or $relative -match '(^|/)(\.{0,2})(/|$)|[:\\\x00-\x1f]' -or
            $relative -eq 'bundle-manifest.json' -or $expected.ContainsKey($relative) -or
            $record.sha256 -notmatch '^[a-f0-9]{64}$' -or $record.bytes -notmatch '^\d+$') {
            throw "清单中存在异常或重复记录 $relative"
        }
        Assert-RelativeName $relative
        if ((Test-RuntimeData $relative) -or $relative -match '(^|/)(?:__pycache__|\.git|\.venv)/|\.(?:pyc|pyo|pdb|mcp|mcs|(?:ap|zap|als|ams)\d+(?:_\d+)?)$|\.sqlite3(?:-|$)') {
            throw "发行清单含运行数据、工程或调试文件 $relative"
        }
        if ($relative.Length -gt $longest.Length) { $longest = $relative }
        $expected[$relative] = $record
        $bytes += [long]$record.bytes
    }
    if ($bytes -ne $manifest.totalBytes) { throw '清单总字节数不匹配。' }
    $modules = @($manifest.engineModules)
    $moduleIndex = @{}
    foreach ($module in $modules) {
        if ($module -notlike 'engine/*' -or [IO.Path]::GetExtension($module) -notin $spec.EngineExtensions) {
            throw "无效的引擎源码类型 $module"
        }
        $moduleIndex.Add($module,$true)
    }
    foreach ($entry in $spec.EngineEntryPoints) {
        if (-not $moduleIndex.ContainsKey($entry)) { throw "缺少引擎入口 $entry" }
    }
    $apps = @($expected.Keys -match '^app/PlcMcgsSync\.App/bin/Release/net\d+\.\d+(?:-windows[\d.]*)?/PlcMcgsSync\.App\.exe$')
    if ($apps.Count -ne 1) { throw '未找到唯一的桌面应用入口。' }
    $appBase = $apps[0].Substring(0, $apps[0].Length - 4)
    $appDir = $appBase.Substring(0, $appBase.LastIndexOf('/') + 1)
    $required = @(
        $collectorPath
        "$collectorPath.config"
        "$appBase.exe"
        "$appBase.dll"
        "$appBase.deps.json"
        "$appBase.runtimeconfig.json"
        'Verify-Bundle.ps1'
        $requirementsPath
        'packaging/Portable-Inventory.ps1'
        'packaging/Doctor.ps1'
        'packaging/Install-Shortcuts.ps1'
        'scripts/Start-PlcMcgsSync.ps1'
        'scripts/Stop-PlcMcgsSync.ps1'
        'LICENSE'
        'THIRD_PARTY_NOTICES.md'
        'README.md'
        'packaging/README.md'
        'docs/ARCHITECTURE_AND_SPEC.md'
        $modules
        $spec.Launchers
    )
    if ($standalone) {
        $bridge = 'bridges/mcgs-engineering'
        $sourceDir = "$bridge/assets/pro-native-bridge/delivery/source"
        $required += @("$sourceDir/pro-source-pack.zip","$sourceDir/source-and-dependency-manifest.json",
            "$bridge/turnkey-location.json","$bridge/LICENSE",
            'runtime/python/python.exe',"$($appDir)hostfxr.dll","$($appDir)coreclr.dll","$($appDir)PresentationFramework.dll")
        if (@($expected.Keys -like "$sourceDir/sources/*").Count -or @($expected.Keys -like "$sourceDir/artifacts/*").Count -or
            -not @($expected.Keys -match '^runtime/python/python3\d+\w*\._pth$').Count) {
            throw 'Pro 内包与散文件混用，或缺少嵌入式 Python 模块路径。'
        }
    }
    foreach ($name in $required) {
        if (-not $expected.ContainsKey($name)) { throw "清单缺少必要项 $name" }
        if (-not [long]$expected[$name].bytes -and ($name -notin $modules -or $name -in $spec.EngineEntryPoints)) {
            throw "必要文件为空 $name"
        }
    }
    if ($standalone -and $expected['LICENSE'].sha256 -ne $expected["$bridge/LICENSE"].sha256) {
        throw '桥接与应用的许可证内容不一致。'
    }
    foreach ($relative in $expected.Keys) {
        if ($standalone -and ($relative.StartsWith($appDir,[StringComparison]::OrdinalIgnoreCase) -or
            $relative -match '^(?:runtime/python|bridges/mcgs-engineering)/')) { continue }
        if ($relative -notin $required) { throw "清单含未列入发行范围的文件 $relative" }
    }
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($root.Length + 1).Replace('\', '/')
        if ($file.Name -like 'Siemens.*.dll') { throw "发行包混入 Siemens DLL $relative" }
        if ($relative -eq 'bundle-manifest.json') { continue }
        if (-not $expected.ContainsKey($relative)) {
            $errorsFound.Add("清单外文件 $relative")
            continue
        }
        $record = $expected[$relative]
        $expected.Remove($relative)
        if ($file.Length -ne $record.bytes) {
            $errorsFound.Add("字节数不符 $relative")
        } elseif ((Get-ContentDigest $file) -ne $record.sha256) {
            $errorsFound.Add("SHA-256 不符 $relative")
        } else {
            if ($relative -eq $collectorPath) { $verifiedCollector = $record.sha256.ToUpperInvariant() }
            $verified++
            if ($relative -match '^engine/.+\.py$') { $verifiedPython++ }
        }
    }
    foreach ($name in $expected.Keys) { $errorsFound.Add("缺失文件 $name") }
    if (-not $errorsFound.Count -and $standalone) {
        Assert-BridgeContracts $bridge $manifest.files
        Assert-ProSourceArchive (Join-Path $root $sourceDir)
    }
} catch {
    $errorsFound.Add($_.Exception.Message)
}

$result = [ordered]@{
    ok = $errorsFound.Count -eq 0
    verified = $verified
    verifiedPython = $verifiedPython
    collectorSha256 = $verifiedCollector
    maxRelativeLength = $longest.Length
    longestRelativePath = $longest
    standalone = $standalone
    ignoredRuntimeEntries = $ignored
    errors = $errorsFound.ToArray()
}
if ($Json) { $result | ConvertTo-Json -Depth 4 }
elseif ($result.ok) { Write-Host "完整性校验通过，$verified 个文件的长度与 SHA-256 均一致。" }
else {
    foreach ($problem in $errorsFound) { Write-Host $problem -ForegroundColor Red }
    Write-Host "校验失败，共 $($errorsFound.Count) 个问题。" -ForegroundColor Red
}
if (-not $result.ok) { exit 1 }
exit 0
