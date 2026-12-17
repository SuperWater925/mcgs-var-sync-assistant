using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Threading;
using System.Windows;
using System.Windows.Media;

namespace PlcMcgsSync.App;

public partial class BindingWindow
{
    private sealed record DeviceChoice(HmiDeviceInfo Device, string Description, string State,
        string Color, string Detail);

    private CancellationTokenSource? _catalogRequest, _inspectionRequest;
    private DriverCompatibility? _engineCheck;
    private DriverSpec[]? _drivers;
    private string? _catalogError;
    private HmiInspection? _inspection;
    private string? _inspectionPlc;
    private bool _updating;
    private string SelectedDriver => HmiDriver.SelectedValue as string ?? "unknown";
    private HmiDeviceInfo? SelectedDevice => (Devices.SelectedItem as DeviceChoice)?.Device;
    private string Mode => ExecutionBadge.ForPlatform(HmiMode.SelectedValue as string, _hmi);

    private void InitializeDrivers()
    {
        SetDriverChoices(Result.HmiDriver);
        InspectButton.IsEnabled = _api != null;
        UpdateManualHint();
        PlcPlatform.SelectionChanged += (_, _) =>
        {
            UpdateSource();
            if (_inspection != null) ShowDevices(SelectedDevice);
            RefreshCompatibility();
        };
        HmiPlatform.SelectionChanged += (_, _) =>
        {
            UpdateTarget();
            ResetInspection();
            RefreshCompatibility();
        };
        HmiMode.SelectionChanged += (_, _) =>
        {
            if (_inspection != null) ShowDevices(SelectedDevice);
            RefreshCompatibility();
        };
        HmiPath.TextChanged += (_, _) =>
        {
            if (_inspectionRequest == null && EngineApiClient.SamePath(
                _inspection?.HmiProjectPath ?? Result.HmiProjectPath, HmiPath.Text)) return;
            ResetInspection();
        };
        HmiDevice.TextChanged += (_, _) => UpdateManualHint();
        HmiDriver.SelectionChanged += (_, _) =>
        {
            if (_updating) return;
            UpdateManualHint();
            RefreshCompatibility();
        };
        Devices.SelectionChanged += (_, _) =>
        {
            if (_updating || SelectedDevice is not { } device) return;
            HmiDevice.Text = device.DeviceName;
            SetDriverChoices(device.DriverId);
            ShowSelection();
            RefreshCompatibility();
        };
        Closed += (_, _) =>
        {
            CancelRequest(ref _catalogRequest);
            CancelRequest(ref _inspectionRequest);
        };
        RefreshCompatibility();
    }

    private static void CancelRequest(ref CancellationTokenSource? current)
    {
        var previous = current;
        current = null;
        previous?.Cancel();
    }

    private void SetDriverChoices(string driver, DriverSpec[]? catalog = null)
    {
        _drivers = catalog ?? _drivers;
        var choices = new Dictionary<string, string> { ["auto"] = "自动匹配" };
        foreach (var spec in _drivers ?? DriverCatalog.List(_hmi))
            if (spec.DriverId != "auto")
                choices[spec.DriverId] = $"{Display.Friendly(spec.DisplayName ?? spec.DriverId)}   ·   {DriverCatalog.Addressing(spec.AddressingMode)}";
        if (!choices.ContainsKey(driver)) choices[driver] = DriverCatalog.Label(driver);
        _updating = true;
        if (HmiDriver.ItemsSource is not Dictionary<string, string> existing || !existing.SequenceEqual(choices))
            HmiDriver.ItemsSource = choices;
        HmiDriver.SelectedValue = driver;
        _updating = false;
    }

    private DriverCompatibility Compatibility() =>
        DriverSelection.Evaluate(_plc, _hmi, SelectedDriver, Mode, _engineCheck, SelectedDevice);

    private async void RefreshCompatibility()
    {
        CancelRequest(ref _catalogRequest);
        ValidationError.Text = "";
        _engineCheck = null;
        _catalogError = null;
        CatalogSource.Text = "内置驱动表";
        if (HmiMode.SelectedItem == null)
        {
            _catalogError = "请重新选择写入方式。";
            ShowCompatibility();
            return;
        }
        if (_api == null) { ShowCompatibility(); return; }
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        _catalogRequest = request;
        CatalogSource.Text = "正在核对…";
        ShowCompatibility();
        try
        {
            var catalog = await _api.GetDriversAsync(_plc, _hmi, SelectedDriver, Mode, request.Token);
            if (_catalogRequest != request) return;
            _engineCheck = DriverSelection.FromCatalog(catalog, SelectedDriver);
            CatalogSource.Text = catalog.IsFallback ? "内置驱动表 · 服务版本较旧" : "本地服务驱动表";
            SetDriverChoices(SelectedDriver, catalog.Drivers);
        }
        catch (Exception ex)
        {
            if (_catalogRequest != request) return;
            (Owner as MainWindow)?.RecordDiagnostic(ex.Message);
            if (ex is HttpRequestException { StatusCode: null } or OperationCanceledException)
                CatalogSource.Text = "内置驱动表 · 服务未连接";
            else
                _catalogError = Display.FriendlyError(ex.Message);
        }
        finally
        {
            if (_catalogRequest == request)
            {
                _catalogRequest = null;
                ShowCompatibility();
            }
        }
    }

