using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Windows;
using System.Windows.Controls;
using Microsoft.Win32;

namespace PlcMcgsSync.App;

public partial class BindingWindow : Window
{
    public BindingInfo Result { get; private set; }
    private readonly Dictionary<string, (string Path, string Cpu, PlatformOptions Options)> _sources = new();
    private readonly Dictionary<string, string> _targets = new();
    private ComboBoxItem? _legacyVendor;
    private string _plc = "";
    private string _hmi = "";
    private readonly IEngineApi? _api;
    private readonly EngineSession? _openingSession;
    private bool _saving;
    private bool _restoringSource;

    public BindingWindow(BindingInfo? original, IEngineApi? api = null)
    {
        InitializeComponent();
        _api = api;
        _openingSession = (api as EngineApiClient)?.CurrentSession;
        var area = SystemParameters.WorkArea;
        double height = Math.Max(1, area.Height - 24);
        double width = Math.Max(1, area.Width - 24);
        MinHeight = Math.Min(MinHeight, height);
        MinWidth = Math.Min(MinWidth, width);
        Height = Math.Min(Height, height);
        Width = Math.Min(Width, width);
        Title = original is null ? "＋ 添加工程" : "修改设置";
        Result = original == null ? new BindingInfo() : original with
        {
            PlcFilter = PlatformOptions.PublicFilter(original),
            HmiOptions = BindingOptions.PublicCopy(original.HmiOptions)
        };
        BindingName.Text = Result.Name;
        PlcPlatform.SelectedValue = Result.PlcPlatform;
        HmiPlatform.SelectedValue = Result.HmiPlatform;
        var mode = ExecutionBadge.NormalizeMode(Result.HmiMode) switch
        {
            "online_stu" or "online_pro" => "online",
            "offline_mcs" or "offline_mcp" => "offline",
            "auto" => "auto",
            var value => value
        };
        if (mode is not ("auto" or "online" or "offline"))
            HmiMode.Items.Add(new ComboBoxItem { Content = mode, Tag = mode });
        HmiMode.SelectedValue = mode;
        HmiDevice.Text = Result.HmiDevice;
        OptionA.IsChecked = Result.SyncPolicy == "option_a";
        OptionB.IsChecked = Result.SyncPolicy == "option_b";
        Direction.SelectedValue = Result.S7PlusDirectionPolicy;
        AutoWatch.IsChecked = Result.AutoWatchEnabled;
        _sources[Result.PlcPlatform] = (Result.PlcProjectPath, Result.PlcCpu, PlatformOptions.FromBinding(Result));
        _targets[Result.HmiPlatform] = Result.HmiProjectPath;
        UpdateSource();
        UpdateTarget();
        InitializeDrivers();
        InitializeCpuInspection();
        Closing += (_, e) => e.Cancel = _saving;
    }

    private void RefreshSourceHint()
    {
        SourceHint.Text = PlcPath.Text.Length == 0 && CurrentOptions().CanKeepEmptyPath(Result, _plc)
            ? "此工程通过 iFA 在线读取。查找 CPU 或保存设置时，工程路径可继续留空。"
            : PlatformOptions.PathHint(_plc, PlcPath.Text);
        bool offline = _plc == Result.PlcPlatform && PlatformOptions.HasRawRoot(Result);
        OfflineXml.Visibility = offline ? Visibility.Visible : Visibility.Collapsed;
        OfflineXml.Text = offline ? $"更换工程、CPU、读取方式或接口地址后将停用此离线文件夹　{Result.PlcFilter["raw_root"]}" : "";
        OfflineXml.ToolTip = offline ? OfflineXml.Text : null;
    }

    private void IfaSourceChanged(object sender, RoutedEventArgs e)
    {
        if (_restoringSource || _plc != PlatformOptions.Ifa) return;
        ResetCpuInspection();
        // Drop the draft's export even if the user toggles back before saving.
        if (Result.PlcPlatform == PlatformOptions.Ifa)
            Result = Result with { PlcFilter = PlatformOptions.PublicFilter(Result, dropRawRoot: true) };
        RefreshSourceHint();
    }

