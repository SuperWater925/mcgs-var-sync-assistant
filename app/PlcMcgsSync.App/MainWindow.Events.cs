using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Linq;
using System.Net.Http;
using System.Net.Sockets;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;

namespace PlcMcgsSync.App;

public partial class MainWindow
{
    private async void StartOrReconnect(object sender, RoutedEventArgs e) => await Run(async () =>
    {
        try { await CheckHealth(Token); }
        catch (HttpRequestException ex) when (ex.InnerException is SocketException { SocketErrorCode: SocketError.ConnectionRefused })
        {
            // Never spawn a second service in response to a slow or incompatible listener.
            if (_engineRoot == null)
            {
                RecordDiagnostic("未找到 engine/server.py。");
                throw new InvalidOperationException("找不到本地服务程序，请检查安装文件后重新连接。");
            }
            var start = new ProcessStartInfo("python")
            {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = _engineRoot,
                // Let the engine choose the same registry as its command line.
                ArgumentList = { "-B", "-m", "engine.cli", "serve", "--port", _options.Port.ToString(CultureInfo.InvariantCulture) }
            };
            using var process = StartLocalService(start);
            for (int i = 0; i < 12; i++)
            {
                await Task.Delay(350, Token);
                try { await CheckHealth(Token); break; }
                catch (HttpRequestException) when (!process.HasExited && i < 11) { }
            }
        }
        await RefreshBindings();
        Note("已连接本地服务。");
    }, "正在连接本地服务…");

    private Process StartLocalService(ProcessStartInfo start)
    {
        try { return Process.Start(start) ?? throw new InvalidOperationException("无法启动本地服务，请检查安装文件。"); }
        catch (System.ComponentModel.Win32Exception ex)
        {
            RecordDiagnostic(ex.Message);
            throw new InvalidOperationException("无法启动本地服务，请检查安装文件。", ex);
        }
    }

    private async Task Poll()
    {
        if (_busy || _polling || _exit) return;
        _polling = true;
        var token = Token;
        bool healthy = false;
        try
        {
            var health = await CheckHealth(token);
            healthy = true;
            if (_busy || token.IsCancellationRequested) return;
            if (!_connected || !health.ActiveWatchers.ToHashSet().SetEquals(
                    Projects.Items.Cast<BindingRow>().Where(r => r.Watching).Select(r => r.Id)))
            {
                await Run(RefreshAfterReconnect, "正在更新监控状态…");
                if (!_connected || _busy || token.IsCancellationRequested) return;
            }
            else SetConnection(health);
            await _poller.PollAsync(_api, HandleEvent, token);
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested || _busy) { }
        catch (Exception ex)
        {
            if (token.IsCancellationRequested || _exit) return;
            RecordDiagnostic(ex.Message);
            // Silent degradation: the status bar carries errors, no repeated message boxes.
            if (!healthy)
            {
                if (_connected) Note("本地服务连接已断开，正在尝试重新连接。", true);
                SetConnection(null);
            }
            else Note($"暂时无法读取监控记录 · {Display.FriendlyError(ex.Message)}", true);
        }
        finally { _polling = false; }
    }

    private async Task RefreshAfterReconnect()
    {
        await RefreshBindings();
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
                await RefreshBindings(target.Binding);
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
            await LoadHistory(row, true);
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
            await RefreshBindings();
            int success = 0, changes = 0;
            var errors = new List<string>();
            foreach (var row in Projects.Items.Cast<BindingRow>())
            {
                try
                {
                    var result = await _api.ScanAsync(row.Id, new ScanOptions(), Token);
                    changes += result.Plan.Items.Length;
                    if (row.Id == Current?.Id) Review.Present(result.Plan, row.Binding.Name, context: row.Binding);
                    success++;
                }
                catch (Exception ex)
                {
                    RecordDiagnostic($"{row.Binding.Name} · {ex.Message}");
                    errors.Add($"{row.Binding.Name} · {Display.FriendlyError(ex.Message)}");
                }
            }
            string summary = $"已对比 {success} 个工程，共 {changes} 处不同。" +
                (errors.Count == 0 ? "" : $"有 {errors.Count} 个工程对比失败。");
            RecordActivity(summary + string.Join("   ", errors), errors.Count > 0);
            _tray?.Notify("工程对比完成", summary, errors.Count > 0);
        }, "正在逐个对比工程…");
    }
}