    private void ShowCompatibility()
    {
        var result = Compatibility();
        IfaFields.Visibility = _plc == PlatformOptions.Ifa ? Visibility.Visible : Visibility.Collapsed;
        Direction.Visibility = DirectionLabel.Visibility =
            (_drivers?.FirstOrDefault(d => d.DriverId == result.ResolvedDriver)?.SupportsS7PlusDirectionPolicy
                ?? result.ResolvedDriver == "siemens_s7plus") ? Visibility.Visible : Visibility.Collapsed;
        bool readOnly = result.Compatible && !result.RealWriteSupported;
        ModeHint.Text = readOnly ? "更改写入方式也不会修改触摸屏工程。"
            : HmiMode.SelectedValue switch
            {
                "auto" => "触摸屏工程已打开时在线同步并编译检查。未打开时先备份，再离线写入。",
                "online" => "请先用 MCGS 打开触摸屏工程。在线同步后，编译检查无错误才保存。",
                "offline" => "请先关闭触摸屏工程。写入前会自动备份，工程被占用时不会写入。写入后请打开组态软件编译检查。",
                _ => "写入方式由服务提供，请核对当前工程和设备。"
            };
        PolicyHint.Text = readOnly ? "当前只能查看对比结果，两种方式都不会写入工程。"
            : "自动同步时，画面或脚本用到的变量仍需手动勾选。手动确认时，所有变更都要先勾选。";
        var (title, ink, fill) = (_catalogError != null || !result.Compatible, readOnly) switch
        {
            (true, _) when !result.Compatible => ("暂时无法保存", "#A72532", "#FDE8EC"),
            (true, _) => ("驱动信息未核实，保存时由服务检查", "#874500", "#FFF1D3"),
            (_, true) => ("仅查看对比（暂不支持写入）", "#874500", "#FFF1D3"),
            _ => ("支持同步到触摸屏工程", "#086444", "#E3F6EE")
        };
        CompatibilityStrip.Background = (Brush)new BrushConverter().ConvertFromString(fill)!;
        CompatibilityTitle.Foreground = CompatibilityHint.Foreground = (Brush)new BrushConverter().ConvertFromString(ink)!;
        CompatibilityTitle.Text = SelectedDriver == "auto" && _catalogError == null
            ? $"{title}  ·  推荐 {DriverCatalog.Label(result.RecommendedDriver)}" : title;
        CompatibilityHint.Text = Display.Friendly(_catalogError ?? result.Reason);
        SaveButton.IsEnabled = _cpuRequest == null && _inspectionRequest == null && _catalogRequest == null && HmiMode.SelectedItem != null
            && result.Compatible && (_inspection is null or { DeviceCount: 0 } || SelectedDevice != null);
        // Keep the reason visible in the fixed footer when the relevant fields have scrolled off screen.
        SaveButton.ToolTip = SaveButton.IsEnabled ? null
            : _cpuRequest != null ? "正在查找 CPU…"
            : _inspectionRequest != null ? "正在查找设备…"
            : _catalogRequest != null ? "正在检查通信驱动…"
            : _catalogError != null || !result.Compatible ? "请核对触摸屏工程的通信驱动和写入方式。"
            : "请选择触摸屏工程中的设备。";
    }

    private void DeviceNote(string message, bool warning = false)
    {
        DeviceHint.Visibility = message.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        DeviceHint.Foreground = (Brush)FindResource(warning ? "Danger" : "Muted");
        DeviceHint.Text = message;
        DeviceHint.ToolTip = message;
    }

    private void UpdateManualHint()
    {
        if (_inspection != null || _inspectionRequest != null ||
            DriverSelection.Row(Result) is not { Length: > 0 } row ||
            !EngineApiClient.SamePath(Result.HmiProjectPath, HmiPath.Text)) return;
        DeviceNote(HmiDevice.Text.Trim() == Result.HmiDevice && SelectedDriver == Result.HmiDriver
            ? $"当前设备为第 {row} 行的“{Result.HmiDevice}”。可点“查找设备”核对驱动。"
            : $"设备名称或驱动已更改。保存后不再使用第 {row} 行，可点“查找设备”重新选择。");
    }

