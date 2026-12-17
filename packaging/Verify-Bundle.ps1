#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()][string]$BundleRoot,
    [switch]$Strict,
    [ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ManifestSha256,
    [switch]$Json
)

Set-StrictMode -Version Latest
# Windows PowerShell 5.1 以 -File 启动时，参数默认表达式中的 PSScriptRoot 可能为空。
if (-not $PSBoundParameters.ContainsKey('BundleRoot')) { $BundleRoot = $PSScriptRoot }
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

$locks = [Collections.Generic.List[IO.FileStream]]::new()

function Test-FileLength($Value) {
    return ($Value -is [int] -or $Value -is [long]) -and $Value -ge 0
}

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
    if (-not @($source.sources.name -cmatch '\.cs$').Count) { throw 'Pro 源码清单缺少 C# 文件。' }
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

# 两代 PowerShell 的对象属性访问均忽略大小写，ConvertFrom-Json 还会合并同名键。
# 先由 .NET 流式读取同一份文本，按对象检查解码后的字段名，避免丢掉重复或转义的键。
function Assert-ComponentJson([string]$Text, [string]$Relative) {
    $reader = [System.Runtime.Serialization.Json.JsonReaderWriterFactory]::CreateJsonReader(
        [Text.Encoding]::UTF8.GetBytes($Text), [System.Xml.XmlDictionaryReaderQuotas]::Max)
    $objects = @{}
    try {
        while ($reader.Read()) {
            if ($reader.NodeType -ne [System.Xml.XmlNodeType]::Element) { continue }
            $depth = $reader.Depth
            $type = $reader.GetAttribute('type')
            $parent = $objects[$depth - 1]
            if ($null -ne $parent) {
                $key = $reader.LocalName
                # 无法映射为 XML 名称的 JSON 键会保存在 item 属性中。
                if ($reader.NamespaceURI -eq 'item') { $key = $reader.GetAttribute('item') }
                if ($key -cnotmatch '\A[a-z][a-z0-9_.-]*\z' -or -not $parent.Add($key)) {
                    throw "组件清单字段名称不规范或重复 $Relative $key"
                }
                if ($key -cmatch '(^|_)sha256\z' -and
                    ($type -cne 'string' -or $reader.ReadString() -cnotmatch '\A[a-f0-9]{64}\z')) {
                    throw "组件清单须使用小写 SHA-256 $Relative $key"
                }
            }
            if ($type -ceq 'object') {
                $objects[$depth] = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
            } else { $objects.Remove($depth) }
        }
    } finally { $reader.Dispose() }
}

