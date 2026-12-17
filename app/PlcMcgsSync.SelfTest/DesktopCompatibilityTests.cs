using System;
using System.Collections.Generic;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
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
        Check(ReviewRow.ForDevice(plan, "DEV2", ["TCP", "Dev2"]).Items[0].HmiReferences is
            ["MCGS.DeviceWindow.TCP.Dev2", "mcgs.DEVICES.TCP.dev2", "MCGS.Devices.COM.Dev2"],
            "两段扁平引用无法确定父子边界，同父和不同父设备的引用全部保留");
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
        Check(own.Items[0].HmiReferences is ["mcgs.Device Window.tcp.dev.2", "MCGS.Screen.TCP.Dev.2", "MCGS.Device.COM.Dev.2"] &&
            ReviewRow.ForDevice(dotted, "2", ["TCP.Dev", "2"]).Items[0].HmiReferences is { Length: 3 } &&
            ReviewRow.ForDevice(dotted, "Dev.2").Items[0].HmiReferences is { Length: 3 },
            "旧引用无法区分含点号的父名或叶名时，保留同名画面和全部设备引用");
        var nested = dotted with { Items = [tag with
            { HmiReferences = ["Device_Window.TCP.Dev.2", "mcgs.设备窗口.tcp.dev.2", "Screen.TCP.Dev.2"] }] };
        Check(ReviewRow.ForDevice(nested, "Dev.2").Items[0].HmiReferences is
            ["Device_Window.TCP.Dev.2", "mcgs.设备窗口.tcp.dev.2", "Screen.TCP.Dev.2"],
            "仅给叶名时，即使只有一个候选父设备也保留所有引用");
        Check(ReviewRow.ForDevice(nested, "2", ["TCP", "Dev", "2"]).Items[0].HmiReferences is
            ["Device_Window.TCP.Dev.2", "mcgs.设备窗口.tcp.dev.2", "Screen.TCP.Dev.2"],
            "三段路径逐段匹配也保留中英文扁平设备引用和画面引用");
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

        await CheckLegacyIfaAsync(api, wire, Check);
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
        var named = JsonNode.Parse(preview.Replace("用户", "ifa_tool"))!.AsObject();
        wire.Expect("POST " + path + "/aliases/apply", """{"ok":true,"binding_id":"b.1","applied_count":1}""",
            """{"preview":""" + named.ToJsonString() + "}");
        Check(await api.ApplyAliasesAsync("b.1", named, default) == 1, "工具字段同名的变量值仍可导入");
        named["updates"]![0]!["ifa_tool_path"] = "old.exe";
        bool rejectedPreview = false;
        try { await api.ApplyAliasesAsync("b.1", named, default); }
        catch (ArgumentException e) { rejectedPreview = e.Message.Contains("汇川工具"); }
        Check(rejectedPreview && named["updates"]![0]!["ifa_tool_path"]!.GetValue<string>() == "old.exe",
            "异常预览不回传工具字段，也不修改预览快照");
        const string rollback = "POST " + path + "/rollback/r";
        wire.Expect(rollback, """{"ok":true,"backup_id":"r","restored_path":"d:/Line/tmp/../控制.MCS","sha256":"abc"}""",
            """{"force":true,"confirm_backup_id":"r"}""");
        var restored = await api.RollbackAsync("b.1", "r", true, default);
        Check(restored.Sha256 == "abc" && restored.RestoredPath == @"d:\Line\控制.MCS", "强制恢复回读规范化文件路径");
        const string selectedBackupId = "s #2";
        const string selectedRoute = "POST " + path + "/rollback/s%20%232";
        const string selectedReply = """{"ok":true,"backup_id":"s #2","restored_path":"D:\\Line\\控制.MCS","sha256":"abc"}""";
        wire.Expect(selectedRoute, selectedReply, """{"force":true,"confirm_backup_id":"s #2"}""");
        Check((await api.RollbackAsync("b.1", selectedBackupId, true, default)).BackupId == selectedBackupId,
            "强制恢复传入本次确认的原始备份号，仅 URL 进行转义");
        wire.Expect(selectedRoute, selectedReply, "{}");
        Check((await api.RollbackAsync("b.1", selectedBackupId, false, default)).BackupId == selectedBackupId,
            "普通恢复不携带强制恢复授权或上次确认的编号");
        wire.Expect(selectedRoute, """{"ok":true,"backup_id":"r","restored_path":"D:\\Line\\控制.MCS","sha256":"abc"}""",
            """{"force":true,"confirm_backup_id":"s #2"}""");
        bool rejectedId = false;
        try { await api.RollbackAsync("b.1", selectedBackupId, true, default); }
        catch (JsonException ex) { rejectedId = ex.Message.Contains("待核实"); }
        Check(rejectedId, "强制恢复回执不能更换备份编号");
        wire.Expect("GET " + path + "/runs", """{"ok":true,"runs":[{"run_id":"r","plan":{"unknown":"map"}}]}""");
        wire.Expect("GET " + path + "/backups", """
            {"ok":true,"backups":[{"backup_id":"r","source_path":"D:\\Line\\控制.mcs","source_sha256":"ABC"}]}
            """);
        var history = await api.GetHistoryRunsAsync("b.1", default);
        var backups = await api.GetBackupsAsync("b.1");
        Check(history.Runs.Length == 0 && !string.IsNullOrEmpty(history.Warning) && backups.Length == 1,
            "旧计划无法解析时仍能单独查找备份");
        static bool Verified(BackupInfo backup, RollbackResult receipt)
        {
            try { EngineApiClient.VerifyRestore(backup, receipt); return true; }
            catch (InvalidOperationException ex) when (ex.Message.Contains("待核实")) { return false; }
        }

        var backup = backups[0];
        Check(Verified(backup, restored), "同一绝对路径和摘要允许大小写差异");
        Check(Verified(backup, restored with { RestoredPath = @"\\?\D:\Line\控制.mcs" }), "长路径盘符与普通盘符等价");
        var shared = backup with { SourcePath = @"\\?\UNC\vm\share\控制.MCS" };
        Check(Verified(shared, restored with { RestoredPath = @"\\VM\share\.\sub\..\控制.mcs" }), "完整 UNC 文件路径等价");
        Check(!Verified(shared, restored with { RestoredPath = @"\\VM\other\控制.mcs" }), "同名文件不能跨共享恢复");
        Check(!Verified(backup, restored with { BackupId = "other" }), "恢复回执核对备份编号");
        Check(!Verified(backup, restored with { Sha256 = "abc0" }), "恢复回执核对文件摘要");
        wire.Expect(rollback, """{"ok":true,"backup_id":"r","restored_path":"D:\\Other\\控制.mcs","sha256":"abc"}""", "{}");
        Check(!Verified(backup, await api.RollbackAsync("b.1", "r")), "编号、摘要和文件名相同但目录不同，恢复结果待核实");

        foreach (var invalid in new string[]
        {
            null!, "", " ", "控制.mcs", @"D:控制.mcs", @"\Line\控制.mcs", @"D:\", @"D:\Line\控制.mcs\",
            @"D:\Line\控制.mcs\.", @"D:\Line\控制.mcs\tmp\..", @"D:\..\Line\控制.mcs", @"D:\Line\控制.mcs ",
            @"D:\Line\控制.mcs.", "\"D:\\Line\\控制.mcs\"", @"D:\Line\控制.mcs:stream", @"D:\bad*\..\Line\控制.mcs",
            @"D:\Line\?.mcs", "D:\\Line\\a\0.mcs", @"D:\Line\NUL.mcs", @"D:\COM¹ .txt\控制.mcs",
            @"\\.\D:\Line\控制.mcs", @"\\?\D:控制.mcs", @"\\?\GLOBALROOT\Device\file", @"\\?\D:\Line\.\控制.mcs",
            @"\\vm\share", @"\\vm\share\", @"\\vm\\控制.mcs", @"\\vm\share\..\控制.mcs", @"\\vm\pipe\控制.mcs"
        })
        {
            var invalidSource = backup with { SourcePath = invalid };
            var invalidReceipt = restored with { RestoredPath = invalid };
            Check(!Verified(backup, invalidReceipt) && !Verified(invalidSource, restored) &&
                !Verified(invalidSource, invalidReceipt), "即使两端相同也拒绝无效文件路径 " + invalid);
        }
        foreach (var response in new[]
        {
            """{"ok":true,"backup_id":"r","sha256":"abc"}""",
            """{"ok":true,"backup_id":"r","sha256":"abc","restored_path":null}""",
            """{"ok":true,"backup_id":"r","sha256":"abc","restored_path":123}""",
            """{"ok":true,"backup_id":"r","sha256":"abc","restored_path":"Line/控制.mcs"}""",
            """{"ok":true,"backup_id":"r","sha256":"abc","restored_path":"D:\\Line\\控制.mcs:stream"}"""
        })
        {
            wire.Expect(rollback, response, "{}");
            bool pending = false;
            try { await api.RollbackAsync("b.1", "r"); }
            catch (JsonException ex) { pending = ex.Message.Contains("待核实"); }
            Check(pending, "回执路径缺失或无效时必须在接收阶段拒绝");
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

    private static async Task CheckLegacyIfaAsync(EngineApiClient api, ContractTransport wire, Action<bool, string> check)
    {
        const string project = @"D:\Line.fasln";
        var allowed = new
        {
            ifa_mode = "openapi", ifa_addr = "https://example.org/Case", include_gvls = new[] { "GVL_A", "GVL_温度" },
            extension = new { enabled = true, channels = new[] { 1, 3 } }
        };
        var legacy = JsonSerializer.SerializeToElement(allowed).Deserialize<Dictionary<string, JsonElement>>()!;
        foreach (var key in new[] { "ifa_tool", "ifa_tool_path", "ifa_tool_sha256", "mcgs_ifa_tool", "mcgs_ifa_tool_sha256" })
        {
            var value = JsonSerializer.SerializeToElement(key.EndsWith("_sha256", StringComparison.Ordinal)
                ? new string('a', 64) : @"D:\旧工具\iFA接口工具.exe");
            legacy.Add(key, value);
            legacy.Add(key.ToUpperInvariant(), value);
            legacy.Add(key.Replace('_', '-'), value);
            legacy.Add("--" + key, value);
            legacy.Add("--" + key.ToUpperInvariant().Replace('_', '-'), value);
            legacy.Add("--" + key.Replace("ifa_tool", "IfA-Tool"), value);
        }
        legacy["raw_root"] = JsonSerializer.SerializeToElement("old");
        var snapshot = JsonSerializer.Serialize(legacy);
        object Binding(object filter, string path = project) => new
        {
            binding_id = "ifa", name = "旧工程", plc_platform = "inovance_ifa", plc_project_path = path,
            plc_cpu = "", plc_filter = filter, hmi_platform = "mcgs_stu", hmi_project_path = @"D:\Line.MCS",
            hmi_device = "设备0", hmi_mode = "auto", sync_policy = "option_a", s7plus_direction_policy = "native",
            auto_watch_enabled = false
        };
        static bool Matches(BindingInfo item, object expected) =>
            JsonNode.DeepEquals(JsonSerializer.SerializeToNode(item.PlcFilter), JsonSerializer.SerializeToNode(expected));

        wire.Expect("GET /api-root/api/bindings", JsonSerializer.Serialize(new { ok = true, bindings = new[] { Binding(snapshot) } }));
        var loaded = (await api.GetBindingsAsync())[0];
        var before = JsonSerializer.Serialize(loaded.PlcFilter);
        var initial = PlatformOptions.FromBinding(loaded);
        check(Matches(loaded, allowed) && initial == new PlatformOptions("GVL_A, GVL_温度", true, allowed.ifa_addr),
            "读取在线旧绑定即去掉旧工具设置和导出目录");
        check(initial.Prepare(loaded, loaded, out var edited) == null && Matches(edited, allowed),
            "原样保存旧绑定只剥离服务私有字段，保留在线地址、GVL 和扩展");

        var cached = loaded with { PlcFilter = new(legacy)
        {
            ["ifa_mode"] = JsonSerializer.SerializeToElement("OpenAPI")
        }};
        var cachedBefore = JsonSerializer.Serialize(cached.PlcFilter);
        check(PlatformOptions.FromBinding(cached) == initial && initial.Prepare(cached, cached, out var unchanged) == null &&
            Matches(unchanged, allowed), "在线模式即使地址不变也清除上次导出目录");
        const string next = "https://example.org/New";
        check((initial with { IfaAddress = next }).Prepare(cached, cached, out var changed) == null &&
            Matches(changed, allowed with { ifa_addr = next }), "切换在线地址时解除旧导出目录");
        check((initial with { UseOpenApi = false, IfaAddress = "previous" }).Prepare(cached, cached, out var offline) == null &&
            Matches(offline, allowed with { ifa_mode = "offline", ifa_addr = "previous" }) &&
            PlatformOptions.FromBinding(offline) is { UseOpenApi: false, IfaAddress: "previous" }, "离线地址原样保留");
        var cachedOffline = loaded with { PlcFilter = new(legacy)
        {
            ["ifa_mode"] = JsonSerializer.SerializeToElement("offline")
        }};
        var offlineBefore = JsonSerializer.Serialize(cachedOffline.PlcFilter);
        var offlineOptions = PlatformOptions.FromBinding(cachedOffline);
        var offlineFilter = JsonSerializer.SerializeToNode(allowed with { ifa_mode = "offline" })!.AsObject();
        offlineFilter["raw_root"] = "old";
        check(offlineOptions.Prepare(cachedOffline, cachedOffline, out var retained) == null && Matches(retained, offlineFilter),
            "离线来源未变时仅清除旧工具设置，保留导出目录");
        check((offlineOptions with { IfaAddress = next }).Prepare(cachedOffline, cachedOffline, out var moved) == null &&
            Matches(moved, allowed with { ifa_mode = "offline", ifa_addr = next }), "离线模式只改地址也清除旧导出目录");
        check(initial.Prepare(cachedOffline, cachedOffline, out var switched) == null && Matches(switched, allowed),
            "同一地址从离线切到在线时清除旧导出目录");
        check(initial.PrepareCpuInspection(cached, cached.PlcPlatform, project, out var probe) == null && Matches(probe, allowed),
            "查找 CPU 不回传旧工具设置和导出目录");

        async Task CheckRequestsAsync(BindingInfo binding, BindingInfo cpu, string expectedPath, object expectedFilter)
        {
            var cpuBefore = JsonSerializer.Serialize(cpu.PlcFilter);
            var bindingBefore = JsonSerializer.Serialize(binding.PlcFilter);
            var expected = Binding(expectedFilter, expectedPath);
            wire.Expect("POST /api-root/api/bindings", JsonSerializer.Serialize(new { ok = true, binding = expected }),
                JsonSerializer.Serialize(expected));
            var saved = await api.SaveBindingAsync(binding);
            check(saved.PlcProjectPath == expectedPath && Matches(saved, expectedFilter) &&
                JsonSerializer.Serialize(binding.PlcFilter) == bindingBefore, "保存请求保留工程路径和公开字段且不改写输入字典");
            wire.Expect("POST /api-root/api/plc/inspect-cpus", JsonSerializer.Serialize(new
            {
                ok = true, plc_platform = "inovance_ifa", plc_project_path = expectedPath,
                access_mode = "openapi", cpu_count = 1, cpus = new[] { new { name = "PLC_1" } }
            }), JsonSerializer.Serialize(new
            {
                plc_platform = "inovance_ifa", plc_project_path = expectedPath, allow_headless_open = false, plc_filter = expectedFilter
            }));
            var result = await api.InspectPlcCpusAsync(cpu.PlcPlatform, cpu.PlcProjectPath, plcFilter: cpu.PlcFilter);
            check(result.PlcProjectPath == expectedPath && result.Cpus is [{ Name: "PLC_1" }] &&
                JsonSerializer.Serialize(cpu.PlcFilter) == cpuBefore, "CPU 请求保留工程路径和公开字段且不改写输入字典");
        }

        await CheckRequestsAsync(edited, probe, project, allowed);
        // 直接传入未清理的旧字典，避免表单过滤掩盖请求层漏拦。
        var direct = loaded with { PlcFilter = legacy };
        await CheckRequestsAsync(direct, direct, project, allowed);
        var newAddress = initial with { IfaAddress = next };
        var nextFilter = allowed with { ifa_addr = next };
        check(newAddress.Prepare(cachedOffline, cachedOffline, out var online) == null && Matches(online, nextFilter),
            "离线绑定切换到新在线地址时清除旧导出目录");
        check(newAddress.PrepareCpuInspection(cachedOffline, cachedOffline.PlcPlatform, project, out var onlineProbe) == null &&
            Matches(onlineProbe, nextFilter), "按新在线地址查找 CPU 时清除旧导出目录");
        await CheckRequestsAsync(online, onlineProbe, project, nextFilter);

        wire.Expect("GET /api-root/api/bindings", JsonSerializer.Serialize(new { ok = true, bindings = new[] { Binding(legacy, "") } }));
        var pathless = (await api.GetBindingsAsync())[0];
        check(pathless.PlcProjectPath == "" && Matches(pathless, allowed), "空路径旧绑定加载时清除旧工具键和导出目录");
        var options = PlatformOptions.FromBinding(pathless);
        check(options.Prepare(pathless, pathless, out var migrated) == null &&
            migrated.PlcProjectPath == "" && Matches(migrated, allowed), "已有在线绑定保存时保留原空路径");
        check(options.PrepareCpuInspection(pathless, pathless.PlcPlatform, pathless.PlcProjectPath, out var pathlessProbe) == null &&
            pathlessProbe.PlcProjectPath == "" && Matches(pathlessProbe, allowed), "已有在线绑定探测时保留原空路径");
        await CheckRequestsAsync(migrated, pathlessProbe, "", allowed);

        var stale = JsonSerializer.SerializeToNode(allowed)!.AsObject();
        stale["raw_root"] = "old";
        foreach (object receipt in new[]
        {
            Binding(stale, ""),
            Binding(allowed with { ifa_addr = next }, ""),
            Binding(allowed with { ifa_mode = "offline" }, ""),
            Binding(allowed, " "),
            Binding(allowed, project)
        })
        {
            wire.Expect("POST /api-root/api/bindings", JsonSerializer.Serialize(new { ok = true, binding = receipt }),
                JsonSerializer.Serialize(Binding(allowed, "")));
            bool rejected = false;
            try { await api.SaveBindingAsync(migrated); }
            catch (JsonException) { rejected = true; }
            check(rejected, "旧服务补回导出目录或改变地址、模式、空路径时不得确认迁移成功");
        }

        foreach (var (original, form, reason) in new[]
        {
            (pathless with { BindingId = null }, options, "新建在线绑定"),
            (loaded, options, "清空已有工程路径"),
            (pathless with { PlcPlatform = PlatformOptions.Tia }, options, "非汇川绑定"),
            (pathless, offlineOptions, "切换到离线模式"),
            (cachedOffline with { PlcProjectPath = "" }, options, "离线旧绑定转在线")
        })
        {
            check(form.Prepare(original, original with { PlcProjectPath = "" }, out _)?.Field == nameof(BindingInfo.PlcProjectPath),
                reason + "保存时拒绝空路径");
            check(form.PrepareCpuInspection(original, original.PlcPlatform, "", out _)?.Field == nameof(BindingInfo.PlcProjectPath),
                reason + "探测时拒绝空路径");
        }
        check(JsonSerializer.Serialize(loaded.PlcFilter) == before && JsonSerializer.Serialize(cached.PlcFilter) == cachedBefore &&
            JsonSerializer.Serialize(cachedOffline.PlcFilter) == offlineBefore && JsonSerializer.Serialize(legacy) == snapshot &&
            Matches(pathless, allowed), "加载、编辑、保存和探测均不改写原字典");
    }
}
