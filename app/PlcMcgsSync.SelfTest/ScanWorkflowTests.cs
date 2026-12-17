using System;
using System.Net.Http;
using System.Text.Json;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ScanWorkflowTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool ok, string label)
        {
            if (!ok) throw new InvalidOperationException("立即同步校验失败 · " + label);
            checks++;
        }

        using var wire = new ContractTransport();
        using var http = new HttpClient(wire);
        var api = new EngineApiClient(http);
        var binding = new BindingInfo { BindingId = "b" };
        var deletion = new DiffItem { ItemId = "d", Action = "DELETE", ExecutionTier = "auto_apply",
            HmiReferences = [], ScanComplete = false, ReferenceChecked = false, HmiVarName = "设备0_旧值" };
        var referenced = deletion with { ItemId = "x", HmiVarName = "设备0_设定", HmiReferences = ["温区画面"] };
        var plan = new SyncPlan("r", "b", "option_a", "t", new(2, 1, 1), [referenced, deletion]);
        var single = plan with { Items = [deletion], Summary = new(1, 1, 0) };
        var json = new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower };
        void Scan(SyncPlan data, object? receipt, bool sync = true) =>
            wire.Expect("POST /api/bindings/b/scan", JsonSerializer.Serialize(new
            {
                ok = true, run_id = "r", plan = data, auto_applied_result = receipt
            }, json), sync
                ? """{"trigger":"manual","force_full":false,"auto_execute_safe":true}"""
                : """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");

        Scan(single, null, false);
        var preview = await ScanOutcome.ScanAsync(api, binding, false);
        Check(preview is { OpenReview: true, CanApply: true } && preview.Message.Contains("未修改工程"),
            "仅对比查看保留可勾选的变量");
        Check(preview.Plan.Items[0] is { ExecutionTier: "auto_apply", RequiresReferenceCheck: false },
            "不改写删除项的执行层级");

        Scan(single, new { applied_count = 1, execution_mode = "online_stu", native_compile_verified = true });
        var applied = await ScanOutcome.ScanAsync(api, binding, true);
        Check(applied is { OpenReview: false, CanApply: false } && applied.Message.Contains("已自动同步"),
            "全量成功不切页，禁止重复提交");
        Check(ExecutionBadge.From(applied.Plan).Label == "在线同步 · 已编译检查", "显示自动同步后的编译检查结果");
        Scan(plan with { Items = [], Summary = new(0, 0, 0) }, null);
        Check(await ScanOutcome.ScanAsync(api, binding, true) is { OpenReview: false, CanApply: false },
            "变量没有变化时留在同步工程页");
        Scan(single with { Policy = "option_b" }, null);
        var manual = await ScanOutcome.ScanAsync(api, binding with { SyncPolicy = "option_b" }, true);
        Check(manual is { OpenReview: true, CanApply: true, Plan.Policy: "option_b" }
            && manual.Message.Contains("勾选要同步的变量"), "手动确认时打开变量对比");

        Scan(plan, new { applied_count = 1, applied_ids = new[] { "d" } });
        var partial = await ScanOutcome.ScanAsync(api, binding, true);
        Check(partial is { OpenReview: true, CanApply: true, Plan.Items: [{ ItemId: "x" }] } &&
            partial.Plan.Summary is { TotalItems: 1, AutoApplyCount: 0 } &&
            partial.Message.Contains("还有 1 项需要手动确认"), "只显示还需要手动确认的变量");
        Scan(plan, new { applied_ids = new[] { "d" } });
        Check(await ScanOutcome.ScanAsync(api, binding, true) is { OpenReview: true, Plan.Items: [{ ItemId: "x" }] },
            "只有已执行项编号时不重复读取历史");
        Scan(plan, new { applied_count = 0 });
        Check(await ScanOutcome.ScanAsync(api, binding, true) is { OpenReview: true, Plan.Items.Length: 2 },
            "未自动写入时仍可直接勾选");

        Scan(plan, new { applied_count = 1, status = "partial" });
        wire.Expect("GET /api/bindings/b/runs", JsonSerializer.Serialize(new { ok = true, runs = new[]
        {
            new RunInfo("other", "b", "watch", "option_a", "planned", "t", Plan: single with { RunId = "other" }),
            new RunInfo("r", "b", "manual", "option_a", "partial", "t", Plan: plan, AppliedIds: ["d"])
        } }, json));
        var remaining = await ScanOutcome.ScanAsync(api, binding, true);
        Check(remaining is { OpenReview: true, Plan.Items: [{ ItemId: "x" }] }, "根据本次记录号查找待处理项");
        var row = new ReviewRow(remaining.Plan.Items[0], true, false);
        Check(row is { Available: true, Selected: false, Safe: false }, "引用项默认留给手选");
        row.Selected = true;
        var request = ReviewRow.Request("r", [row], false);
        ReviewRow.CheckSelection(remaining.Plan, remaining.Plan, request);
        wire.Expect("POST /api/bindings/b/apply",
            """{"ok":true,"run_id":"r","status":"applied","applied_count":1,"skipped_count":0}""",
            """{"run_id":"r","item_ids":["x"],"rename_modes":{},"dry_run":false}""");
        Check((await api.ApplyAsync("b", request)).AppliedCount == 1, "手选引用项只发送一次执行请求");

        var readOnly = binding with { RealWriteSupported = false };
        Scan(single, null, false);
        Check(await ScanOutcome.ScanAsync(api, readOnly, false) is { OpenReview: true, CanApply: false },
            "只读驱动只预览");
        try { await ScanOutcome.ScanAsync(api, readOnly, true); throw new Exception("只读驱动不应发起写入"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("仅对比查看"), "发请求前阻止只读写入"); }
        Scan(single, new { run_id = "wrong", applied_count = 1 });
        try { await ScanOutcome.ScanAsync(api, binding, true); throw new Exception("记录号不符"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("记录号") && ex.Message.Contains("不符"), "拒绝其他同步记录的结果"); }
        Scan(single, new { applied_count = 2 });
        try { await ScanOutcome.ScanAsync(api, binding, true); throw new Exception("写入数量超出计划"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("数量"), "拒绝异常计数"); }
        Scan(single, new { ok = false, error = "文件被占用" });
        try { await ScanOutcome.ScanAsync(api, binding, true); throw new Exception("不应报告成功"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("文件被占用"), "保留自动写入错误"); }
        Scan(single, new { status = "preview", applied_count = 1 });
        try { await ScanOutcome.ScanAsync(api, binding, true); throw new Exception("预演回执不应显示自动同步成功"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("自动同步"), "预演不能代替实际写入"); }
        Scan(single, new { applied_count = 1, receipt = new { real_write_supported = false } });
        try { await ScanOutcome.ScanAsync(api, binding, true); throw new Exception("矛盾的回执不应显示成功"); }
        catch (InvalidOperationException ex) { Check(ex.Message.Contains("只读"), "核对自动写入能力和回执数量"); }
        Scan(single, new { applied_count = "1", execution_mode = "Next.Route" });
        var next = await ScanOutcome.ScanAsync(api, binding, true);
        Check(next.Message.Contains("已自动同步") && !next.CanApply, "未来写入模式和字符串计数");
        wire.AssertComplete();
        return (checks, wire.Count);
    }
}
