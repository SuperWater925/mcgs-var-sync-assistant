using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading.Tasks;
using Microsoft.Win32;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media;

namespace PlcMcgsSync.App;

public partial class DiffPanel : UserControl
{
    private ReviewSelection _selection = new([]);
    internal ReviewRow[] Rows { get; private set; } = [];
    internal SyncPlan? Plan { get; private set; }
    internal event Action<ApplyRequest>? Requested;
    private bool _batch = true;
    private bool _canSubmit = true;
    internal bool CanSubmit
    {
        get => _canSubmit;
        set
        {
            if (_canSubmit == value) return;
            _canSubmit = value;
            CountsChanged();
        }
    }

    public DiffPanel()
    {
        InitializeComponent();
        // Leave room for the toolbar, column headers, a full row and the footer,
        // even at 960 x 580 with connection diagnostics expanded.
        SizeChanged += (_, args) => ReferenceScroll.MaxHeight = Math.Clamp(args.NewSize.Height - 264, 23, 78);
        Present(null);
    }

    internal static bool ReadOnlyComparison(SyncPlan plan, BindingInfo? context) =>
        (context != null && !ExecutionBadge.CanWrite(context, plan)) || ExecutionBadge.IsReadOnly(plan);

    internal void Present(SyncPlan? plan, string name = "", bool canApply = true, BindingInfo? context = null)
    {
        if (plan != null) plan = ReviewRow.ForDevice(plan, context?.HmiDevice, DriverSelection.PathOf(context));
        bool readOnly = plan != null && ReadOnlyComparison(plan, context);
        bool changed = canApply && !readOnly && plan != null && context != null &&
            !ExecutionBadge.AcceptsMode(context, plan);
        Plan = readOnly && plan != null ? plan with { RealWriteSupported = false } : plan;
        Export.IsEnabled = plan != null;
        PlanMode.Content = plan == null ? null : ExecutionBadge.From(plan, canApply ? context : null);
        PlanMode.Visibility = plan == null ? Visibility.Collapsed : Visibility.Visible;
        ReferencePanel.Visibility = Visibility.Collapsed;
        DetailToggle.IsChecked = false;
        _batch = true;
        var mode = ExecutionBadge.ModeOf(plan);
        if (canApply && mode is null or "auto") mode = context?.HmiMode ?? mode;
        bool writable = canApply && !readOnly && !changed;
        Rows = (plan?.Items ?? []).Select(x => new ReviewRow(x, writable, plan?.Policy == "option_b", mode)).ToArray();
        foreach (var row in Rows) row.PropertyChanged += (_, change) =>
        {
            if (!_batch && change.PropertyName == nameof(ReviewRow.Selected)) CountsChanged();
        };
        _selection = new ReviewSelection(Rows);
        var heading = string.IsNullOrWhiteSpace(name) ? "对比结果" : name;
        TitleText.Text = plan == null ? "对比结果" : Display.SingleLine($"{heading}    ·    {Rows.Length} 项变更");
        Info.Text = plan == null ? "等待对比" : Display.SingleLine(Display.Time(plan.GeneratedAt));
        Info.ToolTip = plan?.RunId;
        Receipt.ClearValue(ToolTipProperty);
        Receipt.Text = readOnly ? "仅查看对比（暂不支持写入），可导出对比结果。"
            : !canApply ? "这条同步记录仅供查看。"
            : changed ? "写入方式已变化，请刷新工程列表后重新对比。"
            : Rows.Any(r => r.NamingConflict) ? "部分变量名重复或不符合要求，请选中对应行查看原因。"
            : "点击复选框或按空格键选择变量。保留隐藏行的勾选，仅提交当前可见项。";
        Receipt.Foreground = (Brush)FindResource("Muted");
        ActionFilter.ItemsSource = new[] { new KeyValuePair<string, string>("", "全部修改内容") }
            .Concat(Rows.DistinctBy(x => x.Item.Action).Select(x => new KeyValuePair<string, string>(x.Item.Action, x.ShortAction)));
        Tier.SelectedIndex = ActionFilter.SelectedIndex = 0;
        _batch = false;
        FilterChanged(this, null);
    }

