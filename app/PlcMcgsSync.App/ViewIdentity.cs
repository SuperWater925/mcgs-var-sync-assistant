using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Security.Cryptography;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.App;

// A new presentation of the same run is a different destination for async work.
internal readonly record struct ViewIdentity(string? BindingId, string? RunId, long Version,
    string SelectionFingerprint = "")
{
    internal bool Matches(string? selectedBinding, SyncPlan? plan, long version, string selectionFingerprint = "") =>
        Version == version && BindingId == selectedBinding && RunId == plan?.RunId &&
        SelectionFingerprint == selectionFingerprint && (plan == null || BindingId == plan.BindingId);

    internal bool Matches(ApplyRequest request) => RunId == request.RunId &&
        SelectionFingerprint == Fingerprint(request.ItemIds, request.RenameModes);

    internal static string Fingerprint(IEnumerable<string> itemIds, IEnumerable<KeyValuePair<string, string>> renameModes)
    {
        // Preserve field and ID boundaries, even for IDs containing separators.
        var selection = new
        {
            ItemIds = itemIds.Order(StringComparer.Ordinal),
            RenameModes = renameModes.OrderBy(pair => pair.Key, StringComparer.Ordinal)
        };
        return Convert.ToHexString(SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(selection)));
    }
}

// Match the visible, eligible picks used by ReviewRow.Request. Keep a generation as
// well as the value so changing away and back cannot revive a pending result.
internal sealed class ReviewViewState
{
    internal ReviewRow[] Rows { get; private set; } = [];
    internal ReviewSelection Selection { get; private set; } = new([]);
    internal long Version { get; private set; }
    internal string SelectionFingerprint => _fingerprint ??= Fingerprint();
    internal event Action? SelectionChanged;
    private string? _fingerprint;
    private bool _batch, _batchEdited;

    private static IEnumerable<ReviewRow> Picks(ReviewRow[] rows) =>
        rows.Where(row => row.Available && row.Selected);

    private string Fingerprint()
    {
        var picks = Picks(Selection.Visible);
        return ViewIdentity.Fingerprint(picks.Select(row => row.Item.ItemId),
            picks.Where(row => row.Rename).Select(row => KeyValuePair.Create(row.Item.ItemId, row.RenameMode)));
    }

    internal void Present(ReviewRow[] rows)
    {
        foreach (var row in Rows) row.PropertyChanged -= RowChanged;
        Rows = rows;
        Selection = new ReviewSelection(rows);
        foreach (var row in rows) row.PropertyChanged += RowChanged;
        _fingerprint = null;
        Version++;
    }

    internal void PageChanged() => Version++;

    private void RowChanged(object? sender, PropertyChangedEventArgs e)
    {
        if (sender is not ReviewRow row || !row.Available) return;
        if (e.PropertyName != nameof(ReviewRow.Selected) &&
            !(row.Selected && e.PropertyName == nameof(ReviewRow.RenameMode))) return;
        if (_batch) _batchEdited = true;
        else if (Array.IndexOf(Selection.Visible, row) >= 0) InvalidateSelection();
    }

    internal void ChangeSelection(Action change)
    {
        var before = Selection.Visible;
        _batchEdited = false;
        _batch = true;
        try { change(); }
        finally
        {
            _batch = false;
            // A filter replaces Visible in plan order without firing row events.
            // A batch edit invalidates once, even if it restores the original picks.
            if (_batchEdited || (before != Selection.Visible && !Picks(before).SequenceEqual(Picks(Selection.Visible))))
                InvalidateSelection();
        }
    }

    private void InvalidateSelection()
    {
        // Defer sorting and hashing until the next capture or comparison.
        _fingerprint = null;
        Version++;
        SelectionChanged?.Invoke();
    }
}

internal interface IReviewView
{
    bool IsCurrent(ViewIdentity view);
    ViewIdentity Present(SyncPlan plan, BindingInfo binding, bool canApply);
    void Report(ViewIdentity view, string message, bool error);
    void ShowResult(ViewIdentity view, ApplyResult result, bool dryRun);
}

// Dry runs need not be persisted by the engine. Keep a short session history,
// read only when rebuilding the history list, never by the live comparison panel.
internal sealed class ReviewHistory
{
    private readonly Queue<(string Binding, string Run, string Generated, string Note)> _entries = new();

