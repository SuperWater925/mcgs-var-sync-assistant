using System;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class UpgradeTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool ok, string step)
        {
            if (!ok) throw new Exception("升级自检失败 · " + step);
            checks++;
        }
        Check(StartupOptions.Parse([], _ => null).Address == EngineApiClient.DefaultUrl, "default port");
        var options = StartupOptions.Parse(["--port", "28341"], _ => null);
        Check(options.Address == "http://127.0.0.1:28341", "custom loopback");
        Check(StartupOptions.Parse(["--port", "65535"], _ => null).Port == 65535, "upper bound");
        Check(StartupOptions.Parse(["--port", "1"], _ => null).Port == 1, "lower bound");
        foreach (var args in new string[][] {
            ["--port"], ["--port", "0"], ["--port", "-1"], ["--port", "65536"], ["--port", "12.5"],
            ["--port", "http://example.org"], ["--port", "123", "--port", "124"], ["--port", "999999999999"] })
        {
            try { StartupOptions.Parse(args, _ => null); throw new Exception("未拦截非法端口"); }
            catch (ArgumentException) { checks++; }
        }

        int identityExchanges = await CheckEngineIdentityAsync(Check);
        identityExchanges += await InstanceBindingTests.RunAsync(Check);
        using var wire = new ContractTransport(options.Address);
        using var http = new HttpClient(wire) { BaseAddress = options.Endpoint };
        var client = new EngineApiClient(http);
        wire.Expect("GET /api/health", """
            {"ok":true,"service":"PlcMcgsSync.Engine","version":"0.4","active_watchers":[],
             "state_dir":"D:\\state","log_path":"D:\\logs\\engine.log"}
            """);
        var health = await client.HealthAsync();
        Check(health.Version == "0.4" && health.CodeRoot == null, "无启动配置的自定义端口兼容旧服务");
        var paths = options.DescribePaths(null, @"D:\产品");
        Check(paths.Contains(@"D:\产品\engine\state\engine.28341.log") && paths.Contains("engine.28341.err.log")
            && paths.Contains("registry.sqlite3.state"), "port-specific script diagnostic paths");
        Check(options.DescribePaths(health, null).Contains(@"D:\logs\engine.log") &&
            options.DescribePaths(health, null).Contains(@"D:\state"), "engine-supplied diagnostic paths");
        Check(health.StateDir == @"D:\state" && health.LogPath == @"D:\logs\engine.log", "diagnostic paths");

        int pairs = 0;
        foreach (var (plc, extension) in new[]
        {
            ("tia_portal", "ap21"), ("inovance_ifa", "fasln"), ("tabular_plc", "xlsx"), ("codesys_plcopen", "xml")
        })
        foreach (var (hmi, ext) in new[] { ("mcgs_stu", "MCS"), ("mcgs_pro", "MCP") })
        {
            string cpu = plc == "tia_portal" ? "PLC_1" : "";
            var draft = new BindingInfo
            {
                Name = "试验站", PlcPlatform = plc, PlcProjectPath = $@"D:\样例\工艺.{extension}", PlcCpu = cpu,
                HmiPlatform = hmi, HmiProjectPath = $@"D:\样例\屏.{ext}", HmiDevice = "设备0"
            };
            var config = new PlatformOptions("GVL_A，GVL_B", true, Vendor: "Modbus", Prefixes: "温度,压力");
            Check(config.Prepare(new BindingInfo(), draft, out var valid) == null, "platform form " + plc + hmi);
            object filter = plc switch
            {
                "tia_portal" => new { },
                "inovance_ifa" => new { ifa_mode = "openapi", ifa_addr = "http://127.0.0.1:9000", include_gvls = new[] { "GVL_A", "GVL_B" } },
                _ => new { vendor = "Modbus", include_prefixes = new[] { "温度", "压力" } }
            };
            string expected = JsonSerializer.Serialize(new
            {
                name = "试验站", plc_platform = plc, plc_project_path = draft.PlcProjectPath, plc_cpu = cpu,
                plc_filter = filter, hmi_platform = hmi, hmi_project_path = draft.HmiProjectPath,
                hmi_device = "设备0", hmi_mode = "auto", sync_policy = "option_a", s7plus_direction_policy = "native", auto_watch_enabled = false
            });
            var returned = expected[..^1] + ""","binding_id":"p","native_compile_verified":false}""";
            wire.Expect("POST /api/bindings", """{"ok":true,"binding":""" + returned + "}", expected);
            var saved = await client.SaveBindingAsync(valid);
            Check(saved.PlcPlatform == plc && saved.HmiPlatform == hmi && saved.PlcFilter.Count == valid.PlcFilter.Count &&
                saved.HmiMode == "auto", "platform round trip");
            Check(new BindingRow(saved, false).Platform != plc, "Chinese platform name");
            ++pairs;
        }
        Check(pairs == 8, "4 × 2 platform coverage");
        const string plan = """
            {"run_id":"r","binding_id":"live","policy":"option_a","generated_at":"t",
             "summary":{"total_items":0,"auto_apply_count":0,"require_confirm_count":0},"items":[]}
            """;
        wire.Expect("POST /api/bindings/live/scan", """
            {"ok":true,"run_id":"r","execution_mode":"offline_mcs","native_compile_verified":false,"plan":
            """ + plan + "}", """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var scan = await client.ScanAsync("live", new());
        Check(ExecutionBadge.From(scan.Plan).Label == "离线写入 · 需打开软件检查", "scan envelope");
        wire.Expect("GET /api/bindings/live/runs", """
            {"ok":true,"runs":[{"binding_id":"live","run_id":"r","status":"applied","execution_mode":"online_pro",
            "native_compile_verified":true,"plan":
            """ + plan + "}]}");
        var run = (await client.GetRunsAsync("live")).Single();
        Check(ExecutionBadge.From(run.Plan).Label == "在线同步 · 已编译检查", "history envelope and online_pro");
        foreach (var (mode, native, label) in new[]
        {
            ("online_stu", true, "在线同步 · 已编译检查"), ("online_pro", false, "在线同步 · 待检查"),
            ("online_stu_freetag", true, "在线同步 · 已编译检查"), ("offline_mcs_freetag", true, "离线写入 · 需打开软件检查"),
            ("offline_mcp", false, "离线写入 · 需打开软件检查"), ("unknown", true, "请确认写入方式")
        })
        {
            wire.Expect("POST /api/bindings/live/apply", JsonSerializer.Serialize(new
            {
                ok = true, run_id = "r", status = "applied", applied_count = 1, skipped_count = 0,
                execution_mode = mode, native_compile_verified = native
            }), """{"run_id":"r","item_ids":["x"],"rename_modes":{},"dry_run":false}""");
            var result = await client.ApplyAsync("live", new("r", ["x"], new(), false));
            Check(result.NativeCompileVerified == native && ExecutionBadge.From(result).Label == label, mode + " " + label);
        }
        var noProof = new ApplyResult("r", "applied", 1, 0) { ExecutionMode = "online_stu" };
        Check(ExecutionBadge.From(noProof, run).Label == "在线同步 · 待检查", "no inherited F4");
        Check(ExecutionBadge.From(noProof with { Status = "dry_run", NativeCompileVerified = true }).Label != "在线同步 · 已编译检查", "dry run");
        Check(ExecutionBadge.From(noProof with { Receipt = new() { NativeCompileVerified = true } }).Label == "在线同步 · 已编译检查", "nested receipt");
        Check(ExecutionBadge.From(new ExecutionEvidence()).Label == "请确认写入方式", "legacy unknown");
        var deletion = new DiffItem { Action = "DELETE", HmiReferences = ["画面 1", "曲线 2", "策略 3"] };
        var row = new ReviewRow(deletion, true, false);
        Check(row.ReferenceLines.SequenceEqual(new[] { "1.  画面 1", "2.  曲线 2", "3.  策略 3" }) &&
            row.Available && !row.Safe && !row.Selected && row.Impact.Contains("3"), "full reference details");
        Check(new ReviewRow(deletion with { Action = "VISIBILITY_REVOKED", HmiReferences = null }, true, false)
            is { Available: true, Selected: false }, "missing reference result");
        Check(new ReviewRow(deletion with { HmiReferences = [] }, true, false) is { Safe: true, Selected: true },
            "verified empty scan");
        wire.AssertComplete();
        return (checks, identityExchanges + wire.Count);
    }

    private static async Task<int> CheckEngineIdentityAsync(Action<bool, string> check)
    {
        int exchanges = 0;
        string root = Path.TrimEndingDirectorySeparator(AppContext.BaseDirectory);
        string otherRoot = Path.GetFullPath(Path.Combine(root, ".."));
        string db = Path.Combine(root, "engine", "state", "registry.sqlite3");
        string external = Path.Combine(otherRoot, "共享记录", "registry.sqlite3");
        var local = new StartupOptions(EngineRoot: root);
        var legacy = new { ok = true, service = "PlcMcgsSync.Engine", version = "0.1.2", active_watchers = new[] { "b1" } };
        var current = new
        {
            legacy.ok, legacy.service, version = "0.1.3", legacy.active_watchers,
            code_root = root, db_path = db, pid = 3210, instance_id = "instance-a",
            python_executable = Path.Combine(otherRoot, "Python311", "python.exe"),
            process_started_at = "2026-01-02T03:04:05Z"
        };

        // Only the in-memory handler can receive requests, including for default loopback addresses.
        async Task<HealthInfo> Probe(StartupOptions? options, object response, Uri? address = null)
        {
            var endpoint = address ?? options?.Endpoint ?? new Uri(EngineApiClient.DefaultUrl);
            using var wire = new ContractTransport(endpoint.GetLeftPart(UriPartial.Authority));
            using var http = new HttpClient(wire) { BaseAddress = endpoint };
            wire.Expect($"GET {endpoint.AbsolutePath.TrimEnd('/')}/api/health", JsonSerializer.Serialize(response));
            try { return await new EngineApiClient(http, options).HealthAsync(); }
            finally
            {
                wire.AssertComplete();
                exchanges += wire.Count;
            }
        }

        async Task Reject(StartupOptions? options, object response, string label, Uri? address = null)
        {
            try { await Probe(options, response, address); }
            catch (EngineIdentityException ex)
            {
                check(ex.Message.Contains("脚本") && ex.Message.Contains("端口"), label);
                return;
            }
            throw new InvalidOperationException("未拒绝不可信的服务身份 · " + label);
        }

        var health = await Probe(local, current);
        check(health.Service == current.service && health.Version == current.version && health.ActiveWatchers is ["b1"] &&
            health.CodeRoot == root && health.DbPath == db && health.Pid == current.pid && health.InstanceId == current.instance_id &&
            health.PythonExecutable == current.python_executable && health.ProcessStartedAt == current.process_started_at,
            "完整健康回执保留服务、监控和进程身份");
        var explicitDb = local with { Db = external };
        var portable = current with { db_path = external, python_executable = Path.Combine(root, "runtime", "python", "python.exe") };
        check((await Probe(local, portable)).DbPath == external, "同目录可用外置台账和便携解释器");
        check((await Probe(explicitDb, portable with
        {
            code_root = root.ToUpperInvariant() + "/", db_path = external.ToUpperInvariant()
        })).Pid == current.pid, "规范化目录尾分隔符及目录和显式台账的大小写");
        await Reject(local, current with { code_root = otherRoot }, "系统解释器和当前目录台账不能证明代码根");
        await Reject(explicitDb, portable with { code_root = otherRoot }, "共用外置台账不能跨目录复用");
        await Reject(explicitDb, current, "同一目录但显式台账不同");
        await Reject(local, current with { code_root = "." }, "相对代码根");
        string absent = Path.Combine(root, "missing-" + Guid.NewGuid().ToString("N"));
        await Reject(local with { EngineRoot = absent }, current with { code_root = absent }, "同名目录实际不存在");
        await Reject(local, current with { db_path = "registry.sqlite3" }, "相对台账");
        await Reject(local with { Db = root }, current with { db_path = root }, "显式台账指向现有目录");
        await Reject(local, current with { db_path = db + Path.DirectorySeparatorChar }, "台账以目录分隔符结尾");
        await Reject(local, current with { python_executable = "python.exe" }, "相对解释器路径");
        await Reject(local, current with { pid = 0 }, "无效进程号");
        var quotedPid = JsonSerializer.SerializeToNode(current)!.AsObject();
        quotedPid["pid"] = "3210";
        await Reject(local, quotedPid, "进程号必须是 JSON 整数");
        await Reject(local, current with { instance_id = " " }, "空白实例标识");
        await Reject(local, current with { instance_id = "实例-a" }, "实例标识必须为 ASCII");
        await Reject(local, current with { instance_id = "a\r\nb" }, "实例标识拒绝换行");
        await Reject(local, current with { code_root = " " }, "空白程序目录");
        await Reject(local, current with { process_started_at = "invalid" }, "无效启动时间");
        await Reject(local, current with { process_started_at = "2026-01-02T03:04:05" }, "启动时间缺少 UTC 标识");
        check((await Probe(local, current with { process_started_at = "2026-01-02T03:04:05.100000+00:00" })).Pid == current.pid,
            "兼容带微秒和 UTC 偏移量的启动时间");
        foreach (string key in new[] { "code_root", "db_path", "pid", "instance_id", "python_executable", "process_started_at", "version" })
        {
            var incomplete = JsonSerializer.SerializeToNode(current)!.AsObject();
            incomplete.Remove(key);
            await Reject(local, incomplete, "托管服务缺少 " + key);
        }

        await Reject(null, legacy, "未提供启动配置的 IPv6 回环默认端口拦截旧服务",
            new UriBuilder("http", "::1", StartupOptions.DefaultPortValue).Uri);
        await Reject(StartupOptions.Parse(["--url", EngineApiClient.DefaultUrl], _ => null), legacy, "显式默认地址仍校验");
        await Reject(null, legacy, "本机完整域名仍为回环地址",
            new UriBuilder("http", "localhost.", StartupOptions.DefaultPortValue).Uri);
        await Reject(new StartupOptions(28341, Host: "::1"), legacy, "仅指定回环端口时仍属本机托管");
        var custom = StartupOptions.Parse(["--url", "http://localhost:28341/proxy"], _ => null);
        check((await Probe(custom, legacy)).Version == legacy.version, "显式非默认回环地址兼容旧服务");
        await Reject(custom with { EngineRoot = root }, legacy, "显式指定代码根恢复托管校验");
        var scoped = custom with { Db = external };
        await Reject(scoped, legacy, "自定义回环地址缺少显式台账证据");
        await Reject(scoped, current, "自定义回环地址的显式台账不匹配");
        var dbOnly = JsonSerializer.SerializeToNode(legacy)!.AsObject();
        dbOnly["db_path"] = external;
        check((await Probe(scoped, dbOnly)).DbPath == external, "自定义回环地址确认台账后无需本机代码根");
        var remote = StartupOptions.Parse(["--url", "https://sync.example.org/tools/v1"], _ => null)
            with { EngineRoot = root, Db = external };
        check((await Probe(remote, legacy)).Version == legacy.version, "远程地址不使用本机目录和台账判断");
        foreach (string key in new[] { "service", "active_watchers" })
        {
            var incomplete = JsonSerializer.SerializeToNode(legacy)!.AsObject();
            incomplete.Remove(key);
            bool rejected = false;
            try { await Probe(remote, incomplete); }
            catch (JsonException) { rejected = true; }
            check(rejected, "远程服务仍需 " + key);
        }
        await Reject(custom, legacy, "以实际请求的默认端口为准", local.Endpoint);
        check((await Probe(explicitDb, legacy, remote.Endpoint)).Version == legacy.version, "以实际请求的远程地址为准");
        return exchanges;
    }
}
