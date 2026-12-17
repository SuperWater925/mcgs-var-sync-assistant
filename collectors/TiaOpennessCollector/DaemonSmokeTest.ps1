#requires -Version 7.0
<#
.SYNOPSIS
    校验 Release 采集器版本、UTF-8 管道协议、分组路径、增量复用和退出行为。
.DESCRIPTION
    在当前脚本目录运行 .\DaemonSmokeTest.ps1。仅启动采集器和 PoolChecks 离线探针。
    采集器使用不存在的随机工程路径，探针继承父进程的临时目录。均不枚举真实会话或打开工程。
    成功时报告进程数、JSON 响应数和断言数。失败或超时立即抛错。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'bin\Release\net48\TiaOpennessCollector.exe'
$poolExe = Join-Path $PSScriptRoot 'PoolChecks\bin\Release\net48\PoolChecks.exe'
$missing = Join-Path $PSScriptRoot ('Ambiguous Pro DB or table 拒绝访问-' + [guid]::NewGuid().ToString('N') + '.ap21')
$schema = 'tia-openness-collector/v1'
$timeoutMs = 15000
$utf8 = [System.Text.UTF8Encoding]::new($false, $true)
$stats = @{ Processes = 0; Replies = 0; Checks = 0 }

function Assert-CollectorProtocol([bool]$Condition, [string]$Step) {
    if (-not $Condition) { throw "采集器协议校验失败 · $Step" }
    $stats.Checks++
}

function Read-CollectorReply([System.Diagnostics.Process]$Child, [string]$Step, [switch]$End) {
    $pending = $Child.StandardOutput.ReadLineAsync()
    if (-not $pending.Wait($timeoutMs)) { throw "等待标准输出超时 · $Step" }
    $line = $pending.GetAwaiter().GetResult()
    if ($End) {
        Assert-CollectorProtocol ($null -eq $line) "$Step 出现尾随输出 <$line>"
        return
    }
    Assert-CollectorProtocol (-not [string]::IsNullOrWhiteSpace($line)) "$Step 缺少响应"
    $response = ConvertFrom-Json -InputObject $line -AsHashtable -NoEnumerate
    Assert-CollectorProtocol ($response -is [System.Collections.IDictionary] -and $response['ok'] -is [bool]) "$Step 无效 JSON 回执 <$line>"
    $stats.Replies++
    return $response
}

function Assert-CollectorError($Response, [string]$Code, [string]$Step) {
    Assert-CollectorProtocol (-not $Response['ok'] -and $Response['error_code'] -ceq $Code) "$Step 应返回 $Code，实际为 $($Response['error_code'])"
    Assert-CollectorProtocol ($Response['schema'] -ceq $schema -and $Response['error'] -is [string] -and
        -not [string]::IsNullOrWhiteSpace($Response['error'])) "$Step 缺少错误描述或协议版本"
    Assert-CollectorProtocol ($Response['open_projects'] -is [array] -and $Response['open_projects'].Count -eq 0) "$Step 应返回空工程数组"
}

function Invoke-CollectorRequest([System.Diagnostics.Process]$Child, [hashtable]$Request, [string]$ExpectedError = '') {
    $command = $Request.command
    $step = "$command / $($Request.id)"
    if ($Request.ContainsKey('project')) {
        Assert-CollectorProtocol (-not (Test-Path -LiteralPath $Request.project)) "$step 禁止使用已存在路径"
    }
    $Child.StandardInput.WriteLine((ConvertTo-Json -InputObject $Request -Compress))
    $response = Read-CollectorReply $Child $step
    Assert-CollectorProtocol ($response.Contains('id') -and [object]::Equals($Request.id, $response['id'])) "$step 未原样保留 id"
    if ($ExpectedError) {
        Assert-CollectorError $response $ExpectedError $step
        if ($ExpectedError -eq 'PROJECT_NOT_FOUND') {
            Assert-CollectorProtocol ($response['error'] -ceq $Request.project) "$step 工程路径应完整保留"
        }
        if ($command -in 'inspect', 'export') {
            $metric = if ($command -eq 'inspect') { 'inventory_ms' } else { 'collection_ms' }
            Assert-CollectorProtocol ($response['reused_connection'] -eq $false -and
                $response['connect_ms'] -is [long] -and $response['connect_ms'] -ge 0 -and
                $response[$metric] -is [long] -and $response[$metric] -ge 0) "$step 计时与连接状态"
        }
        return
    }
    Assert-CollectorProtocol ($response['ok'] -and $response['command'] -ceq $command) "$step 命令回执"
    if ($command -eq 'ping') {
        Assert-CollectorProtocol ($response['schema'] -ceq $schema -and $response['pid'] -eq $Child.Id) "$step 进程身份"
        Assert-CollectorProtocol ($response['attached_sessions'] -is [array] -and $response['attached_sessions'].Count -eq 0) "$step 应无连接"
    } elseif ($command -eq 'disconnect') {
        Assert-CollectorProtocol ($response['disconnected'] -is [long] -and $response['disconnected'] -eq 0) "$step 应断开零个连接"
    }
}