    private PlatformOptions CurrentOptions() =>
        new(GvlNames.Text, UseOpenApi.IsChecked == true, IfaAddress.Text,
            Vendor.SelectedItem is ComboBoxItem item && item.Content?.ToString() == Vendor.Text
                ? item.Tag?.ToString() ?? "" : Vendor.Text.Trim(), Prefixes.Text);

    private void UpdateSource()
    {
        // Restore per-platform drafts when users switch back before saving.
        if (_plc.Length != 0)
        {
            _sources[_plc] = (PlcPath.Text, PlcCpu.Text, CurrentOptions());
            ResetCpuInspection(sourceChanged: true);
        }
        _plc = PlcPlatform.SelectedValue as string ?? "";
        var (path, cpu, options) = _sources.GetValueOrDefault(_plc, ("", "", new PlatformOptions()));
        PlcPath.Text = path;
        GvlNames.Text = options.Gvls;
        _restoringSource = true;
        try
        {
            UseOpenApi.IsChecked = options.UseOpenApi;
            IfaAddress.Text = options.IfaAddress;
        }
        finally { _restoringSource = false; }
        if (_legacyVendor is not null) Vendor.Items.Remove(_legacyVendor);
        _legacyVendor = null;
        CodesysVendor.Visibility = _plc is PlatformOptions.Xml or PlatformOptions.Table
            ? Visibility.Visible : Visibility.Collapsed;
        Vendor.SelectedValue = options.Vendor;
        if (Vendor.SelectedIndex == -1)
        {
            // A pre-existing engine binding may use a model alias or several vendors.
            _legacyVendor = new ComboBoxItem { Content = PlatformOptions.VendorLabel(options.Vendor), Tag = options.Vendor };
            Vendor.Items.Add(_legacyVendor);
            Vendor.SelectedValue = options.Vendor;
        }
        Prefixes.Text = options.Prefixes;

        PlcCpu.Text = cpu;
        AllowHeadlessOpen.Visibility = _plc == PlatformOptions.Tia ? Visibility.Visible : Visibility.Collapsed;
        FolderButton.Visibility = _plc is PlatformOptions.Ifa or PlatformOptions.Xml ? Visibility.Visible : Visibility.Collapsed;
        FileFields.Visibility = _plc is PlatformOptions.Table or PlatformOptions.Xml
            ? Visibility.Visible : Visibility.Collapsed;
        SourceLabel.Text = _plc switch
        {
            PlatformOptions.Ifa => "工程或文件夹",
            PlatformOptions.Table => "变量表",
            PlatformOptions.Xml => "PLC 变量文件",
            _ => "PLC 工程"
        };
        RefreshSourceHint();
        ValidationError.Text = "";
    }

    private void UpdateTarget()
    {
        if (_hmi.Length != 0) _targets[_hmi] = HmiPath.Text;
        _hmi = HmiPlatform.SelectedValue as string ?? "";
        HmiPath.Text = _targets.GetValueOrDefault(_hmi, "");
        ValidationError.Text = "";
    }

    private void BrowsePlc(object sender, RoutedEventArgs e)
    {
        Browse(PlcPath, $"选择{SourceLabel.Text}", PlatformOptions.FileFilter(_plc));
    }

    private void BrowseFolder(object sender, RoutedEventArgs e)
    {
        var picker = new OpenFolderDialog { Title = "选择 PLC 工程文件夹" };
        if (picker.ShowDialog(this) != true) return;
        // Keep a terminal separator to distinguish dotted folder names from file extensions.
        PlcPath.Text = Path.EndsInDirectorySeparator(picker.FolderName)
            ? picker.FolderName : picker.FolderName + Path.DirectorySeparatorChar;
        if (string.IsNullOrWhiteSpace(BindingName.Text))
            BindingName.Text = Path.GetFileName(Path.TrimEndingDirectorySeparator(picker.FolderName));
    }

