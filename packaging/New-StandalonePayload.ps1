#requires -Version 7.0
# 仅由构建器在 -Standalone 时调用，所有 obj、bin 和生成文件都位于本次构建的临时目录。
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$BridgeStagingDir,
    [Parameter(Mandatory)][string]$DesktopPath
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$output = Join-Path $WorkDir 'payload'
$bridge = 'bridges/mcgs-engineering'
$assets = "$bridge/assets/pro-native-bridge"
$inputRoot = (Get-Item -LiteralPath $BridgeStagingDir -Force).FullName
$utf8 = [Text.UTF8Encoding]::new($false)

function Assert-PlainEntry([string]$Path) {
    if ([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint) {
        throw "拒绝从链接或重解析点打包 $Path"
    }
}

function Copy-Asset([string]$Source, [string]$Target, [switch]$AllowIdentical) {
    Assert-PlainEntry $Source
    if ($AllowIdentical -and [IO.File]::Exists($Target)) {
        if ((Get-FileHash -LiteralPath $Source).Hash -ne (Get-FileHash -LiteralPath $Target).Hash) {
            throw "外部资料与同版桥接源文件不一致 $Source"
        }
        return
    }
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Target))
    [IO.File]::Copy($Source, $Target, $false)
}

function Copy-Tree([string]$From, [string]$To) {
    Assert-PlainEntry $From
    foreach ($item in Get-ChildItem -LiteralPath $From -Force) {
        Assert-PlainEntry $item.FullName
        $target = Join-Path $To $item.Name
        if ($item.PSIsContainer) {
            if ($item.Name -in '.git','__pycache__','.venv','obj','bin','state','.tmp','.smoke') { continue }
            if ($From -eq $proSource -and $item.Name -in 'sources','artifacts') { continue }
            Copy-Tree $item.FullName $target
        } else {
            if ($item.Name -match '\.(pyc|pyo|pdb|bak|log|sqlite3.*|mcs|mcp|ap21|chm)$') {
                throw "发现不应交付的文件 $($item.Name)"
            }
            Copy-Asset $item.FullName $target
        }
    }
}

# 发布副本仅移除一份静态说明中的本机帮助路径。先验原始清单，再验公开字节。
$proofFile = 'coverage-20261101/usable-edit-0001/strategy-prep/node-edit-prep/product-capability-prep/strategy-product-capability-static-proof-0001.json'
$proofOriginal = 'd2aae10764194f5779d6e6bb995decb78bd42696521172b8d846e101068fa00f'
$proofPublic = 'ff54775b197a2367cf53281c3465f3b0951bf40803ac81134f7d42baa94c2716'

function New-PublicProof([byte[]]$Bytes) {
    $json = $utf8.GetString($Bytes)
    $clean = [regex]::Replace($json, '("local_official_help": \{\s+"path": )"[^"]+"', '$1""')
    $result = $utf8.GetBytes($clean)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($result)).Replace('-', '') }
    finally { $sha.Dispose() }
    if ($actual -ne $proofPublic) { throw 'Pro 静态说明脱敏结果与发布摘要不符。' }
    return ,$result
}

# 原始清单由预编译 DLL 固定，不能重写。仅在生成的绿色包中给校验器加入
# 一个确切的发布摘要，保留原摘要供引用解析。其余条目和校验逻辑保持原样。
function New-PublicProofVerifier {
    $target = Join-Path $output "$assets/portable-engine/portable_support.py"
    if ((Get-FileHash -LiteralPath $target).Hash -ne '3B8E4F123C2C8B2B16AB86319B29F7178CC291604F782EC87D1888E076027534') {
        throw 'Pro 校验器源文件与定版不符。'
    }
    $source = [IO.File]::ReadAllText($target)
    $anchor = '    expected = _source_inventory(manifest, sources_only)'
    $insert = @"
    # Portable distribution: the static proof omits the publisher's local help path.
    if not sources_only:
        for row in manifest["owned_artifacts"]:
            if row["task_relative_file"] == "$proofFile":
                original = "$proofOriginal"
                public = "$proofPublic"
                if row["sha256"] == original:
                    row.setdefault("origin_sha256_aliases", []).append(original)
                    row["sha256"] = public
                need(row["sha256"] == public, "Unexpected public evidence digest")
"@
    $newline = [char]10
    $insert = $insert.Replace([string][char]13, '') + $newline
    [IO.File]::WriteAllText($target, $source.Replace($anchor, $insert + $anchor), $utf8)
}

