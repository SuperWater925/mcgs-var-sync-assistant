using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;

namespace PlcMcgsSync.App;

public partial class MainWindow
{
    private async void StartOrReconnect(object sender, RoutedEventArgs e) =>
        await Run(() => EnsureLocalServiceConnectedAsync(Token), "正在连接本地服务…");

    private async Task EnsureLocalServiceConnectedAsync(CancellationToken token)
    {
        _connecting = true;
        try
        {
            var health = await _launcher.EnsureLocalServiceConnectedAsync(token);
            token.ThrowIfCancellationRequested();
            if (!await RefreshBindings(health: health)) return;
            Note("已连接本地服务。");
        }
        catch (Exception ex) when (!token.IsCancellationRequested)
        {
            SetConnection(null);
            if (ex is ServiceStartException start) RecordDiagnostic(start.Detail);
            if (ex is OperationCanceledException)
                throw new TimeoutException("本地服务响应较慢，请稍后重新连接。", ex);
            throw;
        }
        finally { _connecting = false; }
    }

    private async Task Poll()
    {
        if (_busy || _polling || _exit || _api.RequiresReconnect) return;
        _polling = true;
        var token = Token;
        var view = CaptureView();
        bool wasConnected = _connected;
        bool healthy = false;
        try
        {
            var health = await CheckHealth(token);
            healthy = true;
            if (_busy || token.IsCancellationRequested || !IsCurrent(view)) return;
            // A new process can use the same port and have the same watchers.
            // Drop old selections and restart the event cursor before reloading.
            if (_connectedService != null && !EngineIdentity.SameInstance(_connectedService, health))
            {
                SetConnection(null);
                ClearData();
            }
            if (!_connected || !health.ActiveWatchers.ToHashSet().SetEquals(
                    Projects.Items.Cast<BindingRow>().Where(r => r.Watching).Select(r => r.Id)))
            {
                await Run(RefreshAfterReconnect, "正在更新监控状态…");
                if (!_connected || _busy || token.IsCancellationRequested || !OperationCurrent) return;
                view = CaptureView();
            }
            else SetConnection(health);
            await _poller.PollAsync(_api, evt => IsCurrent(view) ? HandleEvent(evt) :
                throw new OperationCanceledException(), token);
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested || _busy || !IsCurrent(view)) { }
        catch (Exception ex)
        {
            if (token.IsCancellationRequested || _exit) return;
            if (ex is EngineIdentityException)
            {
                RecordDiagnostic(ex.Message);
                SetConnection(null);
                if (IsCurrent(view)) Note(ex.Message, true);
                return;
            }
            if (!IsCurrent(view)) return;
            RecordDiagnostic(ex.Message);
            // Silent degradation: the status bar carries errors, no repeated message boxes.
            if (!healthy)
            {
                if (wasConnected) Note("本地服务连接已断开，正在尝试重新连接。", true);
                SetConnection(null);
            }
            else Note($"暂时无法读取监控记录 · {Display.FriendlyError(ex.Message)}", true);
        }
        finally { _polling = false; }
    }

    private async Task RefreshAfterReconnect()
    {
        if (!await RefreshBindings()) return;
        Note("已更新本地服务和自动监控的状态。");
    }