    private void BrowseHmi(object sender, RoutedEventArgs e)
    {
        Browse(HmiPath, $"选择{TargetLabel.Text}", PlatformOptions.FileFilter(_hmi));
    }

    private void Browse(TextBox target, string title, string filter)
    {
        var picker = new OpenFileDialog { Title = title, Filter = filter, CheckFileExists = true };
        if (picker.ShowDialog(this) != true) return;
        target.Text = picker.FileName;
        if (target == PlcPath && string.IsNullOrWhiteSpace(BindingName.Text))
            BindingName.Text = Path.GetFileNameWithoutExtension(picker.FileName);
    }

    private void Reject(Control field, string message)
    {
        ValidationError.Text = message;
        field.BringIntoView();
        field.Focus();
        if (field is TextBox input) input.SelectAll();
    }

    private async void SaveBinding(object sender, RoutedEventArgs e)
    {
        if (_saving || !SaveButton.IsEnabled || !Compatibility().Compatible) return;
        var draft = Result with
        {
            Name = BindingName.Text,
            PlcPlatform = _plc,
            PlcProjectPath = PlcPath.Text,
            PlcCpu = PlcCpu.Text,
            HmiPlatform = _hmi,
            HmiMode = Mode,
            HmiProjectPath = HmiPath.Text,
            HmiDevice = HmiDevice.Text,
            HmiDriver = SelectedDriver,
            SyncPolicy = OptionA.IsChecked == true ? "option_a" : OptionB.IsChecked == true ? "option_b" : "",
            S7PlusDirectionPolicy = Direction.SelectedValue as string ?? Result.S7PlusDirectionPolicy,
            AutoWatchEnabled = AutoWatch.IsChecked == true
        };
        draft = DriverSelection.Target(Result, draft, SelectedDevice, _inspection is { DeviceCount: 0 });
        var issue = CurrentOptions().Prepare(Result, draft, out var saved);
        if (issue is not null)
        {
            Reject(issue.Field switch
            {
                nameof(BindingInfo.PlcPlatform) => PlcPlatform,
                nameof(BindingInfo.PlcProjectPath) => PlcPath,
                nameof(PlatformOptions.IfaAddress) => IfaAddress,
                nameof(BindingInfo.HmiPlatform) => HmiPlatform,
                nameof(BindingInfo.HmiDevice) => HmiDevice,
                nameof(BindingInfo.HmiDriver) => HmiDriver,
                nameof(BindingInfo.HmiProjectPath) => HmiPath,
                nameof(BindingInfo.SyncPolicy) => OptionA,
                nameof(BindingInfo.S7PlusDirectionPolicy) => Direction,
                _ => BindingName
            }, issue.Message);
            return;
        }
        // Keep the form and selected row available on a rejected save or lost connection.
        _saving = true;
        FormButtons.IsEnabled = FormFields.IsEnabled = false;
        SaveButton.ToolTip = "正在保存设置…";
        ValidationError.Text = "";
        try
        {
            using var request = new CancellationTokenSource(TimeSpan.FromSeconds(30));
            Result = _api switch
            {
                null => saved,
                EngineApiClient client => await client.SaveFromEditorAsync(saved, _openingSession!, request.Token),
                _ => await _api.SaveBindingAsync(saved, request.Token)
            };
        }
        catch (Exception ex)
        {
            (Owner as MainWindow)?.RecordDiagnostic(ex.Message);
            ValidationError.Text = ex switch
            {
                EngineIdentityException => ex.Message,
                System.Net.Http.HttpRequestException { StatusCode: null } => "本地服务已断开。设置仍在此窗口，重新连接后再保存。",
                OperationCanceledException => "保存超时，请刷新工程列表确认是否已保存。",
                _ => Display.FriendlyError(ex.Message)
            };
            return;
        }
        finally
        {
            _saving = false;
            FormButtons.IsEnabled = FormFields.IsEnabled = true;
            SaveButton.ToolTip = null;
        }
        DialogResult = true;
    }
}
