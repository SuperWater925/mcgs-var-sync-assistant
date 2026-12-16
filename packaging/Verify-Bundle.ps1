#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()][string]$BundleRoot = $PSScriptRoot,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$collectorPath = 'collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe'
$appBase = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows/PlcMcgsSync.App'
$requirementsPath = 'packaging/Portable-Requirements.psd1'
$errorsFound = [Collections.Generic.List[string]]::new()
$expected = @{}
$verified = 0
$verifiedPython = 0
$verifiedCollector = $null
$longest = 'bundle-manifest.json'
$standalone = $false
$settingsVerified = $false
$bytes = [long]0

# 引擎外的三个目录各有一份定版摘要。修改路径、增删文件或同时修改文件与清单都会触发拦截。
function Assert-Tree([string]$Prefix, $Contract) {
    [string[]]$names = @($expected.Keys | Where-Object { $_.StartsWith($Prefix, [StringComparison]::Ordinal) })
    if ($names.Length -ne $Contract['Count']) { throw "$Prefix 文件数异常，实际 $($names.Length) 项。" }
    [Array]::Sort($names, [StringComparer]::Ordinal)
    $text = [Text.StringBuilder]::new()
    foreach ($name in $names) {
        [void]$text.Append($name.Substring($Prefix.Length)).Append([char]9).Append($expected[$name].sha256.ToUpperInvariant()).Append([char]10)
    }
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $digest = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($text.ToString()))).Replace('-', '')
    } finally { $hash.Dispose() }
    if ($digest -cne $Contract.Sha256) { throw "$Prefix 的路径或文件与定版不符 $digest" }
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
        if ($name.Length -gt 120) { throw "发行包相对路径超过 120 字符 $name" }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "包内不允许链接或重解析点 $($item.FullName)"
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
        ([IO.File]::GetAttributes($specFile) -band [IO.FileAttributes]::ReparsePoint)) {
        throw "缺少可信的便携包必要项定义 $requirementsPath"
    }
    $spec = Import-PowerShellDataFile -LiteralPath $specFile
    # “窗口置顶”分别出现在底栏资源和托盘常量中，不能仅凭一处文案认定设置完备。
    if ('窗口置顶' -cnotin $spec.AppWordingMarkers -or '窗口置顶' -cnotin $spec.AppStringMarkers -or
        'always_on_top' -cnotin $spec.AppStringMarkers -or 'set_Topmost' -cnotin $spec.AppInterfaceMarkers) {
        throw '便携包必要项定义缺少窗口置顶检查。'
    }
    # 旧版桌面程序只使用 PATH，必须同时具备内置 Python 解析、启动和失败诊断逻辑。
    foreach ($name in 'EngineLauncher','ResolvePython','CreateStartInfo','EnsureLocalServiceConnectedAsync','WaitForHealthAsync','ReadErrorTailAsync','IsConnectionRefused') {
        if ($name -cnotin $spec.AppInterfaceMarkers) { throw "便携包定义缺少服务启动接口 $name" }
    }
    foreach ($name in 'runtime','python','python.exe','\Microsoft\WindowsApps\python.exe','-B','-X','utf8','-m','engine.cli','serve','--port') {
        if ($name -cnotin $spec.AppStringMarkers) { throw "便携包定义缺少 Python 路径或启动参数 $name" }
    }
    if ('engine/bridge_paths.py' -cnotin $spec.RequiredEngineModules) {
        throw '必要项定义缺少引擎桥接路径模块。'
    }
    $folder = Get-Item -LiteralPath $BundleRoot -Force
    if (-not $folder.PSIsContainer -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '请选择实际的解压目录。'
    }
    $root = $folder.FullName.TrimEnd('\')
    $manifestPath = Join-Path $root 'bundle-manifest.json'
    $files = @(Get-PackageFile $root)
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
        if ($relative.Length -gt 120) { throw "发行包相对路径超过 120 字符 $relative" }
        if ($relative.Length -gt $longest.Length) { $longest = $relative }
        if ($relative -like 'engine/*' -and $relative -cnotin $spec.RequiredEngineModules) {
            throw "清单含未声明的引擎文件 $relative"
        }
        $expected[$relative] = $record
        $bytes += [long]$record.bytes
    }
    if ($bytes -ne $manifest.totalBytes) { throw '清单总字节数不匹配。' }
    $required = @(
        $collectorPath
        "$collectorPath.config"
        "$appBase.exe"
        "$appBase.dll"
        "$appBase.deps.json"
        "$appBase.runtimeconfig.json"
        'Verify-Bundle.ps1'
        $requirementsPath
        'packaging/Doctor.ps1'
        'packaging/Install-Shortcuts.ps1'
        'scripts/Start-PlcMcgsSync.ps1'
        'scripts/Stop-PlcMcgsSync.ps1'
        'LICENSE'
        'THIRD_PARTY_NOTICES.md'
        'README.md'
        'packaging/README.md'
        'docs/ARCHITECTURE_AND_SPEC.md'
        $spec.RequiredEngineModules
        $spec.Launchers
    )
    foreach ($name in $required) {
        if (-not $expected.ContainsKey($name) -or $expected[$name].path -cne $name) {
            throw "清单缺少必要项 $name"
        }
        if ([long]$expected[$name].bytes -eq 0 -and $name -notlike '*/__init__.py') {
            throw "必要文件为空 $name"
        }
    }
    if ($expected['LICENSE'].sha256 -ne $spec.LicenseSha256) { throw 'LICENSE 与 GNU AGPL-3.0 不符。' }
    # 执行文件、说明文件及引擎源码均为明确的白名单，不能通过重写清单混入用户数据或厂商库。
    $desktopHash = $spec.AppSha256
    if ($standalone) {
        $sourceDir = 'bridges/mcgs-engineering/assets/pro-native-bridge/delivery/source'
        if (-not $expected.ContainsKey("$sourceDir/pro-source-pack.zip") -or
            -not $expected.ContainsKey("$sourceDir/source-and-dependency-manifest.json") -or
            $expected["$sourceDir/source-and-dependency-manifest.json"].sha256 -ne $spec.ProManifestSha256 -or
            @($expected.Keys -like "$sourceDir/sources/*").Count -or @($expected.Keys -like "$sourceDir/artifacts/*").Count) {
            throw 'Pro 内包缺失、清单不符或混入深路径散文件。'
        }
        $desktopHash = $spec.StandaloneAppSha256
        Assert-Tree 'app/PlcMcgsSync.App/bin/Release/net8.0-windows/' $spec.DesktopTree
        Assert-Tree 'runtime/python/' $spec.PythonTree
        Assert-Tree 'bridges/mcgs-engineering/' $spec.BridgeTree
    }
    foreach ($relative in $expected.Keys) {
        if ($standalone -and $relative -cmatch '^(?:app/PlcMcgsSync\.App/bin/Release/net8\.0-windows|runtime/python|bridges/mcgs-engineering)/') { continue }
        if ($relative -cnotin $required) { throw "清单含未列入发行范围的文件 $relative" }
    }
    if ($expected[$collectorPath].sha256 -ne $spec.CollectorSha256) { throw '采集器不符合定版 SHA-256。' }
    if ($expected["$appBase.exe"].sha256 -ne $spec.AppExeSha256) { throw '桌面端 EXE 不符合定版 SHA-256。' }
    if ($expected["$appBase.dll"].sha256 -ne $desktopHash) { throw '桌面端 DLL 不符合定版 SHA-256。' }
    if ($expected[$requirementsPath].sha256 -ne (Get-FileHash -LiteralPath $specFile -Algorithm SHA256).Hash) {
        throw '包内必要项定义与校验器不一致。'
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
        if ($relative -cne $record.path) {
            $errorsFound.Add("实际文件路径与清单大小写不符 $relative")
        } elseif ($file.Length -ne $record.bytes) {
            $errorsFound.Add("字节数不符 $relative")
        } elseif ((Get-ContentDigest $file) -ne $record.sha256) {
            $errorsFound.Add("SHA-256 不符 $relative")
        } else {
            if ($relative -ceq "$appBase.dll") {
                # 只读取字节，不加载程序集。界面资源、元数据和常量的编码不同。
                $image = [IO.File]::ReadAllBytes($file.FullName)
                $utf8 = [Text.Encoding]::UTF8.GetString($image)
                foreach ($marker in ($spec.AppWordingMarkers + $spec.AppInterfaceMarkers)) {
                    if (-not $utf8.Contains($marker)) { throw "桌面端缺少界面或接口标记 $marker" }
                }
                $even = [Text.Encoding]::Unicode.GetString($image)
                $odd = [Text.Encoding]::Unicode.GetString($image, 1, $image.Length - 1)
                foreach ($marker in $spec.AppStringMarkers) {
                    if (-not $even.Contains($marker) -and -not $odd.Contains($marker)) {
                        throw "桌面端缺少服务启动、托盘或偏好设置标记 $marker"
                    }
                }
                $settingsVerified = $true
            }
            if ($relative -ceq $collectorPath) { $verifiedCollector = $record.sha256.ToUpperInvariant() }
            $verified++
            if ($relative -cmatch '^engine/.+\.py$') { $verifiedPython++ }
        }
    }
    foreach ($name in $expected.Keys) { $errorsFound.Add("缺失文件 $name") }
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
    engineLauncherVerified = $settingsVerified
    appNotificationMarkersVerified = $settingsVerified
    appAlwaysOnTopMarkersVerified = $settingsVerified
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