    // Never change the current selection or open a window from the background poll.
    private Task HandleEvent(EngineEvent evt)
    {
        Token.ThrowIfCancellationRequested();
        if (_busy || _exit) throw new OperationCanceledException();
        string label = Display.Friendly(evt.Title);
        if (string.IsNullOrWhiteSpace(label)) label = "本地服务";
        string message = evt.Kind == "watch_error" ? Display.FriendlyError(evt.Message) : Display.Friendly(evt.Message);
        if (evt.Kind == "watch_error" || message != evt.Message || label != evt.Title)
            RecordDiagnostic($"{Display.Time(evt.CreatedAt)}    {evt.Title}    {evt.Message}");
        if (string.IsNullOrWhiteSpace(evt.Message) && evt.Kind == "watch_error")
            message = "自动监控遇到问题，请查看诊断信息。";
        ShowMessage(Activity, $"{Display.Time(evt.CreatedAt)}    {label}    {message}");
        if (!Display.IsLiveEvent(evt, _connectedAt, DateTimeOffset.UtcNow)) return Task.CompletedTask;
        switch (evt.Kind)
        {
            case "watch_error":
                Note(message, true);
                break;
            case "auto_synced":
                Note(string.IsNullOrWhiteSpace(message) ? label : message);
                string? project = Projects.Items.Cast<BindingRow>().FirstOrDefault(r => r.Id == evt.BindingId)?.Binding.Name;
                _prompts.Notify(_tray!, string.IsNullOrWhiteSpace(project) ? "自动同步" : "自动同步 · " + project, message, false);
                break;
            case "confirm_required":
                if (_notice == (evt.BindingId, evt.RunId) ||
                    Review.Plan is { } visible && visible.BindingId == evt.BindingId && visible.RunId == evt.RunId)
                    break;
                _notice = (evt.BindingId, evt.RunId);
                ReviewNotice.Visibility = Visibility.Visible;
                string name = Projects.Items.Cast<BindingRow>().FirstOrDefault(r => r.Id == evt.BindingId)?.Binding.Name ?? label;
                string hint = $"「{name}」有变量需要确认，请在「变量对比」里查看。";
                Note(hint);
                _prompts.Notify(_tray!, "需要确认 · " + name, hint, true);
                break;
        }
        return Task.CompletedTask;
    }

    private void ClearNotice(string bindingId)
    {
        if (_notice?.Binding != bindingId) return;
        _notice = null;
        ReviewNotice.Visibility = Visibility.Collapsed;
    }

    private async void OpenPending(object sender, RoutedEventArgs e) => await OpenNotice();

    private async Task OpenNotice()
    {
        if (_notice is not { } target || !_connected) return;
        await Run(async () =>
        {
            var row = Projects.Items.Cast<BindingRow>().FirstOrDefault(r => r.Id == target.Binding);
            if (row == null)
            {
                if (!await RefreshBindings(target.Binding)) return;
                if (Current?.Id != target.Binding)
                {
                    ClearNotice(target.Binding);
                    Note("这个工程已从列表中移除。");
                    return;
                }
                row = Current;
            }
            Projects.SelectedItem = row;
            Pages.SelectedIndex = 1;
            FollowView();
            if (!await LoadHistory(row, true)) return;
            Note(Review.Plan == null ? "这条记录已处理或已过期。" : "已打开需要确认的变量。");
        }, "正在读取需要确认的变量…");
    }

    private async void ScanAll()
    {
        if (_busy)
        {
            const string message = "请等当前操作完成后再对比全部工程。";
            Note(message);
            _tray?.Notify("暂时无法对比", message);
            return;
        }
        await Run(async () =>
        {
            if (!await RefreshBindings()) return;
            int success = 0, changes = 0;
            var errors = new List<string>();
            foreach (var row in Projects.Items.Cast<BindingRow>())
            {
                try
                {
                    var result = await _api.ScanAsync(row.Id, new ScanOptions(), Token);
                    changes += result.Plan.Items.Length;
                    if (OperationCurrent && row.Id == Current?.Id && result.Plan.BindingId == row.Id)
                    {
                        Review.Present(result.Plan, row.Binding.Name, context: row.Binding);
                        FollowView();
                    }
                    success++;
                }
                catch (Exception ex) when (ex is not EngineIdentityException)
                {
                    if (OperationCurrent) RecordDiagnostic($"{row.Binding.Name} · {ex.Message}");
                    errors.Add($"{row.Binding.Name} · {Display.FriendlyError(ex.Message)}");
                }
            }
            if (!OperationCurrent) return;
            string summary = $"已对比 {success} 个工程，共 {changes} 处不同。" +
                (errors.Count == 0 ? "" : $"有 {errors.Count} 个工程对比失败。");
            RecordActivity(summary + string.Join("   ", errors), errors.Count > 0);
            _tray?.Notify("工程对比完成", summary, errors.Count > 0);
        }, "正在逐个对比工程…");
    }
}