# 以随源码发布的固定清单为唯一索引。不遍历外部资料中的额外文件，也不把深路径写入发行目录。
function New-ProSourcePack([string]$Delivery) {
    $manifestPath = Join-Path $Delivery 'source-and-dependency-manifest.json'
    $spec = Import-PowerShellDataFile -LiteralPath "$PSScriptRoot/Portable-Requirements.psd1"
    if ((Get-FileHash -LiteralPath $manifestPath).Hash -ne $spec.ProManifestSha256) {
        throw 'Pro 依赖清单摘要与定版不符。'
    }
    $manifest = [IO.File]::ReadAllText($manifestPath) | ConvertFrom-Json
    if ($manifest.sources.Count -ne 178 -or $manifest.owned_artifacts.Count -ne 161) {
        throw 'Pro 校验资料数量异常。'
    }
    $denied = 'NativeAbiTargetProfiles.cs','NativeEngineeringDeliveryLayout.cs','NativePortableRuntime.cs'
    $entries = @{}
    foreach ($row in $manifest.sources) {
        $entries.Add("sources/$($row.name)", $row.sha256)
    }
    foreach ($row in $manifest.owned_artifacts) {
        $entries.Add("artifacts/$($row.task_relative_file)", $row.sha256)
    }
    if ($entries["artifacts/$proofFile"] -ne $proofOriginal) { throw 'Pro 静态说明版本不匹配。' }
    [string[]]$keys = $entries.Keys
    [Array]::Sort($keys, [StringComparer]::Ordinal)
    $archive = [IO.Compression.ZipFile]::Open((Join-Path $Delivery 'pro-source-pack.zip'), [IO.Compression.ZipArchiveMode]::Create)
    try {
        foreach ($key in $keys) {
            if ($key -match '(^|/)\.{0,2}(/|$)|[\\:\x00-\x1f]' -or [IO.Path]::GetFileName($key) -in $denied) {
                throw "Pro 依赖清单包含非法名称 $key"
            }
            $source = if ($key.StartsWith('sources/')) {
                "$root/$assets/delivery/source"
            } else {
                "$inputRoot/pro-assets/delivery/source"
            }
            foreach ($part in $key.Split('/')) {
                $source = Join-Path $source $part
                Assert-PlainEntry $source
            }
            $bytes = [IO.File]::ReadAllBytes($source)
            $hash = [Security.Cryptography.SHA256]::Create()
            try { $actual = [BitConverter]::ToString($hash.ComputeHash($bytes)).Replace('-', '') }
            finally { $hash.Dispose() }
            if ($actual -ne $entries[$key]) { throw "Pro 校验资料摘要不符 $key" }

            if ($key -ceq "artifacts/$proofFile") { $bytes = New-PublicProof $bytes }
            # 外层 ZIP 负责压缩。内层固定顺序、时间及属性，保证不同检出时间的包摘要一致。
            $entry = $archive.CreateEntry($key, [IO.Compression.CompressionLevel]::NoCompression)
            $entry.LastWriteTime = [DateTimeOffset]::new(2000,1,1,0,0,0,[TimeSpan]::Zero)
            $entry.ExternalAttributes = 0
            $stream = $entry.Open()
            try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
        }
    } finally { $archive.Dispose() }
}

# 目标目录必须还不存在，防止意外覆盖。只取确切要求的 staging 子树。
Assert-PlainEntry $inputRoot
if (Test-Path -LiteralPath $output) { throw '构建临时目录已存在。' }
foreach ($part in 'runtime','bundle','pro-assets','pro-assets/abi-adapter','pro-assets/abi-adapter/catalogs',
                  'pro-assets/delivery','pro-assets/delivery/source') {
    Assert-PlainEntry (Join-Path $inputRoot $part)
}
$proSource = [IO.Path]::GetFullPath("$root/$assets/delivery/source")
Copy-Tree (Join-Path $root $bridge) (Join-Path $output $bridge)
Copy-Tree "$inputRoot/bundle/engine" "$output/$bridge/bundle/engine"
Copy-Tree "$inputRoot/runtime/python" "$output/runtime/python"
foreach ($name in 'abi-adapter/catalogs/reference.json.gz','abi-adapter/catalogs/source-addresses.json',
                   'delivery/source/source-and-dependency-manifest.json') {
    Copy-Asset "$inputRoot/pro-assets/$name" "$output/$assets/$name" -AllowIdentical
}

