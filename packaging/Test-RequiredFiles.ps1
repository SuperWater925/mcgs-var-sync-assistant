#requires -Version 5.1
# 不修改发行物。未指定 ZIP 时使用仓内引擎和内存记录；指定后先逐项读取实包字节。
[CmdletBinding()]
param([string]$ZipPath)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\Portable-Inventory.ps1"
. "$PSScriptRoot\Portable-AllowList.ps1"
$spec = Import-PowerShellDataFile -LiteralPath "$PSScriptRoot\Portable-Requirements.psd1"
$root = Split-Path -Parent $PSScriptRoot
$desktop = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows/'
$modules = @(Get-EngineSource $root $spec)
if ($modules.Count -ne 71 -or @($modules -like '*.py').Count -ne 70 -or
    'engine/adapters/hmi/G2SymbolProbe.cs' -notin $modules) { throw '引擎基线应含 70 份 Python 和 1 份 C# 源码。' }
$pinned = @{}
foreach ($group in 'CommonLicenses','DesktopRuntime','RuntimeDependencies','DesktopLicenses','StandaloneLicenses','ProSourceFiles') {
    $prefix = if ($group -like 'Desktop*') { $desktop } else { '' }
    foreach ($row in $spec[$group].GetEnumerator()) { $pinned.Add($prefix + $row.Key, $row.Value) }
}
$required = $modules + $spec.BridgeFiles + @($pinned.Keys)
$bridge = 'bridges/mcgs-engineering'
$payload = @(Get-PortablePayloadAllowList $desktop)
$bridgeCode = @($payload -match "^$bridge/.+\.(py|cs|ps1)$")
$checkedFiles = $required + @($bridgeCode | Where-Object { $_ -notin $required })
$releaseModules = @(
    'native/s7plus_aglink.py','native/s7plus_native_source.py','native/mcs_device_s7plus.py',
    'native_tool.py','sync_plc_to_hmi_offline.py','sync_plc_to_hmi_online.py',
    'sync_plc_to_hmi_pro_s7plus.py','turnkey_bundle.py'
) | ForEach-Object { "$bridge/scripts/$_" }
$releaseModules += "$bridge/assets/pro-native-bridge/portable-bridge/materialize.py"
foreach ($name in $releaseModules + "$bridge/references/package-files.sha256.json" +
                     "$bridge/assets/pro-native-bridge/portable-bridge/contract.json") {
    if ($name -notin $payload -or -not $pinned.ContainsKey($name) -or
        $pinned[$name] -ne (Get-FileHash -LiteralPath (Join-Path $root $name)).Hash) {
        throw "发布必要项与仓内文件不符 $name"
    }
}
$records = @{}
if ($ZipPath) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead((Get-Item -LiteralPath $ZipPath).FullName)
    try {
        $reader = [IO.StreamReader]::new($archive.GetEntry('bundle-manifest.json').Open())
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($manifest.standalone -ne $true) { throw '需要全内置绿色版 ZIP。' }
        $modules = $manifest.engineModules
        foreach ($row in $manifest.files) { $records.Add($row.path, $row) }
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            foreach ($name in $checkedFiles) {
                $entry = $archive.GetEntry($name)
                if (-not $entry -or -not $records.ContainsKey($name)) { throw "ZIP 或清单缺少 $name" }
                $stream = $entry.Open()
                try { $digest = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
                finally { $stream.Dispose() }
                if ($entry.Length -ne $records[$name].bytes -or $digest -ne $records[$name].sha256) {
                    throw "ZIP 内容与清单不符 $name"
                }
            }
        } finally { $sha.Dispose() }
    } finally { $archive.Dispose() }
} else {
    foreach ($name in $checkedFiles) {
        $hash = if ($pinned.ContainsKey($name)) { $pinned[$name] } else { '1' * 64 }
        $records.Add($name, @{ path = $name; bytes = 1; sha256 = $hash })
    }
    foreach ($name in $spec.CommonLicenses.Keys) {
        $records[$name].sha256 = (Get-FileHash -LiteralPath (Join-Path $root $name)).Hash
    }
}

function Assert-Rejected([string]$Path, [hashtable]$Index, $Sources, [string]$Reason = '', [switch]$LightPackage) {
    try {
        Assert-PortableRequiredFiles -Spec $spec -Expected $Index -EngineModules $Sources -AppDir $desktop -Standalone:(-not $LightPackage)
    } catch {
        if (-not $_.Exception.Message.Contains($Path) -or -not $_.Exception.Message.Contains($Reason)) { throw }
        return
    }
    throw "未拦截必要项异常 $Path"
}

# 正例先行，确保错误不会来自其它基线缺件。轻量包与绿色包均须保留全部非空引擎模块。
Assert-PortableRequiredFiles -Spec $spec -Expected $records -EngineModules $modules -AppDir $desktop -Standalone
$light = @{}
foreach ($name in $modules + $spec.CommonLicenses.Keys) { $light[$name] = $records[$name] }
Assert-PortableRequiredFiles -Spec $spec -Expected $light -EngineModules $modules -AppDir $desktop

