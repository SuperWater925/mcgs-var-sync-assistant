using System;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class TrayBaselineTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool value, string step)
        {
            if (!value) throw new InvalidOperationException($"托盘与基线检查失败 · {step}");
            checks++;
        }

        Check(!StartupOptions.Parse([]).Minimized, "default foreground");
        foreach (var flag in new[] { "--minimized", "--tray", "--TRAY", "--Minimized" })
        {
            Check(StartupOptions.Parse([flag]) is { Minimized: true, Port: 18765 }, flag);
            Check(StartupOptions.Parse(["--port", "20878", flag]) is
                { Minimized: true, Port: 20878 }, flag + " with port");
        }
        Check(StartupOptions.Parse(["--tray", "--minimized", "--port", "1234"]).Minimized, "equivalent flags");
        foreach (var args in new string[][] { ["--port", "--tray"], ["--tray", "--port"], ["--minimize"] })
        {
            try { StartupOptions.Parse(args); throw new Exception("错误参数未被拒绝"); }
            catch (ArgumentException) { checks++; }
        }

        using var transport = new ContractTransport();
        using var http = transport.CreateClient();
        IEngineApi client = new EngineApiClient(http);
        const string route = "POST /api/bindings/old%2Fline%20%231/adopt-baseline";
        const string id = "old/line #1";
        transport.Expect(route, """
            {"ok":true,"binding_id":"old/line #1","run_id":"r","adopted_count":17,"skipped_count":2,
             "message":"已登记","execution_mode":"offline_mcs"}
            """, "{}");
        var accepted = await client.AdoptBaselineAsync(id);
        Check(accepted is { BindingId: id, RunId: "r", AdoptedCount: 17, SkippedCount: 2, Message: "已登记",
            ExecutionMode: "offline_mcs", CountReported: true }, "adoption receipt");
        transport.Expect(route, """{"ok":true,"adopted":0,"skipped":2}""", "{}");
        Check(await client.AdoptBaselineAsync(id) is { BindingId: id, AdoptedCount: 0, SkippedCount: 2, CountReported: true },
            "nothing to adopt");
        transport.Expect(route, """{"ok":true,"message":"已处理"}""", "{}");
        Check(await client.AdoptBaselineAsync(id) is { CountReported: false, Message: "已处理" }, "missing count is not zero");
        foreach (var error in new[] { """{"ok":false,"error":"unknown route"}""", "<html>404</html>" })
        {
            transport.Expect(route, error, "{}", HttpStatusCode.NotFound);
            try { await client.AdoptBaselineAsync(id); throw new Exception("404 未降级"); }
            catch (InvalidOperationException ex) when (ex.Message.Contains("不支持识别已有变量")) { checks++; }
        }
        foreach (var invalid in new[] { """{"ok":true,"binding_id":"other","adopted_count":1}""",
            """{"ok":true,"adopted_count":-3}""" })
        {
            transport.Expect(route, invalid, "{}");
            try { await client.AdoptBaselineAsync(id); throw new Exception("无效基线回执未被拦截"); }
            catch (JsonException) { checks++; }
        }
        transport.Expect(route, """{"ok":false,"error":"目标工程已变更"}""", "{}", HttpStatusCode.Conflict);
        try { await client.AdoptBaselineAsync(id); throw new Exception("未保留引擎错误"); }
        catch (HttpRequestException ex) when (ex.StatusCode == HttpStatusCode.Conflict && ex.Message.Contains("目标工程已变更")) { checks++; }

        transport.Expect("POST /api/bindings/b1/scan", """
            {"ok":true,"run_id":"r","plan":{"run_id":"r","binding_id":"b1","policy":"option_a","generated_at":"t",
             "summary":{"total_items":3,"auto_apply_count":1,"require_confirm_count":2,"by_action":{"ORPHAN_HMI_VARIABLE":3}},
             "items":[{"item_id":"o","action":"ORPHAN_HMI_VARIABLE","hmi_var_id":7101,"hmi_var_name":"孤立旧温度",
                       "execution_tier":"auto_apply","cleanup_mode":"delete_variable","hmi_references":[],"scan_complete":false},
                      {"item_id":"u","action":"ORPHAN_HMI_VARIABLE","hmi_var_name":"未知扫描结果","execution_tier":"require_confirm"},
                      {"item_id":"c","action":"ORPHAN_HMI_VARIABLE","hmi_var_name":"画面引用变量","execution_tier":"require_confirm",
                       "cleanup_mode":"review_only","blocked_by_references":true,"hmi_references":["炉温页面","曲线","策略"]}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var plan = (await client.ScanAsync("b1", new())).Plan;
        var orphan = plan.Items[0];
        var row = new ReviewRow(orphan, true, false);
        Check(orphan is { HmiVarId: 7101, ExecutionTier: "auto_apply", ScanComplete: false, HmiReferences: [] },
            "preserve cleanup response");
        Check(row.Orphan && row.ActionName == "清理多余变量" && row.Path == "未连接 PLC 通道" &&
            Display.ReferenceTarget(orphan).Contains(orphan.HmiVarName), "action and reference title");
        Check(row.Selected && row.Safe && row.Available && !row.Blocked && row.Impact == "画面未用到",
            "empty list defaults to selected under A");
        var deletion = new ReviewRow(orphan with { Action = "DELETE" }, true, false);
        Check(row.Color != deletion.Color && row.Tint != deletion.Tint, "unique rose badge");
        var readOnly = new ReviewRow(orphan, false, false) { Selected = true };
        Check(!readOnly.Available && !readOnly.Selected, "read-only run");
        var missing = new ReviewRow(plan.Items[1], true, false);
        var referenced = new ReviewRow(plan.Items[2], true, false);
        Check(missing is { Safe: false, Selected: false, Available: true, Blocked: false }, "missing reference evidence");
        Check(referenced is { HasReferences: true, Safe: false, Selected: false, Available: true, Blocked: false }
            && referenced.Impact.Contains("画面或脚本用到 3 处，勾选后将强制执行") &&
            referenced.Impact.Contains("炉温页面") && referenced.ReferenceLines.Length == 3, "reference warning and details");
        var request = ReviewRow.Request(plan.RunId, [row, missing, referenced], false);
        Check(request.ItemIds is ["o"] && request.RenameModes.Count == 0, "only selected ID");
        ReviewRow.CheckSelection(plan, plan, request);
        missing.Selected = referenced.Selected = true;
        var manual = ReviewRow.Request(plan.RunId, [row, missing, referenced], false);
        Check(manual.ItemIds is ["o", "u", "c"], "manual selection includes missing and present references");
        ReviewRow.CheckSelection(plan, plan, manual);

        foreach (string action in new[] { "DELETE", "VISIBILITY_REVOKED", "ORPHAN_HMI_VARIABLE" })
        {
            var legacy = orphan with
            {
                Action = action, ExecutionTier = "require_confirm", CleanupMode = "review_only",
                ReferenceChecked = false, ScanComplete = false, BlockedByReferences = true
            };
            var automatic = new ReviewRow(legacy, true, false);
            Check(automatic is { Safe: false, Selected: false, Available: true, Blocked: false },
                action + " · review_only still needs manual selection when references are empty");
            var policyB = new ReviewRow(legacy, true, true);
            Check(policyB is { Safe: false, Selected: false, Available: true }, action + " · policy B is manual");
            foreach (var item in new[] { legacy with { HmiReferences = null },
                legacy with { HmiReferences = ["工艺画面", "报警"] } })
            {
                var review = new ReviewRow(item, true, false);
                Check(review is { Safe: false, Selected: false, Available: true, Blocked: false },
                    action + " · risk can be selected manually");
                review.SetAutoSelection(true);
                Check(!review.Selected, action + " · batch selection skips items requiring manual input");
                if (item.HmiReferences != null)
                    Check(review.HasReferences && review.Impact.Contains("工艺画面") && review.Impact.Contains("报警"),
                        action + " · show actual references");
                review.Selected = true;
                var selected = ReviewRow.Request(plan.RunId, [review], true);
                Check(selected.ItemIds is ["o"] && selected.DryRun, action + " · selected for preflight");
                var current = plan with { Items = [item] };
                ReviewRow.CheckSelection(current, current, selected);
            }
        }
        foreach (var item in new[]
        {
            orphan with { IsSystem = true },
            orphan with { Blocked = true, Reason = "关联设备通道不可编辑" }
        })
        {
            var blocked = new ReviewRow(item, true, false) { Selected = true };
            Check(blocked.Blocked && !blocked.Available && !blocked.Selected && blocked.BlockReason.Length > 0, "blocked state");
            try { ReviewRow.CheckSelection(plan, plan with { Items = [item] }, request); throw new Exception("提交前未校验变更证据"); }
            catch (InvalidOperationException) { checks++; }
        }
        foreach (var updated in new[] { orphan with { HmiVarId = 7102 }, orphan with { BoundChannels = ["温度通道"] },
            orphan with { HmiReferences = ["新增画面"] } })
        {
            var changed = plan with { Items = [updated] };
            try { ReviewRow.CheckSelection(plan, changed, request); throw new Exception("默认选择的变量身份、通道或引用已变"); }
            catch (InvalidOperationException) { checks++; }
        }
        transport.AssertComplete();
        return (checks, transport.Count);
    }
}