function Assert-FolderProbe([System.Diagnostics.Process]$Child) {
    $nested = @('GroupA', 'SubB')
    $expected = @(
        @{ Source = 'Top';     Inventory = 'db_inventory';        Rel = 'db/Top.xml';             Folder = @();        Unit = $null }
        @{ Source = 'Nested';  Inventory = 'db_inventory';        Rel = 'db/Nested.xml';          Folder = $nested;     Unit = $null }
        @{ Source = 'Signals'; Inventory = 'tag_table_inventory'; Rel = 'tag_tables/Signals.xml'; Folder = $nested;     Unit = $null }
        @{ Source = 'Recipe';  Inventory = 'udt_inventory';       Rel = 'types/Recipe.xml';       Folder = $nested;     Unit = $null }
        @{ Source = 'UnitDb';  Inventory = 'db_inventory';        Rel = 'db/UnitDb.xml';          Folder = @('Sub1');   Unit = 'Unit1' }
    )
    $stages = @(
        @{ Id = 'inspect'; Command = 'inspect' }
        @{ Id = 'first';   Command = 'export'; Exported = 5; Reused = 0 }
        @{ Id = 'warm';    Command = 'export'; Exported = 0; Reused = 5 }
        @{ Id = 'moved';   Command = 'export'; Exported = 1; Reused = 4 }
        @{ Id = 'legacy';  Command = 'export'; Exported = 5; Reused = 0 }
    )
    foreach ($stage in $stages) {
        $step = "folder-probe / $($stage.Id)"
        $reply = Read-CollectorReply $Child $step
        Assert-CollectorProtocol ($reply['ok'] -and [object]::Equals($reply['schema'], $schema) -and
            [object]::Equals($reply['command'], $stage.Command) -and [object]::Equals($reply['id'], $stage.Id)) "$step 回执顺序或协议错误"
        $inspect = $stage.Command -ceq 'inspect'
        if ($inspect) {
            Assert-CollectorProtocol ($reply['cpus'] -is [array] -and $reply['cpus'].Count -gt 0 -and
                $reply['cpus'][0] -is [System.Collections.IDictionary]) "$step 缺少 CPU 清单"
            $cpu = $reply['cpus'][0]
            foreach ($inventory in 'db_inventory', 'tag_table_inventory', 'udt_inventory') {
                $count = @($expected | Where-Object { $_.Inventory -ceq $inventory }).Count
                Assert-CollectorProtocol ($cpu[$inventory] -is [array] -and $cpu[$inventory].Count -eq $count) "$step $inventory 应有 $count 项"
            }
        } else {
            Assert-CollectorProtocol ($reply['exported_count'] -is [long] -and $reply['exported_count'] -eq $stage.Exported -and
                $reply['reused_count'] -is [long] -and $reply['reused_count'] -eq $stage.Reused) "$step 应导出 $($stage.Exported) 项并复用 $($stage.Reused) 项"
            $index = $reply['cache_index']
            Assert-CollectorProtocol ($index -is [System.Collections.IDictionary] -and $index.Count -eq $expected.Count) "$step 缓存索引应有五项"
        }
        foreach ($item in $expected) {
            $label = "$step / $($item.Rel)"
            if ($inspect) {
                $rows = @($cpu[$item.Inventory] | Where-Object {
                    $_ -is [System.Collections.IDictionary] -and [object]::Equals($_['source_name'], $item.Source)
                })
                Assert-CollectorProtocol ($rows.Count -eq 1) "$label 清单中的 source_name 应唯一"
                $row = $rows[0]
            } else {
                $row = $index[$item.Rel]
                Assert-CollectorProtocol ($index.Keys -ccontains $item.Rel -and $row -is [System.Collections.IDictionary] -and
                    [object]::Equals($row['source_name'], $item.Source)) "$label 缓存键与 source_name 不匹配"
            }
            Assert-CollectorProtocol ($row.Contains('unit_name') -and [object]::Equals($row['unit_name'], $item.Unit)) "$label 软件单元不匹配"
            $folder = $item.Folder
            if ($item.Source -ceq 'Nested' -and $stage.Id -cin 'moved', 'legacy') { $folder = @('GroupA', 'Moved') }
            $path = $row['folder_path']
            Assert-CollectorProtocol ($path -is [array] -and $path.Length -eq $folder.Length) "$label folder_path 应为 $($folder.Length) 层数组"
            for ($i = 0; $i -lt $folder.Length; $i++) {
                Assert-CollectorProtocol ([object]::Equals($path[$i], $folder[$i])) "$label 分组第 $($i + 1) 层应为 $($folder[$i])"
            }
        }
    }
}