# 文件和两个动态索引同时删除，仍须报告原路径。另测只漏登 modules 或 files。
foreach ($name in $modules) {
    $incomplete = $records.Clone()
    $incomplete.Remove($name)
    $reduced = @($modules -ne $name)
    Assert-Rejected $name $incomplete $reduced
    Assert-Rejected $name $records $reduced
    Assert-Rejected $name $incomplete $modules
}
foreach ($extra in 'engine/extra.py','engine/foo.ini') {
    $expanded = $records.Clone()
    $expanded[$extra] = @{ bytes = 1; sha256 = '1' * 64 }
    Assert-Rejected $extra $expanded ($modules + $extra)
    Assert-Rejected $extra $expanded $modules
}
Assert-Rejected 'engine/CLI.PY' $records ($modules + 'engine/CLI.PY')

# 各类至少保留一个固定见证项，避免删掉整个定义分组后反例也跟着消失。
foreach ($name in 'engine/__init__.py','engine/cli.py','engine/core/rollback.py','runtime/python/_sqlite3.pyd',
                  'runtime/python/Lib/site-packages/capstone/lib/capstone.dll',
                  'runtime/python/Lib/site-packages/PIL/_imaging.cp314-win_amd64.pyd',
                  "$($desktop)hostpolicy.dll","$($desktop)DOTNET-ThirdPartyNotices.txt",
                  'runtime/python/LICENSE.txt','bridges/mcgs-engineering/assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt',
                  'bridges/mcgs-engineering/assets/stu-native/src/StuEngineEntry.cs',
                  'bridges/mcgs-engineering/scripts/native/s7plus_probes/AgLinkProbe.cs',
                  'bridges/mcgs-engineering/bundle/engine/bridge/portable-bridge-manifest.json',
                  'bridges/mcgs-engineering/bundle/engine/business/portable-engine-manifest.json',
                  'bridges/mcgs-engineering/bundle/engine/business/stu/stu-engine-manifest.json',
                  'bridges/mcgs-engineering/assets/pro-native-bridge/delivery/source/pro-source-pack.zip') {
    if ($name -notin $required) { throw "固定必要项定义遗漏 $name" }
}
foreach ($name in $spec.BridgeFiles + @($pinned.Keys)) {
    $changed = $records.Clone()
    $changed.Remove($name)
    Assert-Rejected $name $changed $modules
    if ($pinned.ContainsKey($name)) {
        $changed[$name] = @{ bytes = $records[$name].bytes; sha256 = '0' * 64 }
        Assert-Rejected $name $changed $modules
    }
}
# 模拟空文件、纯空白模块连同外层长度与摘要一起替换，分别验证非空检查和固定摘要。
function Get-FixtureRecord([string]$Text) {
    $data = [Text.Encoding]::UTF8.GetBytes($Text)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { @{ bytes = $data.Length; sha256 = [BitConverter]::ToString($sha.ComputeHash($data)).Replace('-', '') } }
    finally { $sha.Dispose() }
}
$emptyRecord = Get-FixtureRecord ''
$blankRecord = Get-FixtureRecord "  `t`r`n"
foreach ($name in $modules) {
    $changed = $light.Clone()
    $changed[$name] = $emptyRecord
    Assert-Rejected $name $changed $modules '必要文件为空' -LightPackage
}
$empty = 0
foreach ($name in $checkedFiles) {
    $changed = $records.Clone()
    $changed[$name] = $emptyRecord
    Assert-Rejected $name $changed $modules '必要文件为空'
    $empty++
}
foreach ($name in $releaseModules) {
    $changed = $records.Clone()
    $changed[$name] = $blankRecord
    Assert-Rejected $name $changed $modules '固定 SHA-256'
}

[pscustomobject][ordered]@{
    PowerShell = $PSVersionTable.PSVersion.ToString()
    ZipFilesChecked = if ($ZipPath) { $checkedFiles.Count } else { 0 }
    EngineOmissionsRejected = $modules.Count
    EngineIndexMismatchesRejected = 2 * $modules.Count
    ExtraOrDuplicateModulesRejected = 5
    RuntimeOmissionsRejected = $spec.DesktopRuntime.Count + $spec.RuntimeDependencies.Count + $spec.BridgeFiles.Count
    LicenseOmissionsRejected = $spec.CommonLicenses.Count + $spec.DesktopLicenses.Count + $spec.StandaloneLicenses.Count
    ProSourceOmissionsRejected = $spec.ProSourceFiles.Count
    FixedDigestMismatchesRejected = $pinned.Count
    EmptyFilesRejected = $empty
    EmptyLightEngineModulesRejected = $modules.Count
    EmptyStandaloneEngineModulesRejected = $modules.Count
    EmptyBridgeModulesRejected = $bridgeCode.Count
    BlankReleaseModulesRejected = $releaseModules.Count
}
