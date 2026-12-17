using System;
using System.Linq;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

// A scan performs the automatic write on the engine. Never replay that write via /apply.
internal sealed record ScanOutcome(SyncPlan Plan, bool OpenReview, bool CanApply, string Message)
{
    public static async Task<ScanOutcome> ScanAsync(IEngineApi api, BindingInfo binding, bool synchronize,
        CancellationToken token = default)
    {
        string id = binding.BindingId ?? throw new InvalidOperationException("请先保存工程设置。");
        if (synchronize && !ExecutionBadge.CanWrite(binding))
            throw new InvalidOperationException("当前通信驱动不支持写入，请点击「仅对比查看」。");
        var result = await api.ScanAsync(id, new ScanOptions(AutoExecuteSafe: synchronize), token);
        var plan = result.Plan;
        int total = plan.Items.Length;
        bool writable = ExecutionBadge.CanWrite(binding, plan);
        if (!synchronize || !writable)
        {
            if (result.AutoAppliedResult is { ValueKind: JsonValueKind.Object } unexpected &&
                (unexpected.TryGetProperty("applied_count", out var applied) && int.TryParse(applied.ToString(), out int number) && number > 0 ||
                 unexpected.TryGetProperty("applied_ids", out var keys) && keys.ValueKind == JsonValueKind.Array && keys.GetArrayLength() > 0))
                throw new InvalidOperationException("只读对比与写入回执不一致，请立即核对工程和同步记录。");
            return new(plan, true, writable, $"对比完成，共 {total} 处不同，未修改工程。");
        }
        if (total == 0) return new(plan, false, false, "对比完成，变量没有变化。");
        if (result.AutoAppliedResult is not { } receipt)
            return new(plan, true, true, $"共 {total} 处不同，请勾选要同步的变量。");

        if (receipt.ValueKind != JsonValueKind.Object ||
            receipt.TryGetProperty("run_id", out var runId) && runId.ToString() != result.RunId)
            throw new InvalidOperationException("自动同步的记录号与本次对比不符，请查看同步记录。");
        if (receipt.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.False ||
            receipt.TryGetProperty("status", out var status) &&
            (ExecutionBadge.Failed(status.ToString()) || ExecutionBadge.Preview(status.ToString())))
            throw new InvalidOperationException(receipt.TryGetProperty("error", out var error)
                ? error.ToString() : "自动同步失败，请查看同步记录。");

        int? count = receipt.TryGetProperty("applied_count", out var value) &&
            int.TryParse(value.ToString(), out int n) ? n : null;
        if (count < 0 || count > total)
            throw new InvalidOperationException("自动同步的数量与对比结果不符，请查看同步记录。");
        if (count == total) return new(plan, false, false, $"已自动同步全部 {total} 处变化。");
        if (count == 0) return new(plan, true, true, $"没有自动同步的变量，共 {total} 项需要手动确认。");

        // For partial writes a count alone cannot tell which rows have already been consumed.
        // Prefer explicit IDs. Otherwise read the matching run, never a different pending plan.
        SyncPlan? remaining = null;
        if (receipt.TryGetProperty("applied_ids", out var ids) && ids.ValueKind == JsonValueKind.Array)
            remaining = Display.WithoutApplied(plan, ids.EnumerateArray().Select(i => i.ToString()));
        if (remaining == null || count.HasValue && count != total - remaining.Items.Length)
        {
            var run = (await api.GetRunsAsync(id, token)).FirstOrDefault(r => r.RunId == result.RunId);
            if (ExecutionBadge.Capability(run) == false || ExecutionBadge.Capability(run?.Plan) == false)
                throw new InvalidOperationException("同步记录显示当前驱动只支持对比，请核对工程和写入结果。");
            if (count == null && run?.Status is "applied" or "auto_synced")
                return new(run.Plan ?? plan, false, false, $"已自动同步全部 {total} 处变化。");
            remaining = run != null && Display.Pending(run) ? Display.Remaining(run) : null;
        }
        if (remaining == null || remaining.Items.Length >= total ||
            count.HasValue && total - remaining.Items.Length != count)
            throw new InvalidOperationException("无法确定哪些变量已自动同步，请查看同步记录后重新对比。");
        int left = remaining.Items.Length;
        return left == 0 ? new(plan, false, false, $"已自动同步全部 {total} 处变化。")
            : new(remaining, true, true, $"已自动同步 {total - left} 项，还有 {left} 项需要手动确认。");
    }
}