function Assert-SaveStateProbe([System.Diagnostics.Process]$Child) {
    $states = @(
        @{ Label = 'saved';   Modified = $false; Known = $true;  Preview = $false }
        @{ Label = 'dirty';   Modified = $true;  Known = $true;  Preview = $true  }
        @{ Label = 'unknown'; Modified = $null;  Known = $false; Preview = $true  }
    )
    foreach ($mode in 'attach', 'headless') {
        $root = $null
        $previousPreview = $null
        foreach ($state in $states) {
            $step = "$mode-$($state.Label)"
            $reply = Read-CollectorReply $Child $step
            Assert-CollectorProtocol ($reply.ok -and $reply.schema -ceq $schema -and $reply.command -ceq 'export' -and
                $reply.id -ceq $step -and $reply.access_mode -ceq $mode) "$step 回执身份"
            foreach ($key in 'project', 'project_before', 'project_after') {
                Assert-CollectorProtocol ($reply[$key].Contains('is_modified') -and
                    [object]::Equals($reply[$key]['is_modified'], $state.Modified)) "$step $key 保存状态"
            }
            $capture = $reply.capture
            Assert-CollectorProtocol ([object]::Equals($capture.save_state_known, $state.Known) -and
                [object]::Equals($capture.preview_only, $state.Preview)) "$step 预览及保存状态标志"
            Assert-CollectorProtocol ($capture.complete -and $capture.saved_revision_stable -and
                $reply.reused_count -eq 0 -and $reply.removed_count -eq 0) "$step 完整性与复用计数"
            if ($state.Preview) {
                Assert-CollectorProtocol ([IO.Path]::GetDirectoryName($reply.raw_root) -ceq $root -and
                    [IO.Path]::GetFileName($reply.raw_root) -cmatch '^\.preview-[0-9a-f]{32}$' -and
                    $reply.raw_root -cne $previousPreview) "$step 预览目录未隔离"
                Assert-CollectorProtocol ($reply.exported_count -eq 1 -and $reply.warnings.Count -gt 0 -and
                    -not $reply.cache_index.Contains('db/Prior.xml')) "$step 预览沿用了旧清单或缺少警告"
                $previousPreview = $reply.raw_root
            } else {
                $root = $reply.raw_root
                Assert-CollectorProtocol ([IO.Path]::GetFileName($root) -ceq $mode -and
                    $reply.exported_count -eq 2 -and $reply.cache_index.Contains('db/Prior.xml')) "$step 正式缓存基线"
            }
        }
    }
}

