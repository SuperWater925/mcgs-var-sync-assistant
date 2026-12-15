using System;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;

namespace PlcMcgsSync.App;

public partial class MainWindow
{
    private async void EditProject(object sender, RoutedEventArgs e) => await Run(async () =>
    {
        var editor = new BindingWindow(sender == Add ? null : Current?.Binding, _api) { Owner = this };
        if (editor.ShowDialog() != true) { Note("已取消设置。"); return; }
        var saved = editor.Result;
        await RefreshBindings(saved.BindingId);
        Note($"已保存工程设置 · {saved.Name}");
    }, "正在设置同步工程…");

    private async void RemoveProject(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        await Run(async () =>
        {
            if (!_prompts.Confirm(this, "移除工程", $"要从列表中移除「{row.Binding.Name}」吗？\n移除后将停止自动监控，此工程的同步记录和备份记录可能被清除。"))
            { Note("已取消移除。"); return; }
            await _api.DeleteBindingAsync(row.Id, Token);
            ClearNotice(row.Id);
            await RefreshBindings();
            Note($"已移除工程 · {row.Binding.Name}");
        }, "正在移除工程…");
    }

    private async void ToggleWatch(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        await Run(async () =>
        {
            var state = await _api.SetWatchAsync(row.Id, !row.Watching, Token);
            await RefreshBindings(row.Id);
            Note($"{row.Binding.Name} · {(state.Watching ? "已开启自动监控" : "已停止自动监控")}");
        }, row.Watching ? "正在停止自动监控…" : "正在开启自动监控…");
    }