New-ProSourcePack "$output/$assets/delivery/source"
New-PublicProofVerifier

# Python 嵌入版逐行解析相对路径。根路径须保留末尾的斜杠，不启用用户 site。
$paths = @('python314.zip','.','Lib/site-packages','../../','../../bridges/mcgs-engineering/scripts')
[IO.File]::WriteAllText("$output/runtime/python/python314._pth", ($paths -join "`n") + "`n", $utf8)
$bundle = '{"schema":"mcgs-turnkey-bundle/v1","portable":true,"release":"1214pros7plus_online_delete_v2","bridge_artifacts":"engine/bridge","business_engine":"engine/business/McgsEngineering.Portable.dll","business_engines":{"stu":"engine/business/stu/McgsStuBusinessEngine.dll"},"products":[]}'
$pointer = '{"schema":1,"bundle_root":"bundle","release":"1214pros7plus_online_delete_v2","receiver_compilation_required":false,"packaged_engine_sha256":"e71adbb8104367a487e963ad05721738e10456dea0702f374c4647a6cab4ba83","source_contract":{"source_manifest_sha256":"a105299430a3d350425bf3d8362931eedf55c655c93e40e2bdf140a5dd7d7940","source_catalog_sha256":"0dfea2aa4af384b247ed3c0c253d03d0c98b550d43527e5fefca0f51720ae75a"},"stu_engine_sha256":"29a367732df11cf2ec843023c289e7d8ee16247f019e5cc69b79b2bf71584f8c","stu_engine_source_sha256":"03640e3217d160c086e218867df74c970d10bac7b0ec0684cc166da863ce9477"}'
[IO.File]::WriteAllText("$output/$bridge/bundle/bundle.json", $bundle, $utf8)
[IO.File]::WriteAllText("$output/$bridge/turnkey-location.json", $pointer, $utf8)

# 从独立项目副本离线发布。沿用已校验标准 DLL 的产品版本，避免当前 Git HEAD 改变发布摘要。
$project = Join-Path $WorkDir 'app/PlcMcgsSync.App'
Copy-Asset "$root/app/Directory.Build.targets" "$WorkDir/app/Directory.Build.targets"
foreach ($file in Get-ChildItem -LiteralPath "$root/app/PlcMcgsSync.App" -File) {
    if ($file.Extension -in '.cs','.csproj','.ico','.xaml','.targets','.ps1') {
        Copy-Asset $file.FullName (Join-Path $project $file.Name)
    }
}
$version = (Get-Item -LiteralPath "$root/$DesktopPath/PlcMcgsSync.App.dll").VersionInfo.ProductVersion
if ($version -notmatch '^\d+\.\d+\.\d+(\+[a-f0-9]+)?$') { throw '桌面端产品版本异常。' }
$publish = Join-Path $output $DesktopPath
$oldTelemetry = $env:DOTNET_CLI_TELEMETRY_OPTOUT
$oldNotify = $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE
try {
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = '1'
    $argsList = @('publish', "$project/PlcMcgsSync.App.csproj", '-c','Release','-r','win-x64',
        '--self-contained','true','-o',$publish,'-warnaserror','--disable-build-servers',
        '-p:UseSharedCompilation=false','-p:NuGetAudit=false',"-p:RestoreSources=$project",
        "-p:InformationalVersion=$version",'-p:IncludeSourceRevisionInInformationalVersion=false')
    $log = & dotnet @argsList 2>&1
    if ($LASTEXITCODE -ne 0) { throw "离线自包含发布失败 $($log -join [Environment]::NewLine)" }
    Write-Verbose ($log -join [Environment]::NewLine)
} finally {
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = $oldTelemetry
    $env:DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE = $oldNotify
}
$runtime = [IO.File]::ReadAllText("$publish/PlcMcgsSync.App.runtimeconfig.json") | ConvertFrom-Json
foreach ($name in 'Microsoft.NETCore.App','Microsoft.WindowsDesktop.App') {
    $selected = @($runtime.runtimeOptions.includedFrameworks | Where-Object { $_.name -eq $name })
    if ($selected.Count -ne 1 -or $selected[0].version -ne '8.0.21') { throw "需要 $name 8.0.21。" }
}
