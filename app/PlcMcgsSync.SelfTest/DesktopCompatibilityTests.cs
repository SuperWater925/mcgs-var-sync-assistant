using System;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class DesktopCompatibilityTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int count = 0;
        void Check(bool ok, string caption)
        {
            if (!ok) throw new InvalidOperationException(caption);
            count++;
        }

        Check(Display.PlcName("CPU-02.taGs.工艺.Åβ温_1") == "Åβ温_1", "任意根和 Unicode");
        Check(Display.FriendlyError("Connection refused (127.0.0.1:9000)").Contains("9000"), "iFA 端点");
        Check(Display.FriendlyError("HTTP 409 · Invalid driver").Contains("Invalid driver"), "英文错误详情");
        var tag = new DiffItem { Action = "ADD", HmiVarId = 1, HmiVarName = "用户_通讯状态" };
        foreach (var item in new[] { tag with { HmiVarName = "$clock" }, tag with { ChIndex = -2 },
            tag with { StatusVariableId = 1 } })
            Check(new ReviewRow(item, true, false).Blocked, "真实系统变量和状态槽");
        foreach (var name in new[] { "!启用", "@设定", "速度_通信状态", "X_abc0123456" })
            Check(new ReviewRow(tag with { HmiVarName = name }, true, false).Available, "允许用户变量 " + name);
        var plan = new SyncPlan("r", "b", "option_a", "t", new(1, 0, 1),
            [tag with { HmiReferences = ["MCGS.DeviceWindow.TCP.Dev2", "mcgs.DEVICES.TCP.dev2", "MCGS.Devices.COM.Dev2"] }]);
        Check(ReviewRow.ForDevice(plan, "DEV2", ["TCP", "Dev2"]).Items[0].HmiReferences is ["MCGS.Devices.COM.Dev2"],
            "多通道排除自身绑定，保留不同父设备下的同名设备");
        var device = new HmiDeviceInfo("0", "-Dev2", "new", "New", "X.2.ui", "X", "absolute", 0, false,
            true, "info", "对比") { FullPath = ["TCP", "-Dev2"] };
        var binding = DriverSelection.Target(new(), new(), device);
        Check(DriverSelection.PathOf(binding) is ["TCP", "-Dev2"] && DriverSelection.Row(binding) == "0", "完整路径和 0 行号");
        Check(DriverSelection.PathOf(DriverSelection.Target(binding, binding with { HmiDevice = "Dev3" }, null)).Length == 0,
            "切换设备清除旧路径");
        Check(ExecutionBadge.CanWrite(binding with { RealWriteSupported = true }) &&
            !ExecutionBadge.CanWrite(binding with { RealWriteSupported = false }), "未来驱动能力来自服务");
        Check(EngineApiClient.SamePath(@"\\?\UNC\vm\share\Line.MCP", @"\\VM\share\sub\..\line.mcp"), "网络长路径");
        foreach (var suffix in new[] { "ap30", "ALS25_2", "ams25", "zap27" })
            Check(PlatformOptions.PathHint(PlatformOptions.Tia, "Line." + suffix) == PlatformOptions.Hint(PlatformOptions.Tia),
                "版本识别 " + suffix);
        Check(PlatformOptions.IsFullPath(@"\\?\D:\.test\Line.v2") && PlatformOptions.IsFullPath(@"\\VM\root\.data"), "路径格式");
        var options = new PlatformOptions(UseOpenApi: true, IfaAddress: "https://example.org/Case", IfaTool: @"D:\工具\iFA接口工具.exe");
        Check(options.PrepareCpuInspection(new(), PlatformOptions.Ifa, @"D:\Line.2", out var probe) == null &&
            probe.PlcFilter["ifa_addr"].GetString() == options.IfaAddress &&
            probe.PlcFilter["ifa_tool"].GetString() == options.IfaTool, "CPU 查找传递在线配置");
        var endpoint = StartupOptions.Parse(["--url=https://example.org:8888/api-root"], _ => null);
        using var wire = new ContractTransport("https://example.org:8888");
        using var http = new HttpClient(wire) { BaseAddress = endpoint.Endpoint };
        var api = new EngineApiClient(http);
        wire.Expect("POST /api-root/api/plc/inspect-cpus", """
            {"ok":true,"plc_platform":"tia_portal","plc_project_path":"D:\\demo.ap30","access_mode":"future","cpu_count":2,
            "cpus":[{"name":"A/CPU-02"},{"name":"B/CPU-02"}],"recommended_cpu":"CPU-02"}
            """, """{"plc_platform":"tia_portal","plc_project_path":"D:\\demo.ap30","allow_headless_open":false,"plc_filter":{}}""");
        var cpus = await api.InspectPlcCpusAsync("tia_portal", @"D:\demo.ap30");
        Check(cpus.InitialSelection("CPU-02") == null && cpus.InitialSelection("B/CPU-02")?.Name == "B/CPU-02", "同名站点");
        Check(cpus.InitialSelection("b")?.Name == "B/CPU-02" && cpus.InitialSelection("a/cpu-02")?.Name == "A/CPU-02",
            "设备站名或完整站点选择");
        var variants = cpus with { Cpus = [cpus.Cpus[0], cpus.Cpus[0] with { Name = "a/CPU-02" }] };
        Check(variants.InitialSelection("A/CPU-02")?.Name == "A/CPU-02" && variants.InitialSelection("a/cpu-02") == null,
            "保留精确大小写，模糊匹配有歧义时不预选");
        Check(Display.PlcName("B.2.TAGS.\"表.2\".运行-状态") == "运行_状态" &&
            Display.PlcName("B.2.blocks.DB.Tags.Tab.Value") == "B_2_blocks_DB_Tags_Tab_Value", "点号根名、表名与块内成员");
        Check(Display.FriendlyError("Tool timed out (127.0.0.1:9000)").Contains("timed out"), "下游工具超时原文");
        var dotted = plan with { Items = [tag with { ItemId = "i", NativeChannelPath = "A.Tags.Tab.X",
            HmiReferences = ["mcgs.Device Window.tcp.dev.2", "MCGS.Screen.TCP.Dev.2", "MCGS.Device.COM.Dev.2"] }] };
        var own = ReviewRow.ForDevice(dotted, "Dev.2", ["TCP", "Dev.2"]);
        Check(own.Items[0].HmiReferences is ["MCGS.Screen.TCP.Dev.2", "MCGS.Device.COM.Dev.2"] &&
            ReviewRow.ForDevice(dotted, "Dev.2").Items[0].HmiReferences is { Length: 3 },
            "保留同名画面与其他父设备引用，旧配置缺少父路径时不误判");
        var nested = dotted with { Items = [tag with
            { HmiReferences = ["Device_Window.TCP.Dev.2", "mcgs.设备窗口.tcp.dev.2", "Screen.TCP.Dev.2"] }] };
        Check(ReviewRow.ForDevice(nested, "Dev.2").Items[0].HmiReferences is ["Screen.TCP.Dev.2"],
            "唯一嵌套设备的多条本机引用可用中英文路径识别");
        Check(new ReviewRow(tag with { IsSystem = true }, true, false).Blocked &&
            new ReviewRow(tag with { StatusVariableId = 2 }, true, false).Available, "只保护对应的状态变量");
        var choice = new ApplyRequest("r", ["i"], new(), false);
        ReviewRow.CheckSelection(own, own, choice);
        bool drift = false;
        try { ReviewRow.CheckSelection(own, own with { Items = [own.Items[0] with { NativeChannelPath = "B.Tags.Tab.X" }] }, choice); }
        catch (InvalidOperationException) { drift = true; }
        Check(drift, "共享变量名相同但通道已经变化");

        wire.Expect("GET /api-root/api/bindings", """
            {"ok":true,"bindings":[
                {"binding_id":"u","hmi_driver":"new.driver","hmi_mode":"Mixed.Route"},
                {"binding_id":"v","hmi_driver":"new.driver","hmi_mode":"Mixed.Route"},
                {"binding_id":"w","hmi_driver":"new.driver","hmi_mode":"Mixed.Route","real_write_supported":false}]}
            """);
        wire.Expect("GET /api-root/api/drivers?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_driver=new.driver&hmi_mode=Mixed.Route",
            """
            {"ok":true,"drivers":[{"driver_id":"new.driver","real_write_supported":true}],
             "compatibility":{"compatible":true,"resolved_driver":"new.driver","real_write_supported":true}}
            """);
        var refreshed = await api.GetBindingsWithCapabilitiesAsync(default);
        var future = refreshed[0];
        Check(future.HmiMode == "Mixed.Route" && ExecutionBadge.CanWrite(future) && ExecutionBadge.CanWrite(refreshed[1]) &&
            !ExecutionBadge.CanWrite(refreshed[2]), "新模式保留大小写，每个组合只查一次，明确只读优先");
        var supported = plan with { RealWriteSupported = true, ExecutionMode = "online_stu" };
        var denied = supported with { Receipt = new() { RealWriteSupported = false } };
        Check(ExecutionBadge.AcceptsMode(future, supported) && ExecutionBadge.AcceptsMode(binding, supported) &&
            !ExecutionBadge.AcceptsMode(future, denied) && !ExecutionBadge.AcceptsMode(refreshed[2], supported) &&
            ExecutionBadge.IsReadOnly(ExecutionBadge.WithEvidence(denied, supported)), "计划与回执的写入能力优先级");
        Check(!ExecutionBadge.AcceptsMode(future, supported with { ExecutionMode = "online_pro" }) &&
            !ExecutionBadge.AcceptsMode(future, supported with { Receipt = new() { ExecutionMode = "dry_run" } }),
            "跨平台冲突和嵌套试运行仍阻止写入");
        wire.Expect("GET /api-root/api/bindings", """
            {"ok":true,"bindings":[{"binding_id":"auto"},{"binding_id":"v","hmi_driver":"other"}]}
            """);
        const string query = "GET /api-root/api/drivers?plc_platform=tia_portal&hmi_platform=mcgs_stu&hmi_driver=";
        wire.Expect(query + "auto&hmi_mode=auto", """
            {"ok":true,"drivers":[{"driver_id":"next","real_write_supported":true}],
             "compatibility":{"resolved_driver":"next"}}
            """);
        wire.Expect(query + "other&hmi_mode=auto", """
            {"ok":true,"drivers":[{"driver_id":"other"}],"compatibility":{"compatible":true,"resolved_driver":"other"}}
            """);
        var partial = await api.GetBindingsWithCapabilitiesAsync(default);
        Check(partial[0].RealWriteSupported == true && new BindingRow(partial[0], false).Driver == "next",
            "自动匹配采用引擎解析的驱动和能力");
        Check(partial[1].RealWriteSupported == null && ExecutionBadge.CanWrite(partial[1], supported),
            "目录缺少能力时保留本次计划的明确授权");
        Check(Display.FriendlyError("Could not find tool.exe").Contains("tool.exe") &&
            Display.FriendlyError("Permission denied by endpoint").Contains("endpoint"), "保留工具和权限异常详情");
        wire.Expect("GET /api-root/api/bindings", """
            {"ok":true,"bindings":[{"binding_id":"u","hmi_driver":"legacy"},{"binding_id":"v","hmi_driver":"next"}]}
            """);
        wire.Expect(query + "legacy&hmi_mode=auto", "Not Found", code: System.Net.HttpStatusCode.NotFound);
        wire.Expect(query + "next&hmi_mode=auto", """
            {"ok":true,"drivers":[],"compatibility":{"real_write_supported":true,"resolved_driver":"next"}}
            """);
        var mixed = await api.GetBindingsWithCapabilitiesAsync(default);
        Check(mixed[0].RealWriteSupported == null && mixed[1].RealWriteSupported == true,
            "单个旧驱动目录不可用不影响后续驱动");
        const string inspect = "POST /api-root/api/hmi/inspect-devices";
        const string arguments = """{"hmi_project_path":"D:\\demo.MCS","hmi_platform":"mcgs_stu","plc_platform":"tia_portal"}""";
        wire.Expect(inspect, """
            {"ok":true,"hmi_project_path":"D:\\demo.MCS","hmi_platform":"mcgs_stu","device_count":"2","devices":[
              {"device_row":0,"device_name":"Dev.2","full_path":["TCP","Dev.2"],"driver_id":"new.driver"},
              {"device_row":0,"device_name":"Dev.2","full_path":["COM","Dev.2"],"driver_id":"new.driver"}]}
            """, arguments);
        var found = await api.InspectHmiDevicesAsync(@"D:\demo.MCS", "mcgs_stu", "tia_portal");
        Check(DriverSelection.Evaluate("tia_portal", "mcgs_stu", "new.driver", "Mixed.Route",
            new(true, "ok", "new.driver", "new.driver", true, "ok"), found.Devices[0]).RealWriteSupported,
            "设备回执没有报告写入能力时遵循服务目录");
        var draft = future with { Name = "Demo", PlcProjectPath = @"D:\Line.2", HmiProjectPath = @"\\?\D:\DEMO.MCS" };
        var selected = DriverSelection.Target(draft, draft, found.Devices[1]);
        Check(!DriverSelection.SameDevice(found.Devices[0], found.Devices[1]) &&
            DriverSelection.SavedDevice(selected, found) == found.Devices[1] &&
            DriverSelection.Row(DriverSelection.Target(selected, selected with { HmiProjectPath = @"D:\demo.mcs" }, null)) == "0",
            "同一行下同名叶设备可按路径回选");
        var legacy = selected with { HmiOptions = new(selected.HmiOptions) };
        legacy.HmiOptions.Remove("full_path");
        Check(DriverSelection.SavedDevice(legacy, found) == null &&
            DriverSelection.SavedDevice(selected with { HmiProjectPath = @"D:\other.MCS" }, found) == null, "不串用设备身份");
        wire.Expect(inspect, """{"ok":true,"hmi_project_path":"D:\\demo.MCS","hmi_platform":"mcgs_stu","device_count":0,"devices":[]}""",
            arguments);
        var empty = await api.InspectHmiDevicesAsync(@"D:\demo.MCS", "mcgs_stu", "tia_portal");
        var manual = DriverSelection.Target(selected, selected, null, empty.DeviceCount == 0);
        Check(DriverSelection.Row(manual) == null && DriverSelection.PathOf(manual).Length == 0, "空列表清空过期行号和路径");
        foreach (var name in new[] { "", "-Device" })
            Check(new PlatformOptions().Prepare(manual, manual with { HmiDevice = name }, out var saved) == null &&
                saved.HmiDevice == name && saved.HmiMode == "Mixed.Route", "手动设备名和自动匹配");

        var source = draft with { PlcPlatform = PlatformOptions.Ifa, PlcFilter = new()
        {
            ["ifa_mode"] = JsonSerializer.SerializeToElement("OpenAPI"),
            ["ifa_addr"] = JsonSerializer.SerializeToElement(options.IfaAddress),
            ["ifa_tool_path"] = JsonSerializer.SerializeToElement(options.IfaTool),
            ["raw_root"] = JsonSerializer.SerializeToElement("old")
        }};
        var initial = PlatformOptions.FromBinding(source);
        Check(initial.UseOpenApi && initial.IfaTool == options.IfaTool && initial.IfaAddress == options.IfaAddress,
            "读取以前保存的接口工具和地址");
        Check((initial with { IfaTool = "tool.exe" }).Prepare(source, source, out var updated) == null &&
            updated.PlcFilter["ifa_tool"].GetString() == "tool.exe" && !PlatformOptions.HasRawRoot(updated),
            "工具变更时清除上次导出目录");
        Check((initial with { UseOpenApi = false, IfaAddress = "previous" }).Prepare(source, source, out var offline) == null &&
            PlatformOptions.FromBinding(offline) is { UseOpenApi: false, IfaAddress: "previous" }, "离线地址原样保留");
        var filter = new PlatformOptions(Prefixes: "Channels[0,1].V;\"DB,A\".P\tData");
        Check(filter.Prepare(draft, draft with { PlcPlatform = PlatformOptions.Table }, out var sheet) == null &&
            sheet.PlcFilter["include_prefixes"].Deserialize<string[]>() is ["Channels[0,1].V", "\"DB,A\".P", "Data"],
            "路径前缀保留数组下标和引号内分隔符");
        const string path = "/api-root/api/bindings/b.1";
        wire.Expect("GET " + path + "/aliases", """{"ok":true,"binding_id":"b.1","aliases":[]}""");
        Check((await api.ReadAliasesAsync("b.1", default)).Count == 0, "空名称表");
        const string preview = """{"binding_id":"b.1","updates":[{"canonical_key":"new","hmi_var_name":"用户"}],"snapshot":"a"}""";
        byte[] csv = Encoding.Unicode.GetBytes("canonical_key;hmi_var_name\nnew;用户");
        wire.Expect("POST " + path + "/aliases/preview", """{"ok":true,"binding_id":"b.1","valid":true,"preview":""" + preview + "}",
            Convert.ToBase64String(csv));
        var result = await api.PreviewAliasesAsync("b.1", csv, default);
        wire.Expect("POST " + path + "/aliases/apply", """{"ok":true,"binding_id":"b.1","applied_count":1}""",
            """{"preview":""" + preview + "}");
        Check(await api.ApplyAliasesAsync("b.1", result, default) == 1, "透传预览后导入");
        wire.Expect("POST " + path + "/rollback/r", """{"ok":true,"backup_id":"r","restored_path":"out","sha256":"abc"}""",
            """{"force":true}""");
        var restored = await api.RollbackAsync("b.1", "r", true, default);
        Check(restored.Sha256 == "abc", "强制恢复回读");
        wire.Expect("GET " + path + "/runs", """{"ok":true,"runs":[{"run_id":"r","plan":{"unknown":"map"}}]}""");
        wire.Expect("GET " + path + "/backups", """
            {"ok":true,"backups":[{"backup_id":"r","source_path":"prior","source_sha256":"ABC"}]}
            """);
        var history = await api.GetHistoryRunsAsync("b.1", default);
        var backups = await api.GetBackupsAsync("b.1");
        Check(history.Runs.Length == 0 && !string.IsNullOrEmpty(history.Warning) && backups.Length == 1,
            "旧计划无法解析时仍能单独查找备份");
        EngineApiClient.VerifyRestore(backups[0], restored);
        foreach (var bad in new[] { restored with { BackupId = "other" }, restored with { Sha256 = "abc0" } })
        {
            bool mismatch = false;
            try { EngineApiClient.VerifyRestore(backups[0], bad); }
            catch (InvalidOperationException) { mismatch = true; }
            Check(mismatch, "恢复回执核对备份身份及摘要");
        }
        foreach (var receipt in new[]
        {
            """{"ok":true,"run_id":"r","status":"applied","receipt":{"real_write_supported":false}}""",
            """{"ok":true,"run_id":"r","status":"dry_run"}""",
            """{"ok":true,"run_id":"r","status":"Failed","native_compile_verified":true}"""
        })
        {
            wire.Expect("POST " + path + "/apply", receipt, """{"run_id":"r","item_ids":["i"],"rename_modes":{},"dry_run":false}""");
            bool refused = false;
            try { await api.ApplyAsync("b.1", choice); }
            catch (InvalidOperationException) { refused = true; }
            Check(refused, "未确认实际写入的回执不能显示成功");
        }
        wire.AssertComplete();
        return (count, wire.Count);
    }
}