    private void FilterChanged(object sender, SelectionChangedEventArgs? e)
    {
        if (_batch) return;
        ChangeSelection(() =>
        {
            _selection.Filter(ActionFilter.SelectedValue as string, Tier.SelectedIndex);
            ItemsGrid.ItemsSource = _selection.Visible;
        });
    }

    private void ChangeSelection(Action change)
    {
        _batch = true;
        try { change(); }
        finally { _batch = false; }
        CountsChanged();
    }

    private void CountsChanged()
    {
        var counts = _selection.Count();
        int visible = _selection.Visible.Length;
        HeaderCheck.IsChecked = counts.HeaderState;
        HeaderCheck.IsEnabled = PickAll.IsEnabled = CanSubmit && counts.Eligible > 0;
        PickSafe.IsEnabled = CanSubmit && counts.Safe > 0;
        ClearSelection.IsEnabled = counts.Selected > 0;
        DryButton.IsEnabled = ApplyButton.IsEnabled = CanSubmit && counts.Selected > 0;
        Counts.Text = $"已选 {counts.Selected} / {visible} 项" +
            (counts.Blocked == 0 ? "" : $"    ·    已拦截 {counts.Blocked} 项");
        int hidden = _selection.HiddenSelected;
        if (hidden > 0) Counts.Text += $"    ·    另有 {hidden} 项已隐藏，本次不提交";
        ForceWarning.Visibility = counts.Forced > 0 ? Visibility.Visible : Visibility.Collapsed;
        ForceWarning.Text = $"画面或脚本用到其中 {counts.Forced} 项，将强制同步";
        Empty.Text = Plan == null ? "选择工程，点击「仅对比查看」了解变量变化。"
            : Rows.Length == 0 ? "本次对比没有需要同步的变量。" : "没有符合筛选条件的变量。";
        Empty.Visibility = visible == 0 ? Visibility.Visible : Visibility.Collapsed;
    }

    private void ToggleAllVisible(object sender, RoutedEventArgs e) => ChangeSelection(_selection.ToggleAll);
    private void SelectAllVisible(object sender, RoutedEventArgs e) => ChangeSelection(() => _selection.Choose(PickMode.All));
    private void SelectSafe(object sender, RoutedEventArgs e) => ChangeSelection(() => _selection.Choose(PickMode.SafeOnly));
    private void ClearChecked(object sender, RoutedEventArgs e) => ChangeSelection(() => _selection.Choose(PickMode.Clear));

    private void GridKeyDown(object sender, KeyEventArgs e)
    {
        // A focused check box or rename selector handles its own Space press.
        if (e.Key != Key.Space || Keyboard.Modifiers != ModifierKeys.None ||
            Keyboard.FocusedElement is CheckBox or ComboBox or ComboBoxItem ||
            ItemsGrid.SelectedItem is not ReviewRow row) return;
        e.Handled = true;
        if (!e.IsRepeat && CanSubmit) _selection.Toggle(row);
    }

    private void PickCellPressed(object sender, MouseButtonEventArgs e)
    {
        if (sender is not DataGridCell { DataContext: ReviewRow row } cell || !row.Available) return;
        // Let the native CheckBox handle its own mouse capture. Cover any remaining
        // cell surface when a theme introduces an inset around its presenter.
        for (var node = e.OriginalSource as Visual; node != null && node != cell;
             node = VisualTreeHelper.GetParent(node) as Visual)
            if (node is CheckBox) return;
        e.Handled = true;
        cell.Focus();
        ItemsGrid.SelectedItem = row;
        if (CanSubmit) _selection.Toggle(row);
    }

    private void Submit(object sender, RoutedEventArgs e)
    {
        if (!CanSubmit || Plan == null || !_selection.Visible.Any(row => row.Available && row.Selected)) return;
        Requested?.Invoke(ReviewRow.Request(Plan.RunId, _selection.Visible, sender == DryButton));
    }

