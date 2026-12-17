using System;
using System.Net.Http;
using System.Threading;
using System.Windows;
using System.Windows.Media;

namespace PlcMcgsSync.App;

public partial class BindingWindow
{
    private CancellationTokenSource? _cpuRequest;
    private bool _cpuFilled;

    private void InitializeCpuInspection()
    {
        InspectCpuButton.IsEnabled = _api != null;
        PlcPath.TextChanged += (_, _) =>
        {
            ResetCpuInspection(sourceChanged: true);
            SourceHint.Text = PlatformOptions.PathHint(_plc, PlcPath.Text);
        };
        IfaAddress.TextChanged += (_, _) => ResetCpuInspection();
        IfaTool.TextChanged += (_, _) => ResetCpuInspection();
        UseOpenApi.Checked += (_, _) => ResetCpuInspection();
        UseOpenApi.Unchecked += (_, _) => ResetCpuInspection();
        GvlNames.TextChanged += (_, _) => ResetCpuInspection();
        Prefixes.TextChanged += (_, _) => ResetCpuInspection();
        Vendor.AddHandler(System.Windows.Controls.TextBox.TextChangedEvent,
            new System.Windows.Controls.TextChangedEventHandler((_, _) => ResetCpuInspection()));
        Closed += (_, _) => CancelRequest(ref _cpuRequest);

        PlcCpu.TextChanged += (_, _) =>
        {
            if (_cpuRequest != null || CpuChoices.SelectedItem is PlcCpuInfo cpu && cpu.Name == PlcCpu.Text) return;
            _cpuFilled = false;
            CpuChoices.SelectedIndex = -1;
            if (CpuChoices.Items.Count > 1) PromptForCpu();
            else CpuNote("");
        };
        CpuChoices.SelectionChanged += (_, _) =>
        {
            if (CpuChoices.SelectedItem is PlcCpuInfo cpu) FillCpu(cpu, unique: false);
        };
    }

    private void CpuNote(string text, string color = "Muted")
    {
        CpuStatus.Text = text;
        CpuStatus.Visibility = text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        CpuStatus.Foreground = (Brush)FindResource(color);
    }

    private void PromptForCpu() =>
        CpuNote($"找到 {CpuChoices.Items.Count} 台 CPU，请选择一台。");

    private void FillCpu(PlcCpuInfo cpu, bool unique)
    {
        PlcCpu.Text = cpu.Name;
        _cpuFilled = true;
        string action = unique ? "已自动选择 CPU" : "已选择 CPU";
        CpuNote($"✓ {action}  {cpu.Name}（{cpu.Description}）", "Accent");
    }

    private void UpdateCpuControls()
    {
        InspectCpuButton.IsEnabled = _api != null && _cpuRequest == null;
        AllowHeadlessOpen.IsEnabled = _cpuRequest == null;
        PlcCpu.IsReadOnly = _cpuRequest != null;
        ShowCompatibility();
    }

    private void ClearCpuChoices()
    {
        CpuChoices.ItemsSource = null;
        CpuChoices.Visibility = Visibility.Collapsed;
        CpuNotice.Text = "";
        CpuNotice.Visibility = Visibility.Collapsed;
    }

    private void ResetCpuInspection(bool sourceChanged = false)
    {
        if (_cpuRequest != null)
        {
            CancelRequest(ref _cpuRequest);
            UpdateCpuControls();
        }
        ClearCpuChoices();
        if (sourceChanged) AllowHeadlessOpen.IsChecked = false;
        if (sourceChanged)
        {
            PlcCpu.Clear();
            _cpuFilled = false;
        }
        CpuNote("");
    }

    private async void InspectCpus(object sender, RoutedEventArgs e)
    {
        if (_api == null || _cpuRequest != null || _saving) return;
        ClearCpuChoices();
        var issue = CurrentOptions().PrepareCpuInspection(Result, _plc, PlcPath.Text, out var source);
        if (issue != null)
        {
            CpuNote(issue.Message, "Danger");
            if (issue.Field == nameof(PlatformOptions.IfaAddress)) IfaAddress.Focus();
            else PlcPath.Focus();
            return;
        }

        bool headless = _plc == PlatformOptions.Tia && AllowHeadlessOpen.IsChecked == true;
        using var request = new CancellationTokenSource(TimeSpan.FromSeconds(headless ? 240 : 120));
        _cpuRequest = request;
        UpdateCpuControls();
        CpuNote(headless ? "正在后台打开博图工程并查找 CPU，约需 20 至 60 秒…" : "正在查找 CPU…");
        try
        {
            var result = await _api.InspectPlcCpusAsync(source.PlcPlatform, source.PlcProjectPath,
                headless, source.PlcFilter, request.Token);
            // Changing the project or filters can supersede a response already waiting on the UI thread.
            if (_cpuRequest != request) return;
            if (!result.Ok || result.Cpus.Length == 0)
            {
                CpuNote(string.IsNullOrWhiteSpace(result.Note) ? "未找到 CPU，请核对工程路径和筛选条件。" : Display.Friendly(result.Note),
                    "Danger");
                return;
            }
            if (!string.IsNullOrWhiteSpace(result.Note))
            {
                CpuNotice.Text = Display.Friendly(result.Note);
                CpuNotice.Visibility = Visibility.Visible;
            }
            var initial = result.InitialSelection(PlcCpu.Text);
            if (result.Cpus.Length == 1 && initial != null)
            {
                FillCpu(initial, unique: true);
                return;
            }

            CpuChoices.ItemsSource = result.Cpus;
            CpuChoices.Visibility = Visibility.Visible;
            if (initial != null) CpuChoices.SelectedItem = initial;
            else
            {
                if (_cpuFilled) PlcCpu.Clear();
                _cpuFilled = false;
                PromptForCpu();
            }
        }
        catch (Exception ex)
        {
            if (_cpuRequest != request) return;
            (Owner as MainWindow)?.RecordDiagnostic(ex.Message);
            CpuNote(ex switch
            {
                OperationCanceledException => "查找 CPU 超时，请检查工程后重试。",
                HttpRequestException { StatusCode: null } => "本地服务未连接，请手动填写 CPU 名称。",
                _ => Display.FriendlyError(ex.Message)
            }, "Danger");
        }
        finally
        {
            if (_cpuRequest == request)
            {
                _cpuRequest = null;
                UpdateCpuControls();
            }
        }
    }
}
