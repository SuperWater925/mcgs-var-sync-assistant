using System;
using System.Collections.Generic;
using System.Linq;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

internal sealed class RestoreHistory
{
    private readonly Queue<(BackupInfo Backup, string Note)> _entries = new();

    // Keep the original list entry, even when the confirmation used a normalized path.
    // RestoredAt changes on the next read of a successfully restored backup.
    internal void Record(BackupInfo backup, string note)
    {
        _entries.Enqueue((backup with { RestoredAt = null }, note));
        if (_entries.Count > 64) _entries.Dequeue();
    }

    internal string? Find(BackupInfo backup)
    {
        var original = backup with { RestoredAt = null };
        return _entries.LastOrDefault(e => e.Backup == original).Note;
    }
}

// Only confirmation, refresh and the returned status depend on the active page.
// Keep the caller's synchronization context for diagnostics and view callbacks.
internal sealed class RestoreWorkflow(EngineApiClient api, RestoreHistory history,
    Action<string> recordDiagnostic, Func<bool> isCurrent)
{
    internal async Task<string?> RunAsync(BackupInfo backup, bool force, Func<BackupInfo, bool> confirm,
        Func<Task<bool>> refresh, CancellationToken token)
    {
        if (!isCurrent()) return null;
        var context = $"工程编号 {backup.BindingId} · 备份号 {backup.BackupId}" + (force ? " · 强制恢复" : "");
        RollbackResult? result = null;
        try
        {
            var source = EngineApiClient.NormalizeFilePath(backup.SourcePath)
                ?? throw new InvalidOperationException("备份的源文件路径缺失或无效，无法确认恢复位置。请核对备份记录。");
            var confirmed = backup with { SourcePath = source };
            bool accepted = confirm(confirmed);
            if (!isCurrent()) return null;
            if (!accepted) return "已取消恢复。";

            result = await api.RollbackAsync(confirmed.BindingId, confirmed.BackupId, force, token);
            EngineApiClient.VerifyRestore(confirmed, result);
        }
        catch (Exception ex)
        {
            var outcome = result != null || ex is JsonException or HttpRequestException or OperationCanceledException
                ? "恢复结果待核实" : "恢复未完成";
            var detail = Display.FriendlyError(ex.Message);
            history.Record(backup, detail.StartsWith(outcome, StringComparison.Ordinal) ? detail : $"{outcome} · {detail}");
            var receipt = result == null ? "" : $" · 返回路径 {result.RestoredPath} · 文件校验码 {result.Sha256}";
            recordDiagnostic($"{context} · {outcome} · {ex.GetType().Name} · {ex.Message}{receipt}");
            if (ex is EngineIdentityException || isCurrent()) throw;
            return null;
        }

        // Save before refreshing: the new rows must already include this result.
        const string success = "恢复完成，路径和文件校验码一致";
        var message = $"{success}   ·   {result.RestoredPath}";
        history.Record(backup, success);
        recordDiagnostic($"{context} · {message} · 文件校验码 {result.Sha256}");
        if (!isCurrent()) return null;
        try
        {
            return await refresh() && isCurrent() ? message : null;
        }
        catch (Exception ex)
        {
            const string warning = "备份列表暂时无法刷新";
            history.Record(backup, $"{success} · {warning}");
            recordDiagnostic($"{context} · {success} · {warning} · {ex.GetType().Name} · {ex.Message}");
            if (ex is EngineIdentityException) throw;
            if (!isCurrent()) return null;
            if (token.IsCancellationRequested ||
                ex is not (JsonException or InvalidOperationException or HttpRequestException or OperationCanceledException)) throw;
            return $"{message}   ·   {warning}";
        }
    }
}