    private void ResetInspection()
    {
        CancelRequest(ref _inspectionRequest);
        if (_inspection is { DeviceCount: > 0 } || DriverSelection.Row(Result) != null && Result.HmiDevice == HmiDevice.Text)
            HmiDevice.Clear();
        _inspection = null;
        _inspectionPlc = null;
        Devices.ItemsSource = null;
        Devices.Visibility = DeviceLabel.Visibility = Visibility.Collapsed;
        HmiDevice.IsReadOnly = false;
        InspectButton.IsEnabled = _api != null;
        DeviceNote("");
        UpdateManualHint();
        ShowCompatibility();
    }

    private async void InspectDevices(object sender, RoutedEventArgs e)
    {
        if (_api == null || _inspectionRequest != null) return;
        var path = HmiPath.Text.Trim().Trim('"');
        var ext = _hmi == "mcgs_pro" ? ".MCP" : ".MCS";
        if (!PlatformOptions.IsFullPath(path))
        {
            Reject(HmiPath, $"请先选择 {ext} 工程文件。");
            return;
        }
        ValidationError.Text = "";
        // A failed second probe must not leave a formerly selected row available to submit.
        var previous = SelectedDevice;
        var previousName = HmiDevice.Text;
        if (_inspection != null) ResetInspection();
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(180));
        _inspectionRequest = request;
        var plc = _plc;
        InspectButton.IsEnabled = false;
        DeviceNote("正在从触摸屏工程中读取设备和通信驱动…");
        ShowCompatibility();
        try
        {
            var found = await _api.InspectHmiDevicesAsync(path, _hmi, plc, request.Token);
            if (_inspectionRequest != request) return;
            if (found.IsFallback)
            {
                DeviceNote("本地服务暂不支持查找设备。请手动核对设备名称和驱动，内置驱动表只能检查软件是否匹配。", true);
                return;
            }
            _inspection = found;
            _inspectionPlc = plc;
            if (previous == null && previousName == Result.HmiDevice)
                previous = DriverSelection.SavedDevice(Result, found);
            ShowDevices(previous);
            if (SelectedDevice is { } selected)
            {
                HmiDevice.Text = selected.DeviceName;
                SetDriverChoices(selected.DriverId);
                RefreshCompatibility();
            }
            else if (found.DeviceCount == 0) HmiDevice.Text = previousName;
        }
        catch (Exception ex)
        {
            if (_inspectionRequest != request) return;
            (Owner as MainWindow)?.RecordDiagnostic(ex.Message);
            DeviceNote(ex is OperationCanceledException ? "查找设备超时，请重试。"
                : ex is HttpRequestException { StatusCode: null } ? "本地服务未连接，请手动填写设备名称并核对驱动。"
                : Display.FriendlyError(ex.Message), true);
        }
        finally
        {
            if (_inspectionRequest == request)
            {
                _inspectionRequest = null;
                InspectButton.IsEnabled = true;
                ShowCompatibility();
            }
        }
    }

    private void ShowDevices(HmiDeviceInfo? previous)
    {
        if (_inspection == null) return;
        // Module and device identity belong to the HMI. Compatibility belongs to the queried PLC only.
        var choices = _inspection.Devices.Select(item =>
        {
            var device = _inspectionPlc == _plc ? item : item with
                { Compatible = null, CompatibilitySeverity = null, CompatibilityReason = null };
            var check = DriverSelection.Evaluate(_plc, _hmi, device.DriverId, Mode, device: device);
            var (state, color) = (check.Compatible, check.RealWriteSupported) switch
            {
                (true, true) => ("✓ 支持同步", "#086444"), (true, false) => ("仅查看对比（暂不支持写入）", "#874500"), _ => ("× 不匹配", "#A72532")
            };
            return new DeviceChoice(device,
                $"第 {device.DeviceRow} 行   ·   {device.Location}   ·   {Display.Friendly(device.DriverDisplayName)}   ·   {DriverCatalog.Addressing(device.AddressingMode)}",
                state, color, $"{device.ChannelCount} 个通道\n{Display.Friendly(check.Reason)}");
        }).ToArray();
        _updating = true;
        Devices.ItemsSource = choices;
        Devices.SelectedItem = choices.FirstOrDefault(x => DriverSelection.SameDevice(x.Device, previous));
        _updating = false;
        Devices.Visibility = DeviceLabel.Visibility = choices.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        HmiDevice.IsReadOnly = choices.Length > 0;
        if (choices.Length > 0 && SelectedDevice == null) HmiDevice.Clear();
        ShowSelection();
    }

    private void ShowSelection()
    {
        if (_inspection == null) return;
        bool empty = _inspection.DeviceCount == 0;
        var summary = SelectedDevice is { } device
            ? $"第 {device.DeviceRow} 行   ·   {device.ChannelCount} 个通道"
            : empty ? "没有找到设备，可手动填写名称，留空时自动匹配唯一设备。"
            : $"找到 {_inspection.DeviceCount} 台设备。选中后会自动填入设备名称、驱动和行号。";
        DeviceNote(_inspection.CatalogDescription + Environment.NewLine + summary, warning: empty);
    }
}
