using System;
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
        Check(StartupOptions.Parse([]).Address == EngineApiClient.DefaultUrl, "default port");
        var options = StartupOptions.Parse(["--port", "28341"]);
        Check(options.Address == "http://127.0.0.1:28341", "custom loopback");
        Check(StartupOptions.Parse(["--port", "65535"]).Port == 65535, "upper bound");
        Check(StartupOptions.Parse(["--port", "1"]).Port == 1, "lower bound");
        foreach (var args in new string[][] {
            ["--port"], ["--port", "0"], ["--port", "-1"], ["--port", "65536"], ["--port", "12.5"],
            ["--port", "http://example.org"], ["--port", "123", "--port", "124"], ["--port", "999999999999"] })
        {
            try { StartupOptions.Parse(args); throw new Exception("未拦截非法端口"); }
            catch (ArgumentException) { checks++; }
        }

        using var wire = new ContractTransport(options.Address);
        using var http = new HttpClient(wire) { BaseAddress = options.Endpoint };
        var client = new EngineApiClient(http);
        wire.Expect("GET /api/health", """
            {"ok":true,"service":"PlcMcgsSync.Engine","version":"0.4","active_watchers":[],
             "state_dir":"D:\\state","log_path":"D:\\logs\\engine.log"}
            """);
        var health = await client.HealthAsync();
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
        return (checks, wire.Count);
    }
}