function Invoke-CollectorCase([string]$Case) {
    $start = [System.Diagnostics.ProcessStartInfo]::new()
    $probe = $Case -in 'folder-probe', 'save-state-probe'
    $start.FileName = if ($probe) { $poolExe } else { $exe }
    # A non-existent override keeps discovery local to the test, with no registry probing.
    $start.Environment['TIA_OPENNESS_DIR'] = $missing
    $start.WorkingDirectory = $PSScriptRoot
    $start.CreateNoWindow = $true
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $start.RedirectStandardOutput = $start.RedirectStandardError = $true
    $start.StandardInputEncoding = $start.StandardOutputEncoding = $start.StandardErrorEncoding = $utf8
    $daemon = $Case -in 'shutdown', 'eof'
    if ($daemon) { $start.ArgumentList.Add('daemon') }
    elseif ($probe) { $start.ArgumentList.Add("--$Case") }
    elseif ($Case -eq 'bad-option') {
        $start.ArgumentList.Add('inspect')
        $start.ArgumentList.Add('--invalid-option')
    } elseif ($Case -eq 'missing-project') {
        $start.ArgumentList.Add('inspect')
        $start.ArgumentList.Add('--project')
        $start.ArgumentList.Add($missing)
    }

    $child = [System.Diagnostics.Process]::Start($start)
    try {
        $stats.Processes++
        $errors = $child.StandardError.ReadToEndAsync()
        $child.StandardInput.AutoFlush = $true
        if ($daemon) {
            $ready = Read-CollectorReply $child 'ready'
            Assert-CollectorProtocol ($ready['ok'] -and $ready['command'] -ceq 'daemon' -and
                $ready['schema'] -ceq $schema -and $ready['event'] -ceq 'ready') 'ready 握手'
            Assert-CollectorProtocol ($ready['pid'] -is [long] -and $ready['pid'] -eq $child.Id -and
                $ready['installed_versions'] -is [array] -and $ready['installed_version_keys'] -is [array]) 'ready 进程和版本列表'
        }
        if ($Case -eq 'shutdown') {
            Assert-CollectorProtocol ($ready.installed_version_keys.Count -eq 0) '离线模式不得加载本机 PublicAPI'
            Invoke-CollectorRequest $child @{ id = '温区一·回读'; command = 'ping' }
            foreach ($badLine in @('{"command":','{command:"ping"}','{"command":"ping","command":"ping"}','[]','')) {
                $child.StandardInput.WriteLine($badLine)
                Assert-CollectorError (Read-CollectorReply $child '非法 JSON') 'INVALID_ARGUMENT' '非法 JSON'
            }
            Invoke-CollectorRequest $child @{ id = '未知'; command = 'not-a-command' } 'INVALID_ARGUMENT'
            Invoke-CollectorRequest $child @{ id = '额外字段'; command = 'inspect'; project = $missing; unexpected = 1 } 'PROJECT_NOT_FOUND'
            Invoke-CollectorRequest $child @{ id = '错误类型'; command = 'inspect'; project = $missing; allow_headless_open = 'false' } 'INVALID_ARGUMENT'
            Invoke-CollectorRequest $child @{ id = '缺工程'; command = 'inspect' } 'INVALID_ARGUMENT'
            Invoke-CollectorRequest $child @{ id = '缺导出目录'; command = 'export'; project = $missing } 'INVALID_ARGUMENT'
            Invoke-CollectorRequest $child @{ id = '错误扩展名'; command = 'inspect'; project = "$missing.invalid" } 'INVALID_ARGUMENT'
            foreach ($ext in 'ap14','ap15','AP15_1','ap16','ap17','ap18','ap19','ap20','AP21','ap13','ap14_1','ap15_0','ap15_2','ap16_1','ap22','ZAP30_2','Als19','ams24') {
                $project = [IO.Path]::ChangeExtension($missing, $ext)
                Assert-CollectorProtocol (-not (Test-Path -LiteralPath $project)) "不存在的测试工程 $ext"
                Invoke-CollectorRequest $child @{ id = "工程不存在-$ext"; command = 'inspect'; project = $project } 'PROJECT_NOT_FOUND'
                Invoke-CollectorRequest $child @{ id = "禁止导出-$ext"; command = 'export'; project = $project;
                    out_dir = "$missing.out" } 'PROJECT_NOT_FOUND'
            }
            foreach ($ext in 'ap+15','ap15_','ap','als8_4_2','zap15.2','ams_1') {
                Invoke-CollectorRequest $child @{ id = "无效-$ext"; command = 'inspect';
                    project = [IO.Path]::ChangeExtension($missing, $ext) } 'INVALID_ARGUMENT'
            }
            Invoke-CollectorRequest $child @{ id = '导出参数'; command = 'export'; project = $missing;
                cpu = '--CPU_一'; allow_unsaved = $true; out_dir = "$missing.out"; cache_index = "$missing.json";
                force_full = $false; allow_headless_open = $false } 'PROJECT_NOT_FOUND'
            Invoke-CollectorRequest $child @{ id = '预览类型'; command = 'export'; project = $missing;
                out_dir = "$missing.out"; allow_unsaved = 'true' } 'INVALID_ARGUMENT'
            Invoke-CollectorRequest $child @{ id = [long]731; command = 'ping' }
            Invoke-CollectorRequest $child @{ id = '全部断开'; command = 'disconnect' }
            $child.StandardInput.WriteLine('{"id":"空路径","command":"disconnect","project":""}')
            $empty = Read-CollectorReply $child '空路径'
            Assert-CollectorProtocol ($empty['ok'] -and $empty['id'] -ceq '空路径' -and $empty['disconnected'] -eq 0) '空路径断开'
            Invoke-CollectorRequest $child @{ id = '指定断开'; command = 'disconnect'; project = $missing }
            Invoke-CollectorRequest $child @{ id = '退出'; command = 'shutdown' }
            # The daemon must exit on shutdown even with stdin still open.
        } else {
            $child.StandardInput.Close()
            if ($Case -eq 'save-state-probe') {
                Assert-SaveStateProbe $child
            } elseif ($Case -eq 'folder-probe') {
                Assert-FolderProbe $child
            } elseif ($Case -eq 'missing-project') {
                $reply = Read-CollectorReply $child $Case
                Assert-CollectorError $reply 'PROJECT_NOT_FOUND' $Case
                Assert-CollectorProtocol ($reply['command'] -ceq 'inspect' -and $reply['error'] -ceq $missing) 'CLI 错误码与关键词路径'
            } elseif (-not $daemon) {
                Assert-CollectorError (Read-CollectorReply $child $Case) 'INVALID_ARGUMENT' $Case
            }
        }
        if (-not $child.WaitForExit($timeoutMs)) { throw "等待进程退出超时 · $Case" }
        Read-CollectorReply $child $Case -End
        if (-not $errors.Wait($timeoutMs)) { throw "等待诊断流关闭超时 · $Case" }
        $expectedExit = if ($daemon -or $probe) { 0 } elseif ($Case -eq 'missing-project') { 1 } else { 2 }
        Assert-CollectorProtocol ($child.ExitCode -eq $expectedExit) "$Case 退出码 $($child.ExitCode) · $($errors.GetAwaiter().GetResult())"
    } finally {
        try {
            if (-not $child.HasExited) {
                $child.StandardInput.Close()
                if (-not $child.WaitForExit(2000)) { $child.Kill(); $child.WaitForExit(2000) | Out-Null }
            }
        } finally { $child.Dispose() }
    }
}

