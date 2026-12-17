#requires -Version 5.1
# 构建、体检和隔离测试使用同一套扫描规则。允许从用户指定的根目录读取，
# 但不跟随其下可将遍历重定向到其他项目的符号链接或联接。
function Test-RedirectedEntry($Item) {
    if (-not ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    $link = Get-Item -LiteralPath $Item.FullName -Force
    return $link.LinkType -in 'SymbolicLink','Junction'
}

# 构建扫描、engineModules 和 files 三个集合分别与固定清单比对。
function Assert-EngineModuleSet($Spec, $Modules) {
    $remaining = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($name in $Spec.EngineModules) {
        if (-not $remaining.Add($name)) { throw "引擎必要项定义重复 $name" }
    }
    foreach ($name in $Spec.EngineEntryPoints) {
        if (-not $remaining.Contains($name)) { throw "引擎必要项未声明入口 $name" }
    }
    foreach ($name in $Modules) {
        if ($name -isnot [string] -or -not $remaining.Remove($name)) {
            throw "未声明或重复的引擎源码 $name"
        }
    }
    if ($remaining.Count) { throw "缺少引擎源码 $($remaining -join '，')" }
}

function Get-EngineSource([string]$Root, $Spec) {
    $Root = (Get-Item -LiteralPath $Root -Force).FullName.TrimEnd('\')
    $engine = Get-Item -LiteralPath (Join-Path $Root 'engine') -Force
    if (Test-RedirectedEntry $engine) { throw "引擎源码链接可能越过项目边界 $($engine.FullName)" }
    function Read-SourceDirectory([string]$Directory) {
        foreach ($entry in Get-ChildItem -LiteralPath $Directory -Force) {
            if ($entry.PSIsContainer -and ($entry.Name -eq '__pycache__' -or
                ($Directory -eq $engine.FullName -and $entry.Name -in 'state','logs'))) { continue }
            if (Test-RedirectedEntry $entry) { throw "引擎源码链接可能越过项目边界 $($entry.FullName)" }
            if ($entry.PSIsContainer) { Read-SourceDirectory $entry.FullName }
            else {
                $relative = $entry.FullName.Substring($Root.Length + 1).Replace('\','/')
                if ($relative -in 'engine/.gitignore','engine/README.md') { continue }
                if ($entry.Extension -notin $Spec.EngineExtensions) { throw "引擎目录含未声明的文件 $relative" }
                if (-not $entry.Length) { throw "引擎源码为空 $relative" }
                $relative
            }
        }
    }
    $files = @(Read-SourceDirectory $engine.FullName | Sort-Object)
    Assert-EngineModuleSet $Spec $files
    $files
}

# 在 Verify-Bundle 消耗路径索引之前调用。只读已解析的记录，实际字节仍由外层逐文件核验。
function Assert-PortableRequiredFiles {
    param(
        [Parameter(Mandatory)][hashtable]$Spec,
        [Parameter(Mandatory)][hashtable]$Expected,
        [Parameter(Mandatory)][AllowEmptyCollection()][object[]]$EngineModules,
        [Parameter(Mandatory)][string]$AppDir,
        [switch]$Standalone
    )
    function Assert-RequiredRecord([string]$Path, [string]$Digest) {
        if (-not $Expected.ContainsKey($Path)) { throw "清单缺少必要项 $Path" }
        $record = $Expected[$Path]
        if ([long]$record.bytes -le 0) {
            throw "必要文件为空 $Path"
        }
        if ($Digest -and ($record.sha256 -isnot [string] -or $record.sha256 -ne $Digest)) {
            throw "必要文件与固定 SHA-256 不符 $Path"
        }
    }
    function Assert-FixedDigests([hashtable]$Hashes, [string]$Prefix = '') {
        if (-not $Hashes.Count) { throw '发行必要项缺少固定摘要清单。' }
        foreach ($item in $Hashes.GetEnumerator()) {
            if ($item.Value -notmatch '^[a-f0-9]{64}$') { throw "必要项摘要格式错误 $($item.Key)" }
            Assert-RequiredRecord ($Prefix + $item.Key) $item.Value
        }
    }

    Assert-EngineModuleSet $Spec $EngineModules
    Assert-EngineModuleSet $Spec @($Expected.Keys -like 'engine/*')
    foreach ($name in $Spec.EngineModules) { Assert-RequiredRecord $name }
    Assert-FixedDigests $Spec.CommonLicenses
    if (-not $Standalone) { return }

    $desktop = $AppDir.TrimEnd('/') + '/'
    Assert-FixedDigests $Spec.DesktopRuntime $desktop
    Assert-FixedDigests $Spec.RuntimeDependencies
    foreach ($name in $Spec.BridgeFiles) { Assert-RequiredRecord $name }
    Assert-FixedDigests $Spec.DesktopLicenses $desktop
    Assert-FixedDigests $Spec.StandaloneLicenses
    Assert-FixedDigests $Spec.ProSourceFiles

    # 固定项独立约束关键入口。其余桥接代码同样不能用空文件和同步更新的外层记录过关。
    foreach ($name in $Expected.Keys -match '^bridges/mcgs-engineering/.+\.(py|cs|ps1)$') {
        Assert-RequiredRecord $name
    }
}

function Get-DesktopOutput([string]$Root, [string]$Project = 'PlcMcgsSync.App', [switch]$AllowDebug) {
    $configs = @('Release')
    if ($AllowDebug) { $configs += 'Debug' }
    foreach ($config in $configs) {
        $parent = Join-Path $Root "app/$Project/bin/$config"
        if (-not [IO.Directory]::Exists($parent)) { continue }
        $targets = @(Get-ChildItem -LiteralPath $parent -Directory | Where-Object {
            $_.Name -match '^net(\d+\.\d+)(?:-windows[\d.]*)?$' -and [version]$Matches[1] -ge [version]'8.0' -and
            [IO.File]::Exists((Join-Path $_.FullName "$Project.exe"))
        } | Sort-Object { [version]([regex]::Match($_.Name, '\d+\.\d+').Value) } -Descending)
        if ($targets.Count) { return $targets[0].FullName }
    }
    throw "缺少桌面程序 $Project 的构建输出"
}

function Resolve-EnginePython([string]$Root, [string]$PythonPath = $env:PLCMCGSSYNC_PYTHON) {
    $candidates = if ($PythonPath) {
        if (Test-Path -LiteralPath $PythonPath -PathType Leaf) { (Get-Item -LiteralPath $PythonPath).FullName }
        else { (Get-Command $PythonPath -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source }
    } else {
        "$Root\runtime\python\python.exe"
        "$Root\.venv\Scripts\python.exe"
        "$Root\venv\Scripts\python.exe"
        Get-Command python.exe,python3.exe,py.exe -CommandType Application -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source
    }
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not [IO.File]::Exists($exe) -or $exe -match '\\Microsoft\\WindowsApps\\python3?\.exe$') { continue }
        $selector = @()
        if ([IO.Path]::GetFileName($exe) -eq 'py.exe') { $selector = @('-3') }
        try {
            $result = & $exe @selector -B -X utf8 -I -S -c 'import sys,sqlite3,base64; sys.exit(1) if sys.version_info < (3,11) else print(base64.b64encode(sys.executable.encode()).decode())' 2>$null
            if (-not $LASTEXITCODE -and $result) {
                # PowerShell 5.1 may decode stdout using a legacy console code page.
                $interpreter = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($result))
                if ([IO.File]::Exists($interpreter)) { return $interpreter }
            }
        } catch { continue }
    }
    throw "找不到支持 sqlite3 的 Python 3.11+。请检查 -PythonPath、内置解释器、.venv 或 PATH。"
}
