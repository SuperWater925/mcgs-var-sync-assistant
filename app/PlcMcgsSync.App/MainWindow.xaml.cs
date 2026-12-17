using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

namespace PlcMcgsSync.App;

public partial class MainWindow : Window
{
    private readonly HttpClient _http = new(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false })
        { Timeout = TimeSpan.FromMinutes(5) };
    private static readonly string ReleaseVersion = typeof(MainWindow).Assembly.GetName().Version!.ToString(3);
    private readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromSeconds(3) };
    private readonly CancellationTokenSource _session = new();
    private readonly EngineApiClient _api;
    private readonly EngineLauncher _launcher;
    private readonly StartupOptions _options;
    private readonly UiSettings _settings;
    private readonly string? _engineRoot;
    private readonly EventPoller _poller = new();
    private HealthInfo? _connectedService;
    private ReviewHistory _reviewHistory = new();
    private readonly RestoreHistory _restoreHistory = new();
    private readonly IDesktopPrompts _prompts;
    private readonly List<string> _diagnosticMessages = [];
    private string _diagnosticSummary = "";
    private TrayService? _tray;
    private (string Binding, string Run)? _notice;
    private DateTimeOffset _connectedAt;
    private bool _busy, _polling, _connecting, _connected, _exit, _initializing = true;
    private CancellationToken Token => _session.Token;
    private BindingRow? Current => Projects.SelectedItem as BindingRow;

    internal MainWindow(StartupOptions options, IDesktopPrompts prompts)
    {
        _options = options;
        _engineRoot = options.FindEngineRoot();
        _settings = new UiSettings(UiSettings.SettingsPath(options, _engineRoot));
        _http.BaseAddress = Display.EngineEndpoint = _options.Endpoint;
        _prompts = prompts;
        _api = new EngineApiClient(_http, options);
        _launcher = new EngineLauncher(_engineRoot, options, CheckHealth);
        InitializeComponent();
        ShowNotificationSetting(_settings.SystemNotificationsEnabled);
        ShowAlwaysOnTop(_settings.AlwaysOnTop);
        _settings.NotificationsChanged += ShowNotificationSetting;
        _settings.AlwaysOnTopChanged += ShowAlwaysOnTop;
        Activated += (_, _) => RefreshWindowSettings();
        MinWidth = Math.Min(MinWidth, SystemParameters.WorkArea.Width);
        MinHeight = Math.Min(MinHeight, SystemParameters.WorkArea.Height);
        Width = Math.Min(Width, SystemParameters.WorkArea.Width);
        Height = Math.Min(Height, SystemParameters.WorkArea.Height);
        Review.Requested += SubmitReview;
        Review.ReviewSelectionChanged += () =>
        {
            if (Pages.SelectedIndex == 1) Note("勾选项或改名方式已变化，请重新进行写入前检查。");
        };
        _timer.Tick += async (_, _) =>
        {
            _settings.Refresh();
            await Poll();
        };
        // Also support a window created directly by a host. Tray startup never needs Loaded.
        Loaded += async (_, _) => await StartSessionAsync();
        Closing += HideToTray;
        Closed += (_, _) =>
        {
            _timer.Stop();
            _settings.NotificationsChanged -= ShowNotificationSetting;
            _settings.AlwaysOnTopChanged -= ShowAlwaysOnTop;
            _session.Cancel();
            _session.Dispose();
            _tray?.Dispose();
            _http.Dispose();
        };
    }

    private void ShowNotificationSetting(bool enabled) => SystemNotifications.IsChecked = enabled;

    private void ToggleSystemNotifications(object sender, RoutedEventArgs e) =>
        _settings.SystemNotificationsEnabled = SystemNotifications.IsChecked == true;

    private void ToggleAlwaysOnTop(object sender, RoutedEventArgs e) =>
        _settings.AlwaysOnTop = AlwaysOnTop.IsChecked == true;

    private void ShowAlwaysOnTop(bool enabled)
    {
        AlwaysOnTop.IsChecked = enabled;
        Topmost = enabled;
    }

    private void RefreshWindowSettings()
    {
        _settings.Refresh();
        if (Topmost != _settings.AlwaysOnTop) ShowAlwaysOnTop(_settings.AlwaysOnTop);
    }

    internal async Task StartSessionAsync()
    {
        if (_tray != null || _exit) return;
        _tray = new TrayService(_settings, Open, ScanAll, Exit);
        _initializing = false;
        await Run(LoadSource, "正在连接本地服务…");
        if (!_exit) _timer.Start();
    }

    private async void Open()
    {
        RefreshWindowSettings();
        Show();
        if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
        Activate();
        await OpenNotice();
    }

    private void Exit()
    {
        if (_busy && !_connecting)
        {
            const string message = "请在当前操作完成后退出。";
            Note(message);
            _tray?.Notify("操作尚未完成", message);
            return;
        }
        _exit = true;
        _session.Cancel();
        System.Windows.Application.Current.Shutdown();
    }

    private void HideToTray(object? sender, CancelEventArgs e)
    {
        if (_exit || _tray == null) return;
        e.Cancel = true;
        Hide();
    }

    private static void ShowMessage(TextBlock target, string text)
    {
        target.Text = Display.SingleLine(text);
        target.ToolTip = text;
    }

    private void Note(string text, bool warning = false)
    {
        ShowMessage(Status, text);
        Status.Foreground = (Brush)FindResource(warning ? "Danger" : "Ink");
    }

    private void RecordActivity(string text, bool warning = false)
    {
        ShowMessage(Activity, text);
        Note(text, warning);
    }

    // Keep the original service messages available across health refreshes, in memory only.
    internal void RecordDiagnostic(string? message)
    {
        if (string.IsNullOrWhiteSpace(message) || _diagnosticMessages.FirstOrDefault() == message) return;
        _diagnosticMessages.Remove(message);
        _diagnosticMessages.Insert(0, message);
        if (_diagnosticMessages.Count > 8) _diagnosticMessages.RemoveAt(8);
        RefreshDiagnostics();
    }

    private void RefreshDiagnostics()
    {
        string text = _diagnosticSummary;
        if (_diagnosticMessages.Count != 0)
            text += "\n最近的原始信息\n" + string.Join("\n", _diagnosticMessages);
        if (Diagnostics.Text != text) Diagnostics.Text = text;
    }

    // Keep history, comparison, scrolling, diagnostics and export available while a request is running.
    private void SetBusy(bool busy)
    {
        _busy = busy;
        Projects.IsEnabled = Add.IsEnabled = Refresh.IsEnabled = Reconnect.IsEnabled =
            ReviewNotice.IsEnabled = !busy;
        UpdateSelection();
    }

    // Run serializes foreground requests. Only follow a change made by that request,
    // never a tab switch or a history entry opened by the user while it was awaiting.
    private ViewIdentity _operationView;
    private ViewIdentity CaptureView() => new(Current?.Id, Review.Plan?.RunId, Review.DisplayVersion, Review.SelectionFingerprint);
    private bool IsCurrent(ViewIdentity view) =>
        !_exit && view.Matches(Current?.Id, Review.Plan, Review.DisplayVersion, Review.SelectionFingerprint);
    private ViewIdentity FollowView() => _operationView = CaptureView();
    private bool OperationCurrent => IsCurrent(_operationView);

    private async Task Run(Func<Task> action, string progress)
    {
        if (_busy || _exit) return;
        FollowView();
        SetBusy(true);
        Note(progress);
        try { await action(); }
        catch (Exception ex)
        {
            if (ex is EngineIdentityException)
            {
                RecordDiagnostic(ex.Message);
                SetConnection(null);
                if (OperationCurrent) Note(ex.Message, true);
                return;
            }
            if (!OperationCurrent) return;
            RecordDiagnostic(ex.Message);
            if (ex is HttpRequestException { StatusCode: null })
            {
                SetConnection(null);
                Note("无法连接本地服务，请点击「重新连接」。", true);
            }
            else Note(ex is OperationCanceledException ? "等待时间过长，请先查看同步记录，再决定是否重试。"
                : Display.FriendlyError(ex.Message), true);
        }
        finally
        {
            // A modal editor or a stale review can consume the original exception.
            if (_connected && _api.RequiresReconnect) SetConnection(null);
            SetBusy(false);
        }
    }

    private void SetConnection(HealthInfo? health)
    {
        if (_connectedService != null && (health == null || !EngineIdentity.SameInstance(_connectedService, health)))
        {
            _poller.Reconnect();
            _reviewHistory = new();
            _notice = null;
            ReviewNotice.Visibility = Visibility.Collapsed;
        }
        if (!_connected && health != null) _connectedAt = DateTimeOffset.UtcNow;
        _connectedService = health;
        _connected = health != null;
        Connection.Text = _connected ? "服务正常" : _api.RequiresReconnect ? "服务实例已变更，请重新连接" : "未连接";
        Light.Fill = (Brush)FindResource(_connected ? "Accent" : "Danger");
        WatchStatus.Text = _connected ? $"自动监控 {health!.ActiveWatchers.Length} / {Projects.Items.Count} 个工程" : "无法查看监控状态";
        _diagnosticSummary = $"服务地址    {_options.Address}    ·    {Connection.Text}" +
            "\n" + Display.VersionSummary(ReleaseVersion, health) + "\n" +
            _options.DescribePaths(health, _engineRoot);
        RefreshDiagnostics();
        ProjectCount.Text = _connected ? $"共 {Projects.Items.Count} 个工程，{health!.ActiveWatchers.Length} 个正在监控" : "尚未连接本地服务";
        EmptyTitle.Text = _connected ? "还没有添加工程" : "本地服务未连接";
        EmptyHint.Text = _connected ? "点击「添加工程」，选择 PLC 和触摸屏工程。" : "请点击「重新连接」。";
        NoProjects.Visibility = Projects.Items.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        Add.ToolTip = _connected ? "选择要同步的 PLC 和触摸屏工程" : "可以先填写工程设置，连接本地服务后才能保存。";
        UpdateSelection();
    }

    private void UpdateSelection()
    {
        var row = Current;
        bool valid = row != null && _connected && !_busy;
        bool writable = valid && ExecutionBadge.CanWrite(row!.Binding);
        ExportNames.IsEnabled = ImportNames.IsEnabled = Edit.IsEnabled = Remove.IsEnabled = RefreshHistory.IsEnabled = valid;
        Watch.IsEnabled = Scan.IsEnabled = valid;
        ScanAndSync.IsEnabled = Adopt.IsEnabled = writable;
        // The panel checks execution capability against its own plan and the current binding.
        Review.CanSubmit = valid;
        Restore.IsEnabled = valid && Backups.SelectedItem is SnapshotRow snapshot && snapshot.Backup.BindingId == row!.Id;
        Watch.Content = row?.Watching == true ? "停止自动监控" : "开启自动监控";
        CurrentPolicy.Text = row?.Policy ?? "";
        PolicyBadge.Visibility = row == null ? Visibility.Collapsed : Visibility.Visible;
        PolicyHint.Text = row?.Binding.SyncPolicy switch
        {
            "option_a" => "画面和脚本未用到的变量自动同步，其余请手动确认。",
            "option_b" => "请在「变量对比」里勾选要同步的变量。",
            _ => "请选择工程，或点击「添加工程」。"
        };
        if (valid && !writable) PolicyHint.Text = "只能对比变量和导出表格，暂不支持写入。";
        SelectedTitle.Text = row == null ? "未选择工程" : $"{row.Binding.Name}    /    {row.Plc}   →   {row.Binding.HmiDevice}";
        Scope.Text = row?.Binding.Name ?? "本地服务";
        TopMode.Content = _connected ? row?.Badge : null;
        TopMode.Visibility = TopMode.Content == null ? Visibility.Collapsed : Visibility.Visible;
    }

    private void ClearData()
    {
        Review.Present(null);
        Runs.ItemsSource = null;
        Backups.ItemsSource = null;
        RunTitle.Text = "同步记录";
        BackupTitle.Text = "自动备份";
        OpenRun.IsEnabled = Restore.IsEnabled = false;
    }

    private void ProjectChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_initializing) return;
        ClearData();
        UpdateSelection();
    }

    private async void ChangeTab(object sender, SelectionChangedEventArgs e)
    {
        // With no project yet, changing tabs must not discard the initial connection.
        if (_initializing || e.OriginalSource != Pages || Current is not { } row) return;
        if (_busy && OperationCurrent)
            Note("已切换页面，请在同步记录中核对结果。");
        Review.PageChanged();
        if (!_connected || _busy) return;
        if (Pages.SelectedIndex == 2 || Pages.SelectedIndex == 1 &&
            (Review.Plan == null || _notice?.Binding == row.Id))
            await Run(async () =>
            {
                if (!await LoadHistory(row, Pages.SelectedIndex == 1)) return;
                Note(Pages.SelectedIndex == 1 && Review.Plan == null ? "暂时没有需要确认的变量。" : "已读取最新记录。");
            }, "正在读取同步记录…");
    }

    private async Task<HealthInfo> CheckHealth(CancellationToken token)
    {
        if (_api.RequiresReconnect && !_connecting) throw EngineIdentityException.Changed();
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(15));
        try { return await _api.HealthAsync(timeout.Token); }
        catch when (!token.IsCancellationRequested)
        {
            try
            {
                await Dispatcher.InvokeAsync(() =>
                {
                    if (!_exit && !token.IsCancellationRequested) SetConnection(null);
                });
            }
            catch (OperationCanceledException) when (_exit || Dispatcher.HasShutdownStarted) { }
            throw;
        }
    }

    private async Task<bool> RefreshBindings(string? selectedId = null, HealthInfo? health = null)
    {
        if (!OperationCurrent) return false;
        selectedId ??= Current?.Id;
        health ??= await CheckHealth(Token);
        if (!OperationCurrent) return false;
        var rows = (await _api.GetBindingsWithCapabilitiesAsync(Token)).Select(b =>
            new BindingRow(b, health.ActiveWatchers.Contains(b.BindingId))).ToArray();
        if (!OperationCurrent) return false;
        Projects.ItemsSource = rows;
        Projects.SelectedItem = rows.FirstOrDefault(r => r.Id == selectedId) ?? rows.FirstOrDefault();
        FollowView();
        SetConnection(health);
        return Current == null || Pages.SelectedIndex == 0 || await LoadHistory(Current, true);
    }

    private async Task LoadSource()
    {
        Pages.SelectedIndex = 0;
        Projects.ItemsSource = null;
        ClearData();
        FollowView();
        SetConnection(null);
        ShowMessage(Activity, "暂无监控记录");
        await EnsureLocalServiceConnectedAsync(Token);
    }

    private async void Reload(object sender, RoutedEventArgs e) => await Run(async () =>
    {
        if (!await RefreshBindings()) return;
        Note("工程列表已刷新。");
    }, "正在刷新…");
}
