using System;
using System.Net.Http;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

// Verify both directions of the binding contract without opening a socket or touching a project.
internal static class ModeTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool ok, string step)
        {
            if (!ok) throw new InvalidOperationException("执行模式检查失败 · " + step);
            ++checks;
        }

        using var wire = new ContractTransport();
        using var http = new HttpClient(wire);
        IEngineApi api = new EngineApiClient(http);
        const string save = "POST /api/bindings";

        // Independent field list: a response-only proof, driver capability or runtime mode
        // must never become input to the next update.
        static JsonObject Body(BindingInfo draft, string mode)
        {
            var json = new JsonObject
            {
                ["name"] = draft.Name,
                ["plc_platform"] = draft.PlcPlatform, ["plc_project_path"] = draft.PlcProjectPath,
                ["plc_cpu"] = "", ["plc_filter"] = new JsonObject(),
                ["hmi_platform"] = draft.HmiPlatform, ["hmi_project_path"] = draft.HmiProjectPath,
                ["hmi_device"] = "设备0", ["hmi_mode"] = mode,
                ["sync_policy"] = "option_a", ["s7plus_direction_policy"] = "native", ["auto_watch_enabled"] = false
            };
            if (draft.BindingId != null) json["binding_id"] = draft.BindingId;
            if (draft.HmiDriver != "auto") json["hmi_driver"] = draft.HmiDriver;
            return json;
        }

        void ExpectSave(BindingInfo draft, string requested, string returned)
        {
            var json = Body(draft, requested);
            var response = Body(draft, returned);
            response["binding_id"] = draft.BindingId ?? "b";
            response["native_compile_verified"] = false;
            wire.Expect(save, new JsonObject { ["ok"] = true, ["binding"] = response }.ToJsonString(), json.ToJsonString());
        }

        var source = new BindingInfo
        {
            Name = "产线", PlcProjectPath = @"D:\自检\产线.ap21", HmiProjectPath = @"D:\自检\产线.MCS",
            HmiDriver = "siemens_s7plus", HmiDevice = "设备0"
        };
        Check(source.HmiMode == "auto", "新建默认自动");
        foreach (var (platform, extension, online, offline) in new[]
        {
            ("mcgs_stu", "MCS", "online_stu", "offline_mcs"),
            ("mcgs_pro", "MCP", "online_pro", "offline_mcp")
        })
        {
            Check(ExecutionBadge.ForPlatform("auto", platform) == "auto" &&
                ExecutionBadge.ForPlatform("online_stu", platform) == online &&
                ExecutionBadge.ForPlatform("online_pro", platform) == online &&
                ExecutionBadge.ForPlatform("offline_mcs", platform) == offline &&
                ExecutionBadge.ForPlatform("offline_mcp", platform) == offline, platform + " 切换平台保留选择");
            var draft = source with { HmiPlatform = platform, HmiProjectPath = $@"D:\自检\产线.{extension}" };
            foreach (var (mode, badge) in new[]
            {
                ("auto", "自动模式"), (online, "在线同步"), (offline, "离线写入")
            })
            {
                var create = draft with { HmiMode = mode };
                ExpectSave(create, mode, mode);
                var created = await api.SaveBindingAsync(create);
                Check(created.BindingId == "b" && created.HmiMode == mode && created.HmiPlatform == platform,
                    platform + " 新建 " + mode);
                Check(ExecutionBadge.CanWrite(created) && new BindingRow(created, false).Badge.Label == badge,
                    platform + " 绑定配置徽标 " + mode);

                string nextMode = mode == "auto" ? online : mode == online ? offline : "auto";
                var update = created with
                {
                    Name = "产线修订", HmiMode = nextMode, ExecutionMode = online, NativeCompileVerified = true,
                    RealWriteSupported = true, Receipt = new() { ExecutionMode = online, NativeCompileVerified = true }
                };
                ExpectSave(update, nextMode, nextMode);
                var updated = await api.SaveBindingAsync(update);
                Check(updated.BindingId == created.BindingId && updated.HmiMode == nextMode &&
                    updated.Name == update.Name && updated.NativeCompileVerified == false,
                    platform + " 切换模式并隔离历史回执 " + mode);
            }
        }

        foreach (string driver in new[] { "modbus_tcp", "siemens_smart200" })
        {
            var readOnly = source with { PlcPlatform = "tabular_plc", PlcProjectPath = @"D:\自检\变量.csv", HmiDriver = driver };
            ExpectSave(readOnly, "auto", "auto");
            var saved = await api.SaveBindingAsync(readOnly);
            Check(saved.HmiDriver == driver && !ExecutionBadge.CanWrite(saved) &&
                new BindingRow(saved, false).Badge.Label == "仅查看对比（暂不支持写入）", driver + " 匹配 PLC 来源时允许保存只读绑定");
        }
        var ifa = source with { PlcPlatform = "inovance_ifa", PlcProjectPath = @"D:\自检\生产线.inoapp", HmiDriver = "inovance_freetag" };
        Check(ExecutionBadge.CanWrite(ifa) && ExecutionBadge.ForBinding(ifa).Label == "自动模式",
            "汇川 FreeTag 与 Stu 支持写入");
        Check(!ExecutionBadge.CanWrite(source with { RealWriteSupported = false }),
            "引擎明确返回只读时不能根据本地目录提升能力");

        wire.Expect("POST /api/bindings/b/scan", """
            {"ok":true,"run_id":"inspect","execution_mode":"read_only","real_write_supported":false,
             "plan":{"run_id":"inspect","binding_id":"b","policy":"option_b","generated_at":"t",
             "summary":{"total_items":1,"auto_apply_count":0,"require_confirm_count":1},
             "items":[{"item_id":"x","action":"ADD","execution_tier":"require_confirm","symbolic_path":"温度"}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var preview = await api.ScanAsync("b", new());
        Check(preview.Plan.Items is [{ SymbolicPath: "温度" }] &&
            ExecutionBadge.From(preview.Plan).Label == "仅查看对比（暂不支持写入）" && !ExecutionBadge.AcceptsMode(source, preview.Plan),
            "只读驱动保留差异明细，拒绝提交写入");

        const string legacy = "simulation";
        var stored = source with { BindingId = "old" };
        var row = Body(stored, legacy);
        wire.Expect("GET /api/bindings", new JsonObject { ["ok"] = true, ["bindings"] = new JsonArray(row) }.ToJsonString());
        var history = await api.GetBindingsAsync();
        Check(history is [{ BindingId: "old", HmiMode: "auto" }] &&
            new BindingRow(history[0], false).Badge.Label == "自动模式", "旧台账自动迁移");
        ExpectSave(history[0], "auto", "auto");
        Check((await api.SaveBindingAsync(history[0])).HmiMode == "auto", "保存迁移后的绑定");
        ExpectSave(stored, "auto", legacy);
        try { await api.SaveBindingAsync(stored); throw new Exception("旧引擎的保存回执未被拦截"); }
        catch (Exception ex) when (ex is InvalidOperationException or JsonException)
        {
            Check(ex.Message.Contains("升级"), "旧引擎应明确提示升级");
        }
        var explicitOnline = stored with { HmiMode = "online_stu" };
        var wrongProject = Body(stored, "auto");
        wrongProject["hmi_project_path"] = @"D:\自检\其他.MCS";
        wire.Expect(save, new JsonObject { ["ok"] = true, ["binding"] = wrongProject }.ToJsonString(),
            Body(stored, "auto").ToJsonString());
        try { await api.SaveBindingAsync(stored); throw new Exception("未拦截工程路径被更改的回执"); }
        catch (JsonException ex) { Check(ex.Message.Contains("工程"), "未指定行号时仍校验目标工程"); }
        foreach (var wrong in new[] { "auto", "offline_mcs", "online_pro" })
        {
            ExpectSave(explicitOnline, "online_stu", wrong);
            try { await api.SaveBindingAsync(explicitOnline); throw new Exception("模式回执不匹配未被拒绝 " + wrong); }
            catch (JsonException) { ++checks; }
        }
        wire.AssertComplete();
        return (checks, wire.Count);
    }
}
