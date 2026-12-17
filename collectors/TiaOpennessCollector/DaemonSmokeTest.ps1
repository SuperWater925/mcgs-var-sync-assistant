#requires -Version 7.0
<#
.SYNOPSIS
    校验 Release 采集器的 UTF-8 管道协议、错误恢复和退出行为。
.DESCRIPTION
    在当前脚本目录运行 .\DaemonSmokeTest.ps1。仅启动此目录的采集器子进程。
    全部工程参数均为不存在的随机路径，不创建文件、不枚举会话、不打开工程。
    成功时报告进程数、JSON 响应数和断言数。失败或超时立即抛错。
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'bin\Release\net48\TiaOpennessCollector.exe'
$missing = Join-Path $PSScriptRoot ([guid]::NewGuid().ToString('N') + '.ap21')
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

function Invoke-CollectorCase([string]$Case) {
    $start = [System.Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $exe
    # A non-existent override keeps discovery local to the test, with no registry probing.
    $start.Environment['TIA_OPENNESS_DIR'] = $missing
    $start.WorkingDirectory = $PSScriptRoot
    $start.CreateNoWindow = $true
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $start.RedirectStandardOutput = $start.RedirectStandardError = $true
    $start.StandardInputEncoding = $start.StandardOutputEncoding = $start.StandardErrorEncoding = $utf8
    $daemon = $Case -in 'shutdown', 'eof'
    if ($daemon) { $start.ArgumentList.Add('daemon') }
    elseif ($Case -eq 'bad-option') {
        $start.ArgumentList.Add('inspect')
        $start.ArgumentList.Add('--invalid-option')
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
            if (-not $daemon) {
                Assert-CollectorError (Read-CollectorReply $child $Case) 'INVALID_ARGUMENT' $Case
            }
        }
        if (-not $child.WaitForExit($timeoutMs)) { throw "等待进程退出超时 · $Case" }
        Read-CollectorReply $child $Case -End
        if (-not $errors.Wait($timeoutMs)) { throw "等待诊断流关闭超时 · $Case" }
        $expectedExit = if ($daemon) { 0 } else { 2 }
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
Assert-CollectorProtocol (-not (Test-Path -LiteralPath $missing)) '随机工程路径必须不存在'
foreach ($caseName in 'shutdown', 'eof', 'no-args', 'bad-option') { Invoke-CollectorCase $caseName }
Assert-CollectorProtocol (-not (Test-Path -LiteralPath $missing)) '测试结束时出现意外工程文件'
Assert-CollectorProtocol (-not (Test-Path -LiteralPath "$missing.out")) '参数校验不应创建导出目录'
"PASS  daemon / EOF / CLI  |  $($stats.Processes) 个子进程  |  $($stats.Replies) 条 JSON 回执  |  $($stats.Checks) 项断言"