Assert-CollectorProtocol (Test-Path -LiteralPath $exe -PathType Leaf) "未找到 $exe"
$version = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($exe)
$assemblyVersion = [System.Reflection.AssemblyName]::GetAssemblyName($exe).Version.ToString()
Assert-CollectorProtocol ($version.ProductVersion -ceq '0.1.3') "ProductVersion 应为 0.1.3，实际为 $($version.ProductVersion)"
Assert-CollectorProtocol ($version.FileVersion -ceq '0.1.3.0') "FileVersion 应为 0.1.3.0，实际为 $($version.FileVersion)"
Assert-CollectorProtocol ($assemblyVersion -ceq '0.1.3.0') "AssemblyVersion 应为 0.1.3.0，实际为 $assemblyVersion"
Assert-CollectorProtocol (Test-Path -LiteralPath $poolExe -PathType Leaf) "未找到 $poolExe"
Assert-CollectorProtocol (-not (Test-Path -LiteralPath $missing)) '随机工程路径必须不存在'
foreach ($caseName in 'shutdown', 'eof', 'no-args', 'bad-option', 'missing-project', 'folder-probe', 'save-state-probe') { Invoke-CollectorCase $caseName }
Assert-CollectorProtocol (-not (Test-Path -LiteralPath $missing)) '测试结束时出现意外工程文件'
Assert-CollectorProtocol (-not (Test-Path -LiteralPath "$missing.out")) '参数校验不应创建导出目录'
"PASS  daemon / EOF / CLI / folder-probe / save-state-probe  |  $($stats.Processes) 个子进程  |  $($stats.Replies) 条 JSON 回执  |  $($stats.Checks) 项断言"