    internal void Record(SyncPlan plan, ApplyRequest request, string outcome)
    {
        var action = request.DryRun ? "上次写入前检查" : "上次同步";
        _entries.Enqueue((plan.BindingId, plan.RunId, plan.GeneratedAt, $"{action} · {outcome}"));
        if (_entries.Count > 64) _entries.Dequeue();
    }

    internal string? Find(SyncPlan? plan) => plan == null ? null :
        _entries.LastOrDefault(r => r.Binding == plan.BindingId && r.Run == plan.RunId &&
            r.Generated == plan.GeneratedAt).Note;
}

// Keep the checks and the UI callbacks together on the caller's synchronization context.
// Only a presentation made by this submission can advance its own view identity.
internal static class ReviewWorkflow
{
    internal static bool ReadOnlyComparison(SyncPlan plan, BindingInfo? context) =>
        (context != null && !ExecutionBadge.CanWrite(context, plan)) || ExecutionBadge.IsReadOnly(plan);

    internal static async Task ApplyAsync(EngineApiClient api, IReviewView ui, ViewIdentity view,
        SyncPlan plan, ApplyRequest request, CancellationToken token, ReviewHistory history)
    {
        if (!ui.IsCurrent(view) || view.BindingId != plan.BindingId ||
            view.RunId != plan.RunId || !view.Matches(request)) return;
        ApplyResult? result = null;
        try
        {
            var bindings = await api.GetBindingsWithCapabilitiesAsync(token);
            if (!ui.IsCurrent(view)) return;
            var binding = bindings.Single(b => b.BindingId == plan.BindingId);
            var runs = await api.GetRunsAsync(plan.BindingId, token);
            if (!ui.IsCurrent(view)) return;
            var run = runs.SingleOrDefault(r => r.RunId == plan.RunId && r.BindingId == plan.BindingId);
            if (run == null || !Display.Pending(run) || Display.Remaining(run) is not { } latest)
                throw new InvalidOperationException("对比结果已变化，请从「同步记录与恢复」打开最新记录。");
            latest = ReviewRow.ForDevice(latest, binding.HmiDevice, DriverSelection.PathOf(binding));
            if (ReadOnlyComparison(plan, binding) || ReadOnlyComparison(latest, binding))
                throw new InvalidOperationException("这次只能查看对比结果和导出表格，无法写入工程。");
            if (!ExecutionBadge.AcceptsMode(binding, plan) || !ExecutionBadge.AcceptsMode(binding, latest))
                throw new InvalidOperationException("工程写入方式已改变，请刷新工程列表后重新对比。");
            try { ReviewRow.CheckSelection(plan, latest, request); }
            catch (InvalidOperationException)
            {
                // Show newly reported references with their boxes enabled and clear.
                view = ui.Present(latest, binding, true);
                throw;
            }

            ui.Report(view, request.DryRun ? "正在做写入前检查…" : "正在等待同步结果…", false);
            result = await api.ApplyAsync(plan.BindingId, request, token);
            history.Record(plan, request, request.DryRun
                ? $"检查 {request.ItemIds.Length} 项，跳过 {result.SkippedCount} 项"
                : $"已同步 {result.AppliedCount} 项，跳过 {result.SkippedCount} 项");
            if (!ui.IsCurrent(view) || result.RunId != view.RunId) return;
            if (!request.DryRun && result.AppliedCount > 0)
            {
                // Consumed rows must stay read-only even if the second read fails.
                view = ui.Present(plan, binding, false);
                if (result.AppliedCount < latest.Items.Length)
                {
                    var refreshed = await api.GetRunsAsync(plan.BindingId, token);
                    if (!ui.IsCurrent(view)) return;
                    var updated = refreshed.FirstOrDefault(r => r.RunId == plan.RunId && r.BindingId == plan.BindingId);
                    if (updated != null && Display.Pending(updated) && Display.Remaining(updated) is { } rest)
                        view = ui.Present(rest, binding, true);
                }
            }
            if (ui.IsCurrent(view)) ui.ShowResult(view, result, request.DryRun);
        }
        catch (Exception ex)
        {
            history.Record(plan, request, (result == null ? "未完成" : "回读未完成") + " · " + Display.FriendlyError(ex.Message));
            // Do not bubble a stale failure into the window's status or connection handlers.
            if (!ui.IsCurrent(view)) return;
            ui.Report(view, $"请查看同步记录 · {Display.FriendlyError(ex.Message)}", true);
            throw;
        }
    }
}