# 仅在外层文件已逐一校验后读取内部声明，不运行所选包中的脚本、Python 或 DLL。
function Assert-BridgeContracts([string]$Skill, $Records) {
    Add-Type -AssemblyName System.Runtime.Serialization
    $index = @{}
    foreach ($item in $Records) { $index[$item.path] = $item }
    function Read-Contract([string]$Relative) {
        Assert-RelativeName $Relative
        if (-not $index.ContainsKey($Relative)) { throw "缺少组件清单 $Relative" }
        $text = [IO.File]::ReadAllText((Join-Path $root $Relative))
        Assert-ComponentJson $text $Relative
        $text | ConvertFrom-Json
    }
    function Assert-Component([string]$Relative, $Hash, $Length) {
        Assert-RelativeName $Relative
        if (-not $index.ContainsKey($Relative) -or $Hash -isnot [string] -or
            $Hash -cnotmatch '\A[a-f0-9]{64}\z' -or $index[$Relative].sha256.ToLowerInvariant() -cne $Hash) {
            throw "组件声明与外层清单不一致 $Relative"
        }
        if ($PSBoundParameters.ContainsKey('Length') -and
            (-not (Test-FileLength $Length) -or $Length -ne $index[$Relative].bytes)) {
            throw "组件声明的字节数不符 $Relative"
        }
    }
    $catalog = Read-Contract "$Skill/references/package-files.sha256.json"
    $published = @{}
    foreach ($row in $catalog.files) { $published.Add($row.file, $row) }
    $list = Read-PortableAllowList
    foreach ($name in $list.bridgeSources) {
        if ($name -ceq 'references/package-files.sha256.json') { continue }
        if (-not $published.ContainsKey($name) -or $published[$name].file -cne $name) {
            throw "桥接源码索引缺少 $name"
        }
        Assert-Component "$Skill/$name" $published[$name].sha256 $published[$name].bytes
    }
    $location = Read-Contract "$Skill/turnkey-location.json"
    $bundlePath = "$Skill/$($location.bundle_root)"
    $bundleInfo = Read-Contract "$bundlePath/bundle.json"
    if ($bundleInfo.portable -ne $true -or $location.release -cne 'v0.1.3' -or
        $bundleInfo.release -cne $location.release -or $location.bundle_root -cne 'bundle' -or
        $bundleInfo.bridge_artifacts -cne 'engine/bridge' -or
        $bundleInfo.business_engine -cne 'engine/business/McgsEngineering.Portable.dll' -or
        $bundleInfo.business_engines.stu -cne 'engine/business/stu/McgsStuBusinessEngine.dll') {
        throw '便携桥接位置与发行描述不一致。'
    }
    $transport = "$bundlePath/$($bundleInfo.bridge_artifacts)"
    $shared = Read-Contract "$transport/portable-bridge-manifest.json"
    $contract = Read-Contract "$Skill/assets/pro-native-bridge/portable-bridge/contract.json"
    if (-not (Test-FileLength $shared.schema) -or $shared.schema -ne 1 -or
        -not [object]::Equals($shared.vendor_files_included, $false) -or
        -not [object]::Equals($shared.receiver_compilation_required, $false) -or
        -not [object]::Equals($shared.contract, $contract.release) -or
        @($shared.identity.PSObject.Properties).Count -ne @($contract.PSObject.Properties).Count) {
        throw '桥接协议或 identity 字段不一致。'
    }
    foreach ($field in $contract.PSObject.Properties) {
        $actual = $shared.identity.PSObject.Properties[$field.Name]
        if (-not $actual -or $actual.Name -cne $field.Name -or -not [object]::Equals($actual.Value, $field.Value)) {
            throw "桥接 identity 字段不一致 $($field.Name)"
        }
    }
    foreach ($group in 'sources','source_inputs') {
        if (-not $shared.PSObject.Properties[$group]) { continue }
        if ($shared.$group -isnot [array]) { throw "传输层来源格式错误 $group" }
        foreach ($row in $shared.$group) {
            if ($row.file -isnot [string] -or -not $row.file -or $row.sha256 -isnot [string]) {
                throw "传输层来源清单字段不符 $group"
            }
        }
    }
    $components = @($contract.client_file, $contract.bridge_file, $contract.hook_file)
    if ($shared.artifacts -isnot [array] -or $shared.artifacts.Count -ne $components.Count) {
        throw '桥接构件清单数量不符。'
    }
    foreach ($row in $shared.artifacts) {
        if ($row.file -isnot [string] -or $row.file -cnotin $components) { throw "重复或未知桥接构件 $($row.file)" }
        $components = @($components -cne $row.file)
        Assert-Component "$transport/$($row.file)" $row.sha256 $row.bytes
        if ($row.PSObject.Properties['size']) { Assert-Component "$transport/$($row.file)" $row.sha256 $row.size }
        if ($row.file -ceq $contract.hook_file -and $shared.native_hook.sha256 -cne $row.sha256) {
            throw 'native_hook 与传输构件不一致。'
        }
    }
    $hook = $shared.native_hook
    if ($hook.PSObject.Properties['file'] -and -not [object]::Equals($hook.file, $contract.hook_file)) {
        throw 'native_hook 的文件名与桥接协议不一致。'
    }
    Assert-Component "$transport/$($contract.hook_file)" $hook.sha256 $hook.bytes
    if ($hook.PSObject.Properties['size']) { Assert-Component "$transport/$($contract.hook_file)" $hook.sha256 $hook.size }
    $proFile = "$bundlePath/$($bundleInfo.business_engine)"
    $stuFile = "$bundlePath/$($bundleInfo.business_engines.stu)"
    Assert-Component $proFile $location.packaged_engine_sha256
    Assert-Component $stuFile $location.stu_engine_sha256
    $pro = Read-Contract ($proFile.Substring(0,$proFile.LastIndexOf('/') + 1) + 'portable-engine-manifest.json')
    $stu = Read-Contract ($stuFile.Substring(0,$stuFile.LastIndexOf('/') + 1) + 'stu-engine-manifest.json')
    if ($pro.file -ne [IO.Path]::GetFileName($proFile) -or $stu.file -ne [IO.Path]::GetFileName($stuFile) -or
        $stu.family -ne 'stu' -or -not $stu.sources) { throw '业务引擎声明的文件名或来源不一致。' }
    if ($pro.schema -cne 'mcgs-portable-engine-release/v1' -or $pro.engine_contract -cne 'mcgs-portable-engine/v1') {
        throw 'Pro 业务引擎协议不符。'
    }
    Assert-Component $proFile $pro.sha256 $pro.size
    Assert-Component $stuFile $stu.sha256
    $inputs = @{
        source_manifest_sha256 = 'delivery/source/source-and-dependency-manifest.json'
        source_catalog_sha256 = 'abi-adapter/catalogs/source-addresses.json'
    }
    foreach ($key in $inputs.Keys) {
        if ($pro.$key -ne $location.source_contract.$key) { throw "Pro 来源声明不一致 $key" }
        Assert-Component "$Skill/assets/pro-native-bridge/$($inputs[$key])" $pro.$key
    }
    # 从已按固定发行范围核验的实际文件独立推导 Stu 输入，拒绝与动态清单同时删改。
    $inputs = @($index.Keys | Where-Object {
        $_ -cmatch "^$Skill/assets/stu-native/(src/[^/]+\.cs|src/build-engine\.py|profile/(locate\.py|reference\.json))$"
    } | ForEach-Object { $_.Substring($Skill.Length + 1) })
    if (-not @($inputs -cmatch '\.cs$').Count) { throw 'Stu 构建输入缺少 C# 文件。' }
    $sources = @{}
    foreach ($row in $stu.sources) {
        if ($row.file -cnotin $inputs) { throw "未声明的 Stu 输入 $($row.file)" }
        $sources.Add($row.file, $row.sha256)
        Assert-Component "$Skill/$($row.file)" $row.sha256
    }
    if ($inputs.Count -ne $sources.Count -or -not $inputs.Count) { throw 'Stu 源码清单遗漏构建输入。' }
    # 源码名由固定清单限定为 ASCII，按序数排序，使用与发布器相同的紧凑 JSON。
    [Array]::Sort($inputs, [StringComparer]::Ordinal)
    $pairs = foreach ($name in $inputs) { '["{0}","{1}"]' -f $name,$sources[$name] }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $data = [Text.Encoding]::UTF8.GetBytes('[' + ($pairs -join ',') + ']')
        $fingerprint = [BitConverter]::ToString($sha.ComputeHash($data)).Replace('-', '')
    } finally { $sha.Dispose() }
    if ($fingerprint -ne $location.stu_engine_source_sha256) { throw 'Stu 构建输入摘要与发布指针不一致。' }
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
        # 外层摘要由 Get-FileHash 生成，沿用其大写格式。字段名必须精确匹配。
        if ($Strict -and ($record.PSObject.Properties['path'].Name -cne 'path' -or
            $record.PSObject.Properties['bytes'].Name -cne 'bytes' -or
            $record.PSObject.Properties['sha256'].Name -cne 'sha256')) { throw '发行清单记录字段大小写不符。' }
        $relative = $record.path
        if ($relative -isnot [string] -or $relative -match '(^|/)(\.{0,2})(/|$)|[:\\\x00-\x1f]' -or
            $relative -eq 'bundle-manifest.json' -or $expected.ContainsKey($relative) -or
            $record.sha256 -isnot [string] -or $record.sha256 -notmatch '^[a-f0-9]{64}$' -or
            -not (Test-FileLength $record.bytes)) {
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
    if ($longest.Length -gt 120) { throw "发行路径超过 120 字符 $longest" }
    $pending = $expected.Clone()
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($root.Length + 1).Replace('\', '/')
        if ($file.Name -like 'Siemens.*.dll') { throw "发行包混入 Siemens DLL $relative" }
        if ($relative -eq 'bundle-manifest.json') { continue }
        if (-not $expected.ContainsKey($relative)) {
            $errorsFound.Add("清单外文件 $relative")
            continue
        }
        $record = $expected[$relative]
        $pending.Remove($relative)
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
    foreach ($name in $pending.Keys) { $errorsFound.Add("缺失文件 $name") }

    if ($errorsFound.Count) { throw '逐文件校验失败，未加载任何打包辅助文件。' }

    # 外部验包以校验器所在目录为信任起点。自检时也先验证固定摘要，动态清单不能授权其他脚本。
    $trusted = $PSScriptRoot
    if (-not [IO.File]::Exists((Join-Path $trusted 'Portable-Requirements.psd1'))) {
        $trusted = Join-Path $trusted 'packaging'
    }
    $pins = @{
        'Portable-Inventory.ps1' = 'eefaecab43b4ad7b71c21bd336de981a161e26f6d50c9805cad5b84db9c65e93'
        'Portable-Requirements.psd1' = '4373a3294bf19ed1eb42002615c4e380461e6d050f92a118ba9215a58471eb0c'
    }
    if ($standalone) {
        $pins += @{
            'Portable-AllowList.ps1' = '21160a70d3ced673168480762a71b29242bdbb9d39b33b5dbf05f2df13b0d279'
            'Portable-AllowList.json' = '358f2c0574d770b30c9dfd4b2d95f881acd5d11b8ebf2860f8d4f05323e89f71'
        }
    }
    foreach ($entry in $pins.GetEnumerator()) {
        $name = "packaging/$($entry.Key)"
        $helper = [IO.FileInfo]::new((Join-Path $trusted $entry.Key))
        if (-not $expected.ContainsKey($name) -or $expected[$name].sha256 -ne $entry.Value -or
            -not $helper.Exists -or ($helper.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "缺少或已替换受信任的辅助文件 $name"
        }
        $locks.Add($helper.OpenRead())
        if ((Get-ContentDigest $helper) -ne $entry.Value) { throw "本地辅助文件摘要不符 $name" }
    }
    $spec = Import-PowerShellDataFile -LiteralPath (Join-Path $trusted 'Portable-Requirements.psd1')
    . (Join-Path $trusted 'Portable-Inventory.ps1')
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
    Assert-PortableRequiredFiles -Spec $spec -Expected $expected -EngineModules $modules -AppDir $appDir -Standalone:$standalone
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
        . (Join-Path $trusted 'Portable-AllowList.ps1')
        $required += @('packaging/Portable-AllowList.ps1','packaging/Portable-AllowList.json')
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
        if ([long]$expected[$name].bytes -le 0) {
            throw "必要文件为空 $name"
        }
    }
    if ($standalone -and $expected['LICENSE'].sha256 -ne $expected["$bridge/LICENSE"].sha256) {
        throw '桥接与应用的许可证内容不一致。'
    }
    $allowed = @{}
    foreach ($name in $required) { $allowed[$name] = $true }
    if ($standalone) {
        Assert-PortablePayloadAllowList @($expected.Keys) $appDir
        foreach ($name in Get-PortablePayloadAllowList $appDir) { $allowed[$name] = $true }
    }
    foreach ($relative in $expected.Keys) {
        if (-not $allowed.ContainsKey($relative)) { throw "清单含未列入发行范围的文件 $relative" }
    }
    if (-not $errorsFound.Count -and $standalone) {
        Assert-BridgeContracts $bridge $manifest.files
        Assert-ProSourceArchive (Join-Path $root $sourceDir)
    }
} catch {
    $errorsFound.Add($_.Exception.Message)
} finally {
    foreach ($handle in $locks) { $handle.Dispose() }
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
