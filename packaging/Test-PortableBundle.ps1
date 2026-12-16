#requires -Version 5.1
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$collectorPath = 'collectors/TiaOpennessCollector/bin/Release/net48/TiaOpennessCollector.exe'
$collector = Join-Path $root $collectorPath
$requirements = Import-PowerShellDataFile -LiteralPath (Join-Path $PSScriptRoot 'Portable-Requirements.psd1')
$fixedHash = $requirements.CollectorSha256
$appDll = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows/PlcMcgsSync.App.dll'
$requiredEngineModules = @($requirements.RequiredEngineModules)
$pythonCount = @($requiredEngineModules -cmatch '\.py$').Count
$legalFiles = @('LICENSE', 'THIRD_PARTY_NOTICES.md')
if ('engine/bridge_paths.py' -cnotin $requiredEngineModules -or
    $pythonCount -lt 70 -or $requiredEngineModules.Count -ne ($pythonCount + 1) -or
    'engine/adapters/hmi/stu_inplace.py' -cnotin $requiredEngineModules -or
    'engine/adapters/hmi/stu_comment_proof.py' -cnotin $requiredEngineModules -or
    'engine/adapters/hmi/G2SymbolProbe.cs' -cnotin $requiredEngineModules -or
    @($requiredEngineModules | Sort-Object -Unique).Count -ne $requiredEngineModules.Count -or
    @($requiredEngineModules | Where-Object { $_ -cnotmatch '^engine/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.(py|cs)$' }).Count) {
    throw '发行要求中的模块路径或数量异常。'
}
$before = Get-FileHash -LiteralPath $collector -Algorithm SHA256
if ($before.Hash -ne $fixedHash) { throw '源采集器与定版 SHA-256 不符。' }
$parent = (Get-Item -LiteralPath $PSScriptRoot -Force).FullName.TrimEnd('\')
if ([IO.File]::GetAttributes($parent) -band [IO.FileAttributes]::ReparsePoint) {
    throw "自检目录不能是重解析点 $parent"
}
$name = 'PlcMcgsSync-test-' + [Guid]::NewGuid().ToString('N')
$work = Join-Path $parent $name
$out = Join-Path $work '发行包'
$unpacked = Join-Path $work '解压 自检'
$links = Join-Path $work '快捷方式'
$report = Join-Path $work 'doctor.json'
$summary = [ordered]@{ PowerShell = $PSVersionTable.PSVersion.ToString() }

function Test-MissingModules([string]$ZipPath, $Original) {
    # 始终在独立解压副本操作。每次只少一个文件，清单的计数、字节合计也相应扣减。
    $probe = Join-Path $work '缺件检查'
    [IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $probe)
    $probeManifest = Join-Path $probe 'bundle-manifest.json'
    $verifier = Join-Path $probe 'Verify-Bundle.ps1'
    $builder = Join-Path $probe 'packaging\Build-PortableBundle.ps1'
    $rejected = Join-Path $work '应当拦截'
    $builderCount = 0
    $legalBuild = 0
    $legalManifest = 0
    $verifierCount = 0
    $encoding = [Text.UTF8Encoding]::new($false)
    $index = @{}
    foreach ($entry in $Original.files) { $index[$entry.path] = $entry }

    # 仅更改隔离副本的清单。逐项验证 EXE、DLL 的定版摘要检查，保留二进制原样。
    $manifestText = [IO.File]::ReadAllText($probeManifest)
    foreach ($suffix in 'EXE','DLL') {
        $entry = $index[[IO.Path]::ChangeExtension($appDll, $suffix.ToLowerInvariant())]
        $invalid = $manifestText.Replace($entry.sha256, ('0' * 64))
        [IO.File]::WriteAllText($probeManifest, $invalid, $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -eq 0 -or $result.ok -or "桌面端 $suffix 不符合定版 SHA-256。" -notin $result.errors) {
            throw "未能独立拦截桌面端 $suffix 的错误摘要。"
        }
    }
    [IO.File]::WriteAllText($probeManifest, $manifestText, $encoding)
    $summary.AppHashMismatchesRejected = 2

    foreach ($module in ($requiredEngineModules + $legalFiles)) {
        $file = Join-Path $probe $module
        Remove-Item -LiteralPath $file
        $reduced = [ordered]@{
            schema = $Original.schema
            generatedUtc = $Original.generatedUtc
            fileCount = $Original.fileCount - 1
            totalBytes = $Original.totalBytes - $index[$module].bytes
            files = @($Original.files | Where-Object { $_.path -cne $module })
        }
        [IO.File]::WriteAllText($probeManifest, ($reduced | ConvertTo-Json -Depth 5 -Compress), $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -eq 0 -or $result.ok -or "清单缺少必要项 $module" -notin $result.errors) {
            throw "文件与清单同时缺少 $module 时未拦截。"
        }
        if ($module -in $legalFiles) { $legalManifest++ } else { $verifierCount++ }
        [IO.File]::Copy((Join-Path $unpacked $module), $file)
    }
    [IO.File]::Copy((Join-Path $unpacked 'bundle-manifest.json'), $probeManifest, $true)
    $restored = (& $verifier -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $restored.ok -or $restored.verified -ne $Original.fileCount) {
        throw '逐项缺件检查后未恢复正常发行包。'
    }

    # 用无代码的额外 .py 模拟新增源码忘记更新必需清单，即使文件摘要一致也应拦截。
    $extra = 'engine/unlisted_check.py'
    $extraFile = Join-Path $probe $extra
    [IO.File]::WriteAllText($extraFile, '# packaging check', $encoding)
    $extraRecord = [ordered]@{
        path = $extra
        bytes = [IO.FileInfo]::new($extraFile).Length
        sha256 = (Get-FileHash -LiteralPath $extraFile -Algorithm SHA256).Hash
    }
    $expanded = [ordered]@{
        schema = $Original.schema
        generatedUtc = $Original.generatedUtc
        fileCount = $Original.fileCount + 1
        totalBytes = $Original.totalBytes + $extraRecord.bytes
        files = @($Original.files) + @($extraRecord)
    }
    [IO.File]::WriteAllText($probeManifest, ($expanded | ConvertTo-Json -Depth 5 -Compress), $encoding)
    $result = (& $verifier -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -eq 0 -or $result.ok -or "清单含未声明的引擎文件 $extra" -notin $result.errors) {
        throw '校验器未拦截清单中额外的 Python 源文件。'
    }
    [IO.File]::Copy((Join-Path $unpacked 'bundle-manifest.json'), $probeManifest, $true)

    # 仅在独立副本的解压校验完成后，才补入构建脚本。
    [IO.File]::Copy("$PSScriptRoot\Build-PortableBundle.ps1", $builder)
    [IO.File]::Copy("$PSScriptRoot\Verify-Bundle.ps1", "$probe\packaging\Verify-Bundle.ps1")
    $blocked = $false
    try { $null = & $builder -OutDir $rejected -Zip }
    catch {
        if (-not $_.Exception.Message.Contains('未列入必需清单') -or
            -not $_.Exception.Message.Contains($extra)) { throw }
        $blocked = $true
    }
    if (-not $blocked -or (Test-Path -LiteralPath $rejected) -or (Test-Path -LiteralPath "$rejected.zip")) {
        throw '构建器未在打包前拦截遗漏登记的 Python 源文件。'
    }
    Remove-Item -LiteralPath $extraFile
    $summary.UnlistedSourceRejected = $true

    # 在隔离副本验证两侧边界。120 字符可进入普通清单审核，121 字符必须优先报路径过长。
    foreach ($limit in 120,121) {
        $relative = 'engine/' + ('x' * ($limit - 10)) + '.py'
        $sample = Join-Path $probe $relative
        $extraRecord.path = $relative
        [IO.File]::WriteAllText($probeManifest, ($expanded | ConvertTo-Json -Depth 5 -Compress), $encoding)
        $result = (& $verifier -Json) | ConvertFrom-Json
        $reason = if ($limit -eq 121) { '相对路径超过 120 字符' } else { '清单含未声明的引擎文件' }
        if ($LASTEXITCODE -eq 0 -or $result.ok -or -not ($result.errors -match $reason)) {
            throw "未正确处理清单中的 $limit 字符路径。"
        }
        [IO.File]::Copy((Join-Path $unpacked 'bundle-manifest.json'), $probeManifest, $true)
        [IO.File]::WriteAllText($sample, '# packaging check', $encoding)
        if ($limit -eq 121) {
            $result = (& $verifier -Json) | ConvertFrom-Json
            if ($LASTEXITCODE -eq 0 -or $result.ok -or -not ($result.errors -match $reason)) {
                throw '未拦截解压目录中的超长路径。'
            }
        }
        $blocked = $false
        try { $null = & $builder -OutDir $rejected -Zip }
        catch {
            $reason = if ($limit -eq 121) { '相对路径超过 120 字符' } else { '未列入必需清单' }
            if (-not $_.Exception.Message.Contains($reason)) { throw }
            $blocked = $true
        }
        if (-not $blocked) { throw "构建器路径边界检查失败 $limit" }
        Remove-Item -LiteralPath $sample
    }
    $summary.PathLimitVerified = $true
    foreach ($module in ($requiredEngineModules + $legalFiles)) {
        $file = Join-Path $probe $module
        Remove-Item -LiteralPath $file
        $blocked = $false
        try { $null = & $builder -OutDir $rejected -Zip }
        catch {
            $reason = if ($module -in $legalFiles) { '发行包缺少有效的' } else { '缺少必需引擎模块' }
            if (-not $_.Exception.Message.Contains($reason) -or
                -not $_.Exception.Message.Contains($module)) { throw }
            $blocked = $true
        }
        if (-not $blocked -or (Test-Path -LiteralPath $rejected) -or (Test-Path -LiteralPath "$rejected.zip")) {
            throw "缺少 $module 时构建器未及时拦截。"
        }
        if ($module -in $legalFiles) { $legalBuild++ } else { $builderCount++ }
        [IO.File]::Copy((Join-Path $unpacked $module), $file)
    }
    $summary.MissingLegalFilesRejected = $legalBuild
    $summary.LegalManifestOmissionsRejected = $legalManifest
    $summary.MissingModulesRejected = $builderCount
    $summary.ManifestOmissionsRejected = $verifierCount
}

function Test-ReleaseFiles($Manifest) {
    $appRoot = 'app/PlcMcgsSync.App/bin/Release/net8.0-windows'
    $entries = @($Manifest.files | Where-Object { $_.path -like 'app/*' })
    if ($entries.Count -ne 4) { throw '发行包中应仅含标准 Release 桌面端四个运行文件。' }
    foreach ($suffix in 'exe','dll','deps.json','runtimeconfig.json') {
        $path = "$appRoot/PlcMcgsSync.App.$suffix"
        $original = Get-FileHash -LiteralPath (Join-Path $root $path) -Algorithm SHA256
        if ($suffix -eq 'exe' -and $original.Hash -ne $requirements.AppExeSha256) {
            throw "桌面端 EXE 与定版哈希不符 $path"
        }
        if ($path -cnotin $entries.path -or
            (Get-FileHash -LiteralPath (Join-Path $unpacked $path) -Algorithm SHA256).Hash -ne $original.Hash) {
            throw "桌面端文件与标准 Release 不一致 $path"
        }
    }
    # 独立回读标准 Release 与解压后的 DLL。检查元数据和两种字节对齐的字符串常量。
    foreach ($location in $root, $unpacked) {
        $dll = Join-Path $location "$appRoot/PlcMcgsSync.App.dll"
        $bytes = [IO.File]::ReadAllBytes($dll)
        if ((Get-FileHash -LiteralPath $dll -Algorithm SHA256).Hash -ne $requirements.AppSha256) {
            throw "桌面端 DLL 与定版哈希不符 $dll"
        }
        $metadata = [Text.Encoding]::UTF8.GetString($bytes)
        foreach ($caption in '同步 PLC 和触摸屏变量','识别已有变量','仅对比查看','立即同步','变量对比','同步记录与恢复','诊断信息','正在读取工程列表','系统消息提醒','窗口置顶') {
            if ($caption -cnotin $requirements.AppWordingMarkers -or -not $metadata.Contains($caption)) {
                throw "新版界面文字缺失 $caption，文件 $dll"
            }
        }
        foreach ($symbol in 'EngineLauncher','ResolvePython','CreateStartInfo','EnsureLocalServiceConnectedAsync','WaitForHealthAsync','ReadErrorTailAsync','IsConnectionRefused',
                              'InspectPlcCpusAsync','GetDriversAsync','ExecutionBadge','InspectHmiDevicesAsync','get_HmiDriver',
                              'get_SystemNotificationsEnabled','set_SystemNotificationsEnabled','ToggleSystemNotifications',
                              'get_AlwaysOnTop', 'set_AlwaysOnTop', 'ToggleAlwaysOnTop', 'add_AlwaysOnTopClicked', 'set_Topmost') {
            if ($symbol -cnotin $requirements.AppInterfaceMarkers -or -not $metadata.Contains($symbol)) { throw "桌面端接口缺失 $symbol，文件 $dll" }
        }
        $aligned = [Text.Encoding]::Unicode.GetString($bytes)
        $shifted = [Text.Encoding]::Unicode.GetString($bytes, 1, $bytes.Length - 1)
        foreach ($marker in 'runtime','python','python.exe','\Microsoft\WindowsApps\python.exe','-B','-X','utf8','-m','engine.cli','serve','--port',
                             '弹出系统消息','system_notifications_enabled','ui-settings.json','窗口置顶','always_on_top') {
            if ($marker -cnotin $requirements.AppStringMarkers -or
                (-not $aligned.Contains($marker) -and -not $shifted.Contains($marker))) {
                throw "服务启动、托盘或偏好设置标记缺失 $marker，文件 $dll"
            }
        }
        foreach ($symbol in 'DemoEngine','--demo') {
            if ($metadata.Contains($symbol) -or $aligned.Contains($symbol) -or $shifted.Contains($symbol)) {
                throw "桌面端仍含已废弃的标记 $symbol，文件 $dll"
            }
        }
    }
}

function Test-LinkTarget([string]$LinkPath, [switch]$Tray) {
    if (-not [IO.File]::Exists($LinkPath)) { throw "未创建 $LinkPath" }
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($LinkPath)
        try {
            $target = Join-Path $unpacked 'scripts\Start-PlcMcgsSync.ps1'
            $suffix = '-File "{0}"' -f $target
            if ($Tray) { $suffix += ' -Minimized' }
            if ([IO.Path]::GetFileName($link.TargetPath) -ne 'powershell.exe' -or
                $link.WorkingDirectory -ne $unpacked -or -not $link.Arguments.EndsWith($suffix) -or
                ($link.Arguments -match '(?:^|\s)-Minimized(?:\s|$)') -ne $Tray.IsPresent) {
                throw "快捷方式指向错误 $LinkPath"
            }
        } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link) }
    } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
}