    internal void ShowResult(ApplyResult result)
    {
        if (Plan != null && Plan.RunId != result.RunId) return;
        if (Plan != null && !ExecutionBadge.Preview(result.Status)) Plan = ExecutionBadge.WithEvidence(Plan, result);
        PlanMode.Content = ExecutionBadge.From(result);
        PlanMode.Visibility = Visibility.Visible;
    }

    private void SelectReference(object sender, SelectionChangedEventArgs e)
    {
        if (e.OriginalSource != ItemsGrid) return;
        ShowReference();
    }

    private void SelectCheckedRow(object sender, RoutedEventArgs e)
    {
        if (sender is CheckBox { DataContext: ReviewRow row }) ItemsGrid.SelectedItem = row;
    }

    private void ShowReference()
    {
        if (ItemsGrid.SelectedItem is not ReviewRow row)
        {
            ReferencePanel.Visibility = Visibility.Collapsed;
            ReferencePanel.DataContext = null;
            return;
        }
        ReferencePanel.DataContext = row;
        DetailSummary.Foreground = (Brush)FindResource(row.Blocked ? "Danger" : row.HasReferences ? "ReferenceInk" : "Muted");
        var lines = new List<string>();
        if (row.Blocked) lines.Add(row.BlockReason);
        if (row.HasReferences && row.Available) lines.Add(ReviewRow.ReferenceWarning(row.ReferenceCount));
        lines.AddRange(row.ReferenceLines);
        lines.Add($"PLC 变量    {row.Path}");
        lines.Add($"触摸屏变量名    {row.Item.HmiVarName}");
        if (row.Comment != "—") lines.Add($"注释    {row.Comment}");
        if (row.Item.BoundChannels != null)
            lines.AddRange(row.Item.BoundChannels.Select(channel => $"关联设备通道    {channel}"));
        ReferenceLines.Text = string.Join(Environment.NewLine, lines);
        ReferencePanel.Visibility = Visibility.Visible;
        ReferenceScroll.ScrollToHome();
    }

    private async void ExportReport(object sender, RoutedEventArgs e)
    {
        if (Plan is not { } snapshot) return;
        var picker = new SaveFileDialog
        {
            Title = "导出对比结果", FileName = $"变量对比结果_{DateTime.Now:yyyyMMdd_HHmmss}",
            Filter = "Excel 表格（CSV）|*.csv|对比报告（Markdown）|*.md|所有文件 (*.*)|*.*",
            AddExtension = true, OverwritePrompt = true, CheckPathExists = true
        };
        if (picker.ShowDialog(Window.GetWindow(this)) != true) return;
        var path = picker.FileName;
        var ext = Path.GetExtension(path).ToLowerInvariant();
        if (ext is not (".csv" or ".md"))
        {
            Report("请使用 .csv 或 .md 扩展名。", true);
            return;
        }
        Export.IsEnabled = false;
        var renameModes = Rows.Where(r => r.Rename).ToDictionary(r => r.Item.ItemId, r => r.RenameMode);
        try
        {
            await Task.Run(() =>
            {
                if (ext == ".csv") PlanReportExporter.ExportCsv(snapshot, path, renameModes);
                else PlanReportExporter.ExportMarkdown(snapshot, path, renameModes);
            });
            if (Plan == snapshot) Report($"已导出 {snapshot.Items.Length} 项变更   ·   {path}");
        }
        catch (Exception ex)
        {
            (Window.GetWindow(this) as MainWindow)?.RecordDiagnostic(ex.Message);
            Report($"导出失败   ·   {Display.FriendlyError(ex.Message)}", true);
        }
        finally { Export.IsEnabled = Plan != null; }
    }

    internal void Report(string text, bool error = false)
    {
        Receipt.Text = Display.SingleLine(text);
        Receipt.ToolTip = text;
        Receipt.Foreground = (Brush)FindResource(error ? "Danger" : "Accent");
    }
}
