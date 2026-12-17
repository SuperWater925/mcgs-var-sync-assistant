using System;
using System.Linq;
using System.IO;
using Microsoft.Win32;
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

    private async void ExportNamesClicked(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        var dialog = new SaveFileDialog
        {
            Title = "导出变量名称表", FileName = "变量名称表.json",
            Filter = "名称表 (*.json)|*.json|所有文件 (*.*)|*.*", OverwritePrompt = true
        };
        if (dialog.ShowDialog(this) != true) return;
        await Run(async () =>
        {
            var names = await _api.ReadAliasesAsync(row.Id, Token);
            var file = dialog.FileName;
            await Task.Run(() => PlanReportExporter.ExportNames(file, names));
            Note($"已导出 {names.Count} 项变量名称。");
        }, "正在读取名称表…");
    }

    private async void ImportNamesClicked(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        var dialog = new OpenFileDialog
        {
            Title = "导入变量名称表", Filter = "名称表|*.csv;*.tsv;*.json;*.txt|所有文件 (*.*)|*.*"
        };
        if (dialog.ShowDialog(this) != true) return;
        await Run(async () =>
        {
            var data = await File.ReadAllBytesAsync(dialog.FileName, Token);
            var preview = await _api.PreviewAliasesAsync(row.Id, data, Token);
            var updates = preview["updates"]!.AsArray();
            if (updates.Count == 0) { Note("名称表无需更新。"); return; }
            var sample = string.Join("\n", updates.Take(5).Select(item =>
                $"{item?["canonical_key"]} → {item?["hmi_var_name"]}"));
            if (!_prompts.Confirm(this, "核对变量名称",
                $"将更新「{row.Binding.Name}」的 {updates.Count} 项名称设置。请核对以下示例。\n{sample}\n导入后需重新对比。"))
            { Note("已取消导入。"); return; }
            var count = await _api.ApplyAliasesAsync(row.Id, preview, Token);
            ClearData();
            Note($"已更新 {count} 项名称设置，请重新对比。");
        }, "正在核对名称表…");
    }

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
        var (records, warning) = await _api.GetHistoryRunsAsync(row.Id, Token);
        if (Current?.Id != row.Id) return;
        if (warning != null)
        {
            RecordDiagnostic(warning);
            if (loadPending && Pages.SelectedIndex == 1) throw new InvalidOperationException(warning);
        }
        if (loadPending && warning == null)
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
        RunTitle.Text = warning == null ? $"同步记录   ·   {row.Binding.Name}   ({records.Length})"
            : "暂时无法读取同步记录，仍可查看和恢复备份";
        BackupTitle.Text = $"自动备份   ({backups.Length})";
    }

    private async void ReadHistory(object sender, RoutedEventArgs e)
    {
        if (Current is not { } row) return;
        await Run(async () =>
        {
            await LoadHistory(row, false);
            Note("已刷新，请查看同步记录和自动备份。");
        }, "正在刷新同步记录…");
    }

    private void RunSelected(object sender, SelectionChangedEventArgs e)
    {
        var row = Runs.SelectedItem as RunRow;
        OpenRun.IsEnabled = row?.Run.Plan != null;
        if (row != null && !string.IsNullOrWhiteSpace(row.Run.ErrorMessage))
            RecordDiagnostic($"记录号 {row.Run.RunId}    {row.Run.ErrorMessage}");
    }

    private void SnapshotSelected(object sender, SelectionChangedEventArgs e)
    {
        ForceRestore.IsChecked = false;
        Restore.IsEnabled = !_busy && _connected && Current is { } row &&
            Backups.SelectedItem is SnapshotRow snapshot && snapshot.Backup.BindingId == row.Id;

    }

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
        if (backup.BindingId != row.Id || !_connected) return;
        await Run(async () =>
        {
            bool force = ForceRestore.IsChecked == true;
            ForceRestore.IsChecked = false;
            if (!_prompts.Confirm(this, force ? "强制恢复并覆盖当前修改" : "恢复到此备份",
                $"要把「{row.Binding.Name}」恢复到 {Display.Time(backup.CreatedAt)} 的备份吗？\n以下工程文件将被覆盖，备份之后的修改会丢失。\n{backup.SourcePath}"))
            { Note("已取消恢复。"); return; }
            var result = await _api.RollbackAsync(row.Id, backup.BackupId, force, Token);
            ClearNotice(row.Id);
            Review.Present(null);
            EngineApiClient.VerifyRestore(backup, result);
            var message = $"恢复完成，文件校验码一致   ·   {result.RestoredPath}";
            Backups.ItemsSource = null;
            try { await LoadHistory(row, false); }
            catch (Exception ex) when (!Token.IsCancellationRequested &&
                ex is JsonException or InvalidOperationException or System.Net.Http.HttpRequestException or OperationCanceledException)
            {
                RecordDiagnostic(ex.Message);
                message += "   ·   备份列表暂时无法刷新";
            }
            Note(message);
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
        var binding = (await _api.GetBindingsWithCapabilitiesAsync(Token)).Single(b => b.BindingId == plan.BindingId);
        var run = (await _api.GetRunsAsync(plan.BindingId, Token)).SingleOrDefault(r => r.RunId == request.RunId);
        if (run == null || !Display.Pending(run) || Display.Remaining(run) is not { } latest)
            throw new InvalidOperationException("对比结果已变化，请从「同步记录与恢复」打开最新记录。");
        latest = ReviewRow.ForDevice(latest, binding.HmiDevice, DriverSelection.PathOf(binding));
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
        var action = request.DryRun ? "写入前检查通过" : result.AppliedCount == 0 ? "本次写入" : "已同步";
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