function Set-TestStartupArguments([string]$Arguments) {
    # 仅编辑本轮临时目录中已经回读过的 Startup 测试链接。
    $path = Join-Path $work '快捷方式\PlcMcgsSync-Tray.lnk'
    if (-not [IO.File]::Exists($path)) { throw '缺少隔离登录链接。' }
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($path)
        try {
            $link.Arguments = $Arguments
            $link.Save()
        } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($link) }
    } finally { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell) }
}

$savedBridge = $env:MCGS_ENGINEERING_ROOT
$null = New-Item -Path $work -ItemType Directory
try {
    # 快速验收仅构建轻量包，完整绿色版由 Test-StandaloneBundle.ps1 验收。
    $env:MCGS_ENGINEERING_ROOT = Join-Path $root 'bridges\mcgs-engineering'
    $bridgeLicense = Join-Path $env:MCGS_ENGINEERING_ROOT 'LICENSE'
    if ((Get-FileHash -LiteralPath $bridgeLicense).Hash -ne $requirements.LicenseSha256) {
        throw '桥接源码的 GNU AGPL-3.0 许可证不匹配。'
    }
    $source = (& "$PSScriptRoot\Doctor.ps1" -Json -ReportOut $report) | ConvertFrom-Json
    $disk = [IO.File]::ReadAllText($report) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $source.ok -or $disk.root -ne $root -or
        $disk.checks.Count -ne $source.checks.Count -or $disk.summary.FAIL -ne 0) {
        throw '源码目录体检未通过或 JSON 报告回读不一致。请单独运行 Doctor.ps1 查看。'
    }
    $summary.SourceDoctor = $source.summary

    $built = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip
    $direct = (& "$out\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    if (-not $direct.ok -or $direct.collectorSha256 -cne $fixedHash -or -not $direct.appNotificationMarkersVerified -or
        -not $direct.appAlwaysOnTopMarkersVerified -or $direct.verified -ne $built.fileCount -or
        $built.pythonSources -ne $pythonCount -or $direct.verifiedPython -ne $pythonCount) { throw '输出目录校验未通过。' }
    # 防止把用户新增文件当作打包残余清除。
    $sentinel = Join-Path $out '保留文件.txt'
    [IO.File]::WriteAllText($sentinel, 'keep')
    $blocked = $false
    try { $null = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip -Force }
    catch { $blocked = $_.Exception.Message -like '*清单外文件*保留文件.txt*' }
    if (-not $blocked -or [IO.File]::ReadAllText($sentinel) -ne 'keep') { throw '旧包中的用户文件未获保护。' }
    Remove-Item -LiteralPath $sentinel
    $summary.ExtraFileProtected = $true
    # 只有本次生成的、已核验的临时包可以被覆盖。
    $built = & "$PSScriptRoot\Build-PortableBundle.ps1" -OutDir $out -Zip -Force
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($built.zip, $unpacked)
    $checked = (& "$unpacked\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    $manifestFile = Join-Path $unpacked 'bundle-manifest.json'
    $manifest = [IO.File]::ReadAllText($manifestFile) | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or -not $checked.ok -or $checked.verified -ne $built.fileCount -or
        $checked.collectorSha256 -cne $fixedHash -or $checked.verifiedPython -ne $pythonCount -or
        (Get-FileHash -LiteralPath $manifestFile).Hash -ne $built.manifestSha256 -or
        ($manifest.files.path -match '(^|/)(__pycache__|state|\.smoke|\.tmp|\.snapshots|\.venv|logs|.*\.state)/|\.pyc$|\.pdb$|\.sqlite3|/Siemens\..*\.dll$')) {
        throw '解压校验、清单校验或排除规则检查失败。'
    }
    if ($built.collectorSha256 -ne $fixedHash -or $collectorPath -cnotin $manifest.files.path -or
        (Get-FileHash -LiteralPath (Join-Path $unpacked $collectorPath) -Algorithm SHA256).Hash -ne $fixedHash) {
        throw '解压后的采集器缺失或与定版 SHA-256 不符。'
    }
    $modules = @($built.requiredEngineModules | Sort-Object -Unique)
    if ($modules.Count -ne $requiredEngineModules.Count -or
        @($requiredEngineModules | Where-Object { $_ -cnotin $modules }).Count) {
        throw '必需模块检查清单不完整。'
    }
    $engineSources = @($manifest.files.path -match '^engine/')
    $nonPython = @($engineSources -notmatch '\.py$')
    if ($nonPython.Count -ne 1 -or $nonPython[0] -cne 'engine/adapters/hmi/G2SymbolProbe.cs') {
        throw '引擎目录中仅允许 G2SymbolProbe.cs 作为非 Python 运行时源码。'
    }
    $undeclared = @($engineSources | Where-Object { $_ -cnotin $modules })
    if ($undeclared.Count) { throw "发现未列入必需清单的引擎文件 $($undeclared -join '，')" }
    foreach ($module in $modules) {
        if ($module -cnotin $manifest.files.path -or -not [IO.File]::Exists((Join-Path $unpacked $module))) {
            throw "解压后的发行包缺少引擎模块 $module"
        }
    }
    if ($built.licenseSha256 -cne $requirements.LicenseSha256) { throw '缺少定版许可摘要。' }
    foreach ($legal in $legalFiles) {
        if ($legal -cnotin $manifest.files.path -or
            (Get-FileHash -LiteralPath (Join-Path $unpacked $legal)).Hash -cne
            (Get-FileHash -LiteralPath (Join-Path $root $legal)).Hash) {
            throw "解压后许可或第三方说明与源码不符 $legal"
        }
    }
    $summary.LicenseSha256 = $built.licenseSha256
    $summary.ThirdPartyNoticesVerified = $true
    Test-ReleaseFiles $manifest
    if (-not $built.appReleaseMarkersVerified -or -not $built.appDriverApiMarkers -or
        -not $checked.appAlwaysOnTopMarkersVerified -or -not $built.appAlwaysOnTopMarkersVerified -or
        -not $checked.appNotificationMarkersVerified -or -not $built.appNotificationMarkersVerified -or
        $built.appExeSha256 -ne $requirements.AppExeSha256 -or
        -not $built.appWordingMarkersVerified -or $built.appSha256 -ne $requirements.AppSha256) {
        throw '缺少桌面端版本校验回执。'
    }
    if ($built.standalone -or $checked.standalone -or $manifest.standalone) { throw '快速验收应使用轻量包。' }
    $launchTargets = @{
        '启动-昆仑通态变量同步助手.cmd' = 'scripts\Start-PlcMcgsSync.ps1'
        '停止-昆仑通态变量同步助手.cmd' = 'scripts\Stop-PlcMcgsSync.ps1'
        '环境体检-Doctor.cmd' = 'packaging\Doctor.ps1'
        '安装桌面快捷方式.cmd' = 'packaging\Install-Shortcuts.ps1'
    }
    foreach ($launcherName in $launchTargets.Keys) {
        $cmd = Join-Path $unpacked $launcherName
        $content = [IO.File]::ReadAllText($cmd)
        if ($launcherName -cnotin $manifest.files.path -or -not $content.Contains(('"%~dp0' + $launchTargets[$launcherName] + '"')) -or
            ($launcherName -eq '环境体检-Doctor.cmd' -and $content -notmatch '(?m)^pause\s*$') -or
            ($launcherName -eq '安装桌面快捷方式.cmd' -and $content -notmatch '-DesktopShortcut') -or
            (Get-FileHash -LiteralPath $cmd).Hash -ne (Get-FileHash -LiteralPath "$PSScriptRoot\launchers\$launcherName").Hash) {
            throw "一键入口验证失败 $launcherName"
        }
    }
    $summary.LaunchersVerified = $true
    Test-MissingModules $built.zip $manifest
    $summary.AppExeSha256 = $built.appExeSha256
    $summary.AppSha256 = $built.appSha256
    $summary.AppNotificationMarkersVerified = $true
    $summary.AppAlwaysOnTopMarkersVerified = $true
    $summary.AppWordingMarkersVerified = $true
    if (-not $direct.engineLauncherVerified -or -not $checked.engineLauncherVerified) {
        throw '桌面端内置 Python 启动逻辑未通过打包及解压双重检查。'
    }
    $summary.EngineLauncherVerified = $true
    $summary.StandardReleaseVerified = $true
    $summary.AppReleaseMarkersVerified = $true
    $summary.AppDriverApiMarkers = $built.appDriverApiMarkers
    $summary.BaseEngineFiles = $built.baseEngineFiles.Count
    $summary.RequiredEngineModules = $modules.Count
    $summary.EngineSources = $engineSources.Count
    $summary.PythonSources = $checked.verifiedPython
    $summary.Verified = $checked.verified
    $summary.MaxRelativeLength = $checked.maxRelativeLength
    if ($built.maxRelativeLength -ne $checked.maxRelativeLength -or $checked.maxRelativeLength -gt 120) {
        throw '构建与解压校验报告的路径长度不一致。'
    }
    $summary.ZipBytes = $built.zipBytes
    $summary.ZipSha256 = $built.zipSha256

    # 临时解压副本中同长度改单字节，排除只比较长度的假阳性。
    $readme = Join-Path $unpacked 'README.md'
    $data = [IO.File]::ReadAllBytes($readme)
    $data[0] = $data[0] -bxor 1
    [IO.File]::WriteAllBytes($readme, $data)
    $invalid = (& "$unpacked\Verify-Bundle.ps1" -Json) | ConvertFrom-Json
    if ($LASTEXITCODE -eq 0 -or $invalid.ok -or -not ($invalid.errors -match 'SHA-256.*README.md')) {
        throw '未识别同长度篡改。'
    }
    $data[0] = $data[0] -bxor 1
    [IO.File]::WriteAllBytes($readme, $data)
    $summary.TamperRejected = $true

    Push-Location -LiteralPath $unpacked
    try {
        # 仅预览非默认端口。额外检查输出中的健康地址、后台参数和桌面端参数。
        $busy = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port
        $port = 18766
        while ($port -in $busy -and $port -lt 65535) { $port++ }
        if ($port -in $busy) { throw '找不到用于预览的空闲端口。' }
        $custom = (& '.\scripts\Start-PlcMcgsSync.ps1' -DryRun -Port $port -Minimized 6>&1) -join [Environment]::NewLine
        Write-Host $custom
        if (-not $custom.Contains("http://127.0.0.1:$port/api/health") -or
            -not $custom.Contains("-B -X utf8 -m engine.cli serve --port $port --db ") -or
            -not $custom.Contains(('PlcMcgsSync.App.exe" --port {0} --minimized' -f $port))) {
            throw "自定义端口 $port 在健康检查、引擎与桌面端之间不一致。"
        }
        $summary.PreviewPort = $port
        $engineOnly = (& '.\scripts\Start-PlcMcgsSync.ps1' -DryRun -Port $port -EngineOnly 6>&1) -join [Environment]::NewLine
        if (-not $engineOnly.Contains("http://127.0.0.1:$port/api/health") -or
            -not $engineOnly.Contains("-B -X utf8 -m engine.cli serve --port $port --db ") -or
            $engineOnly -match 'PlcMcgsSync\.App\.exe|--minimized') {
            throw '仅引擎预览缺少后台命令或意外包含桌面端。'
        }
        $summary.Utf8Preview = $true
        $summary.EngineOnlyDryRun = $true
        if (Test-Path -LiteralPath '.\engine\state') { throw '预览产生运行数据。' }
        $summary.StartDryRun = $true
        $portable = (& '.\packaging\Doctor.ps1' -Json) | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or -not $portable.ok -or $portable.root -ne $unpacked) {
            throw '解压副本体检未通过。'
        }
        $summary.PortableDoctor = $portable.summary
        $installer = Join-Path $unpacked 'packaging\Install-Shortcuts.ps1'
        $plan = (& $installer -DesktopShortcut -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ((Test-Path -LiteralPath $links) -or $plan.actions.Count -ne 2 -or $plan.changedCount -ne 0) {
            throw '快捷方式预览不符合预期。'
        }
        foreach ($action in $plan.actions) {
            if ([IO.Path]::GetDirectoryName($action.path) -ne $links) { throw '预览路径未限定在隔离目录。' }
            if ($action.arguments.EndsWith(' -Minimized') -ne ($action.kind -eq 'Startup')) {
                throw '仅登录启动链接应附带 -Minimized。'
            }
        }
        $created = (& $installer -DesktopShortcut -TargetDir $links) | ConvertFrom-Json
        if ($created.changedCount -ne 1) { throw '桌面链接创建结果不符。' }
        Test-LinkTarget (Join-Path $links 'PlcMcgsSync.lnk')
        # 源码目录不能卸载指向另一份安装的链接。
        $foreign = (& "$PSScriptRoot\Install-Shortcuts.ps1" -Uninstall -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($foreign.conflictCount -ne 1 -or $foreign.changedCount -ne 0) { throw '未识别不同安装目录的同名链接。' }
        $summary.ForeignLinkProtected = $true
        $again = (& $installer -AutoStartTray -DesktopShortcut -TargetDir $links) | ConvertFrom-Json
        if ($again.changedCount -ne 1 -or 'Keep' -notin $again.actions.action) { throw '重复安装处理异常。' }
        $trayLink = Join-Path $links 'PlcMcgsSync-Tray.lnk'
        Test-LinkTarget $trayLink -Tray
        $summary.TrayMinimized = $true

        # 只允许升级同目录、参数完全匹配的旧链接，其他修改应判为冲突。
        $legacyArgs = $created.actions[0].arguments
        Set-TestStartupArguments "$legacyArgs -EngineOnly"
        $modified = (& $installer -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($modified.conflictCount -ne 1) { throw '未保护参数被修改的链接。' }
        Set-TestStartupArguments $legacyArgs
        $legacyRemove = (& $installer -Uninstall -AutoStartTray -TargetDir $links -DryRun) | ConvertFrom-Json
        if ($legacyRemove.actions[0].action -ne 'Remove') { throw '未识别旧版登录链接。' }
        $updated = (& $installer -AutoStartTray -TargetDir $links) | ConvertFrom-Json
        if ($updated.changedCount -ne 1 -or $updated.actions[0].action -ne 'Update') {
            throw '旧版登录链接升级异常。'
        }
        Test-LinkTarget $trayLink -Tray
        $summary.LegacyTrayUpgraded = $true
        $removed = (& $installer -Uninstall -TargetDir $links) | ConvertFrom-Json
        if ($removed.changedCount -ne 2 -or (Get-ChildItem -Force -LiteralPath $links)) {
            throw '未清理全部隔离快捷方式。'
        }
        $summary.ShortcutsReadBackAndRemoved = $removed.changedCount
        & '.\Verify-Bundle.ps1'
        if ($LASTEXITCODE -ne 0) { throw '自检后包内文件不一致。' }
    } finally { Pop-Location }
} finally {
    $env:MCGS_ENGINEERING_ROOT = $savedBridge
    $scratch = Get-Item -LiteralPath $work -Force
    if ($scratch.Parent.FullName.TrimEnd('\') -ne $parent -or $scratch.Name -ne $name -or
        $name -notmatch '^PlcMcgsSync-test-[a-f0-9]{32}$' -or
        ($scratch.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw "拒绝清理异常路径 $work" }
    Remove-Item -LiteralPath $scratch.FullName -Recurse -Force
    if (Test-Path -LiteralPath $work) { throw "临时目录未清理 $work" }
    if ((Get-FileHash -LiteralPath $collector).Hash -ne $before.Hash) { throw '源采集器哈希发生变化。' }
    $appExe = [IO.Path]::ChangeExtension((Join-Path $root $appDll), '.exe')
    if ((Get-FileHash -LiteralPath $appExe).Hash -ne $requirements.AppExeSha256) {
        throw '源桌面 EXE 哈希发生变化。'
    }
    if ((Get-FileHash -LiteralPath (Join-Path $root $appDll)).Hash -ne $requirements.AppSha256) {
        throw '源桌面 DLL 与定版哈希不符。'
    }
}
$summary.CollectorSha256 = $before.Hash
$summary.Cleaned = $true
$summary | ConvertTo-Json -Depth 5
exit 0