    private async void AdoptBaseline(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row || !_connected || !ExecutionBadge.CanWrite(row.Binding)) return;
        await Run(async () =>
        {
            var receipt = await _api.AdoptBaselineAsync(row.Id, Token);
            ClearNotice(row.Id);
            // A new baseline changes the next comparison. Never reuse a plan created against the old one.
            ClearData();
            var stats = receipt.CountReported
                ? $"已记录 {receipt.AdoptedCount} 个已有变量，跳过 {receipt.SkippedCount} 个" : "已收到识别已有变量的请求";
            string message = Display.Friendly(receipt.Message);
            if (message != receipt.Message) RecordDiagnostic(receipt.Message);
            if (string.IsNullOrWhiteSpace(message)) message = "请重新对比变量。";
            RecordActivity($"{row.Binding.Name}   ·   {stats}   ·   {message}");
        }, "正在识别触摸屏里已有的变量…");
    }

    private async void ScanCurrent(object sender, RoutedEventArgs e) => await ScanSelected(false);

    private async void ScanAndSyncCurrent(object sender, RoutedEventArgs e) => await ScanSelected(true);

    private async Task ScanSelected(bool synchronize)
    {
        if (Current is not { } row || !_connected) return;
        await Run(async () =>
        {
            Review.Present(null);
            var outcome = await ScanOutcome.ScanAsync(_api, row.Binding, synchronize, Token);
            ClearNotice(row.Id);
            Review.Present(outcome.Plan, row.Binding.Name, outcome.CanApply, row.Binding);
            if (outcome.OpenReview) Pages.SelectedIndex = 1;
            var badge = ExecutionBadge.From(outcome.Plan, row.Binding);
            RecordActivity($"{row.Binding.Name}   ·   {badge.Label}   ·   {outcome.Message}");
        }, synchronize ? "正在对比并同步变量…" : "正在对比变量，不会修改工程…");
    }

    private async Task LoadHistory(BindingRow row, bool loadPending)
    {
        var records = await _api.GetRunsAsync(row.Id, Token);
        if (Current?.Id != row.Id) return;
        if (loadPending)
        {
            string? requested = _notice?.Binding == row.Id ? _notice.Value.Run : null;
            var pending = records.FirstOrDefault(r => Display.Pending(r) && r.Plan != null &&
                (string.IsNullOrEmpty(requested) || r.RunId == requested));
            Review.Present(pending == null ? null : Display.Remaining(pending), row.Binding.Name, context: row.Binding);
            ClearNotice(row.Id);
            if (Pages.SelectedIndex == 1) return;
        }
        var backups = await _api.GetBackupsAsync(row.Id, Token);
        if (Current?.Id != row.Id) return;
        Runs.ItemsSource = records.Select(r => new RunRow(r)).ToArray();
        Backups.ItemsSource = backups.Select(b => new SnapshotRow(b)).ToArray();
        Runs.SelectedIndex = records.Length == 0 ? -1 : 0;
        Backups.SelectedIndex = -1;
        RunTitle.Text = $"同步记录   ·   {row.Binding.Name}   ({records.Length})";
        BackupTitle.Text = $"自动备份   ({backups.Length})";
    }

    private async void ReadHistory(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        await Run(async () =>
        {
            await LoadHistory(row, false);
            Note("同步记录和自动备份已更新。");
        }, "正在刷新同步记录…");
    }

    private void RunSelected(object sender, SelectionChangedEventArgs e)
    {
        var row = Runs.SelectedItem as RunRow;
        OpenRun.IsEnabled = row?.Run.Plan != null;
        if (row != null && !string.IsNullOrWhiteSpace(row.Run.ErrorMessage))
            RecordDiagnostic($"记录号 {row.Run.RunId}    {row.Run.ErrorMessage}");
    }

    private void SnapshotSelected(object sender, SelectionChangedEventArgs e) =>
        Restore.IsEnabled = _connected && Current is { } row && ExecutionBadge.CanWrite(row.Binding)
            && Backups.SelectedItem is SnapshotRow;

    private void ShowRun(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row || Runs.SelectedItem is not RunRow { Run: var run } || run.Plan == null) return;
        Review.Present(Display.Remaining(run), row.Binding.Name, Display.Pending(run), context: row.Binding);
        Pages.SelectedIndex = 1;
        Note($"已打开变量对比 · 记录号 {run.RunId}");
    }

    private async void Rollback(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row || Backups.SelectedItem is not SnapshotRow { Backup: var backup }) return;
        if (backup.BindingId != row.Id || !ExecutionBadge.CanWrite(row.Binding)) return;
        await Run(async () =>
        {
            if (!_prompts.Confirm(this, "恢复到此备份",
                $"要把「{row.Binding.Name}」恢复到 {Display.Time(backup.CreatedAt)} 的备份吗？\n以下工程文件将被覆盖，备份之后的修改会丢失。\n{backup.SourcePath}"))
            { Note("已取消恢复。"); return; }
            var result = await _api.RollbackAsync(row.Id, backup.BackupId, Token);
            ClearNotice(row.Id);
            Review.Present(null);
            await LoadHistory(row, false);
            if (!string.Equals(result.Sha256, backup.SourceSha256, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("恢复后的文件校验码与备份不一致，请立即检查工程文件。");
            Note($"{ExecutionBadge.From(result).Label}   ·   恢复完成，文件校验码一致   ·   {result.RestoredPath}");
        }, "正在恢复备份并核对文件校验码…");
    }

    private async void SubmitReview(ApplyRequest request)
    {
        if (_busy || _exit || Review.Plan is not { } plan || plan.RunId != request.RunId ||
            Current?.Id != plan.BindingId) return;
        await Run(async () =>
        {
            try { await ApplySelection(plan, request); }
            catch (Exception ex)
            {
                Review.Report($"请查看同步记录 · {Display.FriendlyError(ex.Message)}", true);
                throw;
            }
        }, request.DryRun ? "正在做写入前检查…" : "正在同步勾选的变量…");
    }

    private async Task ApplySelection(SyncPlan plan, ApplyRequest request)
    {
        var binding = (await _api.GetBindingsAsync(Token)).Single(b => b.BindingId == plan.BindingId);
        if (!ExecutionBadge.CanWrite(binding))
            throw new InvalidOperationException("当前通信驱动只能对比变量和导出表格，无法写入工程。");
        var run = (await _api.GetRunsAsync(plan.BindingId, Token)).SingleOrDefault(r => r.RunId == request.RunId);
        if (run == null || !Display.Pending(run) || Display.Remaining(run) is not { } latest)
            throw new InvalidOperationException("对比结果已变化，请从「同步记录与恢复」打开最新记录。");
        latest = ReviewRow.ForDevice(latest, binding.HmiDevice);
        if (DiffPanel.ReadOnlyComparison(plan, binding) || DiffPanel.ReadOnlyComparison(latest, binding))
            throw new InvalidOperationException("这次只能查看对比结果和导出表格，无法写入工程。");
        if (!ExecutionBadge.AcceptsMode(binding, plan) || !ExecutionBadge.AcceptsMode(binding, latest))
            throw new InvalidOperationException("工程写入方式已改变，请刷新工程列表后重新对比。");
        try { ReviewRow.CheckSelection(plan, latest, request); }
        catch (InvalidOperationException)
        {
            // Show any newly reported references with their boxes enabled and clear.
            Review.Present(latest, binding.Name, context: binding);
            throw;
        }
        Review.Report(request.DryRun ? "正在做写入前检查…" : "正在等待同步结果…");
        var result = await _api.ApplyAsync(plan.BindingId, request, Token);
        var action = request.DryRun ? "写入前检查通过" : "已同步";
        var badge = ExecutionBadge.From(result);
        var description = $"{badge.Label}   ·   {action} {result.AppliedCount} 项，跳过 {result.SkippedCount} 项";
        if (result.SkippedCount > 0 && result.Details != null)
        {
            var reasons = result.Details.Where(v => v.ValueKind == JsonValueKind.Object && v.TryGetProperty("reason", out _))
                .Select(v => v.GetProperty("reason").ToString()).Where(s => s.Length > 0).Distinct().ToArray();
            if (reasons.Length > 0)
            {
                RecordDiagnostic(string.Join("\n", reasons));
                description += "   " + string.Join("；", reasons.Select(reason => Display.Friendly(reason)).Distinct());
            }
        }
        if (!request.DryRun && result.AppliedCount > 0)
        {
            // Keep consumed rows read-only. Never replace them with an unrelated run.
            Review.Present(plan, binding.Name, false, binding);
            if (result.AppliedCount < latest.Items.Length)
            {
                var updated = (await _api.GetRunsAsync(plan.BindingId, Token)).FirstOrDefault(r => r.RunId == plan.RunId);
                if (updated != null && Display.Pending(updated) && Display.Remaining(updated) is { } rest)
                    Review.Present(rest, binding.Name, context: binding);
            }
        }
        Review.ShowResult(result);
        Review.Report(description, result.SkippedCount > 0);
        RecordActivity(description, result.SkippedCount > 0);
    }
}
