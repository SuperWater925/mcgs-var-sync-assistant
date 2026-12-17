using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Xml.Linq;
using PlcMcgsSync.App;

namespace PlcMcgsSync.UiCheck;

// Verify the declarations without constructing any WPF control or connecting to a project.
internal static partial class Program
{
    private static readonly XNamespace X = "http://schemas.microsoft.com/winfx/2006/xaml";
    private static int _checks;

    private static XDocument Markup(string file)
    {
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(file + ".xaml")
            ?? throw new InvalidOperationException("缺少窗口资源 " + file);
        return XDocument.Load(stream);
    }

    private static XElement Named(XDocument document, string name) =>
        document.Descendants().Single(element => (string?)element.Attribute(X + "Name") == name);

    private static void Require(bool condition, string description)
    {
        if (!condition) throw new InvalidOperationException(description);
        _checks++;
    }

    private static void CheckButton(XDocument window, string name, string caption, string handler)
    {
        var button = Named(window, name);
        Require(button.Name.LocalName == "Button" && (string?)button.Attribute("Content") == caption &&
            (string?)button.Attribute("Click") == handler, $"{name} · {caption} / {handler}");
    }

    private static XElement[] Columns(XElement grid) => grid.Elements()
        .Single(x => x.Name.LocalName == "DataGrid.Columns").Elements().ToArray();

    private static void CheckTable(XElement grid, string name)
    {
        int frozen = (int?)grid.Attribute("FrozenColumnCount") ?? 0;
        bool grouped = grid.Descendants().Any(x => x.Name.LocalName is "DataGrid.GroupStyle" or "GroupStyle");
        Require(frozen == 0 || !grouped, $"{name} 禁止在分组表格上冻结列");
        double minimum = Columns(grid).Sum(column => (double?)column.Attribute("MinWidth")
            ?? (double?)column.Attribute("Width") ?? throw new InvalidOperationException("缺少列宽约束"));
        Require(minimum > 0 && Columns(grid).Where(c => c.Name.LocalName == "DataGridTemplateColumn"
                && c.Attribute("Header") != null).All(c => !string.IsNullOrEmpty((string?)c.Attribute("SortMemberPath"))),
            $"{name} 列须有可用宽度和排序字段");
        Console.WriteLine($"PASS  {name}  |  {Columns(grid).Length} columns  |  {minimum} DIP minimum");
    }

    private static void CheckReview(XDocument panel)
    {
        var grid = Named(panel, "ItemsGrid");
        CheckTable(grid, "ItemsGrid");
        Require(((int?)grid.Attribute("FrozenColumnCount") ?? 0) == 0 &&
            (string?)grid.Attribute("EnableColumnVirtualization") == "False" &&
            (string?)grid.Attribute("CanUserReorderColumns") == "False" &&
            (string?)grid.Attribute("CanUserResizeColumns") == "True" &&
            (string?)grid.Attribute("CanUserSortColumns") == "True" &&
            (string?)grid.Attribute("HeadersVisibility") == "Column" &&
            (string?)grid.Attribute("ScrollViewer.HorizontalScrollBarVisibility") == "Auto",
            "支持调整列宽、排序及横向滚动");
        var columns = Columns(grid);
        Require(columns.Length == 6 && (double?)columns[0].Attribute("Width") == 52 &&
            (double?)columns[1].Attribute("Width") == 116 && columns.Skip(1).Select(x => (string?)x.Attribute("Header"))
                .SequenceEqual(["修改内容", "PLC 变量", "触摸屏变量名", "类型", "画面使用情况"]), "对比表列宽及列顺序");
        var checkboxes = columns[0].Descendants().Where(x => x.Name.LocalName == "CheckBox").ToArray();
        Require(checkboxes.Length == 2, "第一列须同时具有列头全选和行复选框");
        Require(columns.Concat(checkboxes).All(element => (string?)element.Attribute("Visibility") is null or "Visible") &&
            checkboxes.All(box => (string?)box.Attribute("Style") == "{StaticResource ReviewCheck}") &&
            (string?)Named(panel, "HitArea").Attribute("Background") == "Transparent" &&
            (double?)Named(panel, "Box").Attribute("Width") >= 20, "审核列与勾选热区始终可见");
        var header = checkboxes.Single(x => x.Ancestors().Any(a => a.Name.LocalName.EndsWith(".Header")));
        var row = checkboxes.Single(x => x.Ancestors().Any(a => a.Name.LocalName.EndsWith(".CellTemplate")));
        Require((string?)header.Attribute("Click") == "ToggleAllVisible" &&
            (string?)header.Attribute(X + "Name") == "HeaderCheck", "列头切换筛选范围内的全选状态");
        Require((string?)row.Attribute("IsEnabled") == "{Binding Available}" &&
            (string?)row.Attribute("IsChecked") == "{Binding Selected,Mode=TwoWay,UpdateSourceTrigger=PropertyChanged}" &&
            (double?)row.Attribute("MinHeight") >= 44 && (double?)row.Attribute("MinWidth") >= 44, "整格复选框");
        Require((string?)grid.Attribute("PreviewKeyDown") == "GridKeyDown" &&
            (string?)columns[0].Attribute("CellStyle") == "{StaticResource PickCell}" &&
            panel.Descendants().Any(x => (string?)x.Attribute("Handler") == "PickCellPressed"), "空格键和单元格空白点击");
        CheckButton(panel, "PickAll", "全选", "SelectAllVisible");
        CheckButton(panel, "PickSafe", "仅选可自动同步项", "SelectSafe");
        CheckButton(panel, "ClearSelection", "清空", "ClearChecked");
        CheckButton(panel, "Export", "导出对比结果", "ExportReport");
        CheckButton(panel, "DryButton", "写入前检查", "Submit");
        CheckButton(panel, "ApplyButton", "同步已选变量", "Submit");
        Require((string?)Named(panel, "ForceWarning").Attribute("Foreground") == "{StaticResource ReferenceInk}" &&
            (double?)Named(panel, "ReferenceScroll").Attribute("MaxHeight") <= 90 &&
            Named(panel, "DetailToggle").Name.LocalName == "ToggleButton", "紧凑且可展开的引用明细");
        foreach (var (index, binding) in new[] { (1, "ShortAction"), (2, "ShortSummary"),
                     (3, "Item.HmiVarName"), (5, "StatusLabel") })
            Require(columns[index].Descendants().Any(x => (string?)x.Attribute("Text") == "{Binding " + binding + "}"),
                "缺少精简审核字段 " + binding);
        Require(!grid.Descendants().Any(x => (string?)x.Attribute("Text") is
            "{Binding Alias}" or "{Binding Reason}" or "{Binding Impact}"), "长说明须移至详情或悬停提示");
    }

    private static void CheckWording(XDocument main, XDocument editor, XDocument panel)
    {
        // Check visible captions, accessibility labels, hints and menu items, never identifiers or Tag values.
        var oldTerms = new Regex(@"Diff|HMI|PLCopen|SHA-256|SQLite|ObjData|WndDevice|HTTP\s*\d+|F4|G2|方案\s*[AB]|引擎|基线|绑定|回滚|快照|预检|孤儿|别名|热写|原厂|寻址|只读比对|无头|无业务引用|级联改名|运行编号|执行模式|回执");
        int checkedLabels = 0;
        foreach (var document in new[] { Markup("App"), main, editor, panel })
        {
            var elements = document.Descendants();
            var captions = elements.Attributes()
                .Where(a => a.Name.LocalName is "Header" or "Title" or "Text" or "Content" or "ToolTip" or "AutomationProperties.Name")
                .Select(a => a.Value).Concat(elements.Nodes().OfType<XText>().Select(node => node.Value));
            foreach (var text in captions.Where(t => !string.IsNullOrWhiteSpace(t) && !t.StartsWith('{')))
            {
                Require(!oldTerms.IsMatch(text), "请改用易懂的界面文字：" + text);
                checkedLabels++;
            }
        }
        Require(main.Descendants().Where(x => x.Name.LocalName == "TabItem").Select(x => (string?)x.Attribute("Header"))
            .SequenceEqual(["同步工程", "变量对比", "同步记录与恢复"]), "主窗口导航");
        CheckButton(main, "ImportNames", "导入名称表", "ImportNamesClicked");
        CheckButton(main, "ExportNames", "导出名称表", "ExportNamesClicked");
        Require(Named(main, "ForceRestore").Name.LocalName == "CheckBox", "允许用户明确选择强制恢复");
        CheckButton(main, "Add", "＋ 添加工程", "EditProject");
        CheckButton(main, "Edit", "修改设置", "EditProject");
        CheckButton(main, "Reconnect", "重新连接", "StartOrReconnect");
        CheckButton(main, "Adopt", "识别已有变量", "AdoptBaseline");
        Require((string?)Named(main, "Adopt").Attribute("ToolTip") == "把触摸屏里已有的变量记入记录，避免重复同步",
            "说明识别已有变量的用途");
        CheckButton(main, "ScanAndSync", "立即同步", "ScanAndSyncCurrent");
        CheckButton(main, "Scan", "仅对比查看", "ScanCurrent");
        CheckButton(main, "Restore", "恢复到此备份", "Rollback");
        Require((string?)Named(main, "ShowDiagnostics").Attribute("Content") == "诊断信息" &&
            (string?)Named(editor, "OptionA").Attribute("Content") == "自动同步" &&
            (string?)Named(editor, "OptionB").Attribute("Content") == "手动确认", "服务与同步方式");
        Require(Named(editor, "Direction").Elements().Select(x => ((string?)x.Attribute("Tag"), (string?)x.Attribute("Content")))
            .SequenceEqual([("native", "全部可读写（默认）"), ("tia", "按 PLC 权限")]), "读写权限仅修改显示名称");
        Console.WriteLine($"PASS  {checkedLabels} XAML captions and hints  |  plain Chinese");
    }

    // Ignore comments and string contents, except the exact literal required by the check.
    private static string Source(string file, string? keepLiteral = null)
    {
        const string trivia = """
            @"(?:""|[^"])*"|'(?:\\.|[^'\\])'|"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/
            """;
        using var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(file)
            ?? throw new InvalidOperationException("缺少静态检查资源 " + file);
        using var reader = new StreamReader(stream);
        return Regex.Replace(reader.ReadToEnd(), trivia, m => m.Value == keepLiteral ? m.Value : " ");
    }

    private static void CheckIfaFields(XDocument editor)
    {
        var fields = Named(editor, "IfaFields");
        var inputs = fields.Descendants().Where(e => e.Name.LocalName == "TextBox").ToArray();
        Require(inputs.Length == 2 && inputs.Contains(Named(editor, "GvlNames")) &&
            inputs.Contains(Named(editor, "IfaAddress")) && inputs.All(e => (bool?)e.Attribute("IsReadOnly") != true),
            "iFA 仅保留可编辑的全局变量表和在线地址");
        var online = Named(editor, "UseOpenApi");
        Require(online.Name.LocalName == "CheckBox" && online.Ancestors().Contains(fields) &&
            (string?)online.Attribute("Content") == "从 iFA 在线读取", "保留 iFA 在线读取开关");
        Require(!fields.Descendants().Any(e => e.Name.LocalName is "Button" or "ComboBox") &&
            !editor.Descendants().Any(e => (string?)e.Attribute(X + "Name") is "IfaTool" or "IfaToolButton" ||
                (string?)e.Attribute("Click") == "BrowseIfaTool") &&
            !Regex.IsMatch(Source("BindingWindow.xaml.cs"), @"\b(?:BrowseIfaTool|IfaTool)\b"),
            "工程设置不能选择、回填或提交 iFA 工具路径");

        var hint = Named(editor, "IfaServiceHint");
        var style = editor.Descendants().Single(e => (string?)e.Attribute(X + "Key") == "Hint");
        string? Setting(string property) => (string?)hint.Attribute(property) ??
            (string?)style.Elements().SingleOrDefault(e => (string?)e.Attribute("Property") == property)?.Attribute("Value");
        Require(hint.Name.LocalName == "TextBlock" && hint.Parent == fields &&
            (string?)hint.Attribute("Style") == "{StaticResource Hint}" && (int?)hint.Attribute("Grid.ColumnSpan") == 2 &&
            (Setting("Visibility") is null or "Visible") &&
            Setting("TextWrapping") == "Wrap" && Setting("TextTrimming") == "None",
            "iFA 服务提示须为跨两列、自动换行且不截断的只读文字");
        string text = (string?)hint.Attribute("Text") ?? "";
        Require(text.Contains("汇川 OpenAPI 工具路径仅由本机服务环境变量") && text.Contains("不通过界面提交") &&
            Regex.IsMatch(text, @"\bMCGS_IFA_TOOL\b") && Regex.IsMatch(text, @"\bMCGS_IFA_TOOL_SHA256\b"),
            "iFA 提示须同时列出工具路径和校验值的环境变量，并说明界面不提交路径");

        var cpu = Source("BindingWindow.Cpus.cs");
        var window = Source("BindingWindow.xaml.cs");
        Require(cpu.Contains("IfaAddress.TextChanged += IfaSourceChanged") &&
            cpu.Contains("UseOpenApi.Checked += IfaSourceChanged") && cpu.Contains("UseOpenApi.Unchecked += IfaSourceChanged") &&
            window.Contains("PlatformOptions.PublicFilter(Result, dropRawRoot: true)") &&
            window.Contains("OfflineXml.Visibility = offline ? Visibility.Visible : Visibility.Collapsed"),
            "切换 iFA 方式或地址立即清除离线目录和提示");
        Require(window.Contains("CurrentOptions().CanKeepEmptyPath(Result, _plc)") &&
            window.Contains("CurrentOptions().Prepare(Result, draft") &&
            cpu.Contains("CurrentOptions().PrepareCpuInspection(Result, _plc, PlcPath.Text"),
            "旧工程空路径提示、保存与 CPU 探测共用原始工程身份");
        var legacy = new BindingInfo
        {
            BindingId = "old", Name = "旧工程", PlcPlatform = PlatformOptions.Ifa, PlcProjectPath = "",
            HmiProjectPath = @"D:\样例\旧工程.MCS", PlcFilter =
            {
                ["ifa_mode"] = JsonSerializer.SerializeToElement("openapi"),
                ["raw_root"] = JsonSerializer.SerializeToElement("cached"),
                ["ifa_tool"] = JsonSerializer.SerializeToElement("obsolete"),
                ["ifa_tool_path"] = JsonSerializer.SerializeToElement("obsolete")
            }
        };
        var draft = legacy with { PlcFilter = PlatformOptions.PublicFilter(legacy) };
        var options = PlatformOptions.FromBinding(draft);
        Require(draft.PlcFilter.Keys.SequenceEqual(["ifa_mode"]) && options.CanKeepEmptyPath(draft, draft.PlcPlatform) &&
            !options.CanKeepEmptyPath(draft with { BindingId = null }, draft.PlcPlatform) &&
            !new BindingRow(legacy, false).Plc.Contains("已导出的变量文件"),
            "旧在线工程不再显示旧导出目录，只有已存在的空路径工程可继续留空");
        Require(options.Prepare(draft, draft, out var saved) == null &&
            options.PrepareCpuInspection(draft, draft.PlcPlatform, "", out var probe) == null &&
            new[] { saved, probe }.All(item => item.PlcProjectPath == "" && item.PlcFilter.Count == 2 &&
                item.PlcFilter["ifa_mode"].GetString() == "openapi" && item.PlcFilter.ContainsKey("ifa_addr")),
            "原样保存和探测旧在线工程均不附带旧工具或导出目录");
        Console.WriteLine("PASS  K + U iFA source changes and empty-path migration (static wiring + model)");
    }

    private static void CheckLocalService()
    {
        string window = Source("MainWindow.xaml.cs");
        string events = Source("MainWindow.Events.cs");
        Require(Regex.IsMatch(window, @"\bLoadSource\(\)\s*\{[^{}]*await EnsureLocalServiceConnectedAsync\(Token\)") &&
            Regex.IsMatch(events, @"\bStartOrReconnect\([^)]*\)\s*=>[^;]*EnsureLocalServiceConnectedAsync\(Token\)") &&
            events.Contains("await _launcher.EnsureLocalServiceConnectedAsync(token)"),
            "首次启动和重新连接应共用服务检查和启动流程");
        Require(events.Contains("RecordDiagnostic(start.Detail)") && window.Contains("_busy && !_connecting") &&
            window.Contains("_session.Cancel()"), "记录服务启动错误并允许退出等待");
        string editor = Source("BindingWindow.xaml.cs");
        Require(editor.Contains("_openingSession = (api as EngineApiClient)?.CurrentSession") &&
            editor.Contains("client.SaveFromEditorAsync(saved, _openingSession!") &&
            events.Contains("_api.RequiresReconnect") && window.Contains("_api.RequiresReconnect && !_connecting"),
            "实例冲突后禁止后台静默重连，表单保存须绑定原会话");
        Require(!window.Contains("RequestHeaderEncodingSelector") && window.Contains("AllowAutoRedirect = false"),
            "身份头仅使用 ASCII，禁止原始 UTF-8 请求头及自动重定向");
        Console.WriteLine("PASS  startup + reconnect share service launch and diagnostics (static only)");
    }

    private static void CheckVersions()
    {
        using var project = Assembly.GetExecutingAssembly().GetManifestResourceStream("Desktop.csproj")!;
        var release = XDocument.Load(project).Descendants("Version").Single().Value;
        var service = new App.HealthInfo("PlcMcgsSync.Engine", "0.1.0", []);
        string text = App.Display.VersionSummary(release, service);
        Require(release == "0.1.3" && text.Contains("桌面发行版 v0.1.3") && text.Contains("引擎接口版本 0.1.0"),
            "健康接口版本和桌面发行版本分别取值");
        Require(App.Display.VersionSummary(release, null).Contains("引擎接口版本 未获取"),
            "断开连接后不保留上个服务版本");
        string window = Source("MainWindow.xaml.cs");
        Require(window.Contains("Assembly.GetName().Version") && window.Contains("Display.VersionSummary(ReleaseVersion, health)"),
            "诊断信息从桌面程序集和当前健康回执分别读取版本");
        Console.WriteLine("PASS  N29 desktop release and engine versions");
    }

    private static void CheckSystemNotifications(XDocument main)
    {
        var toggle = Named(main, "SystemNotifications");
        Require(toggle.Name.LocalName == "CheckBox" && (string?)toggle.Attribute("Content") == "系统消息提醒" &&
            (string?)toggle.Attribute("Click") == "ToggleSystemNotifications" &&
            (string?)toggle.Attribute("ToolTip") == "开启后在电脑右下角弹出同步提醒；关闭后仅在软件内显示状态，不再弹出系统气泡",
            "系统消息提醒开关的名称、点击事件和提示");
        var footer = Named(main, "Status").Parent;
        Require(footer != null && toggle.Ancestors().Contains(footer) &&
            !toggle.Ancestors().Any(x => x.Name.LocalName is "TabControl" or "TabItem") &&
            toggle.AncestorsAndSelf().TakeWhile(x => x != footer).Any(x =>
                (string?)x.Attribute("DockPanel.Dock") == "Right" || (string?)x.Attribute("HorizontalAlignment") == "Right"),
            "系统消息提醒开关应在各页共用的底栏右侧");
        string window = Source("MainWindow.xaml.cs");
        Require(Regex.IsMatch(window,
            @"\bprivate\s+void\s+ToggleSystemNotifications\s*\(\s*object\??\s+\w+\s*,\s*RoutedEventArgs\s+\w+\s*\)"),
            "主窗口应声明系统消息提醒点击事件");
        Require(window.Contains("_settings.NotificationsChanged += ShowNotificationSetting") &&
            window.Contains("SystemNotifications.IsChecked = enabled") &&
            window.Contains("_settings.SystemNotificationsEnabled = SystemNotifications.IsChecked == true") &&
            window.Contains("new TrayService(_settings,"),
            "底栏开关应与托盘共用设置，并能接收和保存更改");

        const string caption = "\"弹出系统消息\"";
        string tray = Source("TrayService.cs", caption);
        Require(CheckedTrayItem(tray, "_notifications", caption) &&
            Regex.IsMatch(tray, @"\bShowCheckMargin\s*=\s*true\b") &&
            Regex.IsMatch(tray, @"\b_notifications\.Click\s*\+=\s*[^;]*\bNotificationsClicked\?\.Invoke\s*\(\s*_notifications\.Checked\s*\)"),
            "托盘菜单须提供可勾选的“弹出系统消息”并显示勾选标记");
        Console.WriteLine("PASS  System notifications  |  shared status bar + tray menu (static only)");
    }

    private static bool CheckedTrayItem(string tray, string field, string caption) =>
        Regex.IsMatch(tray, $@"\b{field}\s*=\s*new\s+(?:Forms\.)?ToolStripMenuItem\s*\(\s*{Regex.Escape(caption)}\s*\)" +
            @"\s*\{[^{}]*\bCheckOnClick\s*=\s*true\b") &&
        Regex.IsMatch(tray, $@"\b_menu\.Items\.Add\s*\(\s*{field}\s*\)");

    private static void CheckAlwaysOnTop(XDocument main)
    {
        var toggle = Named(main, "AlwaysOnTop");
        var notifications = Named(main, "SystemNotifications");
        Require(toggle.Name.LocalName == "CheckBox" && (string?)toggle.Attribute("Content") == "窗口置顶" &&
            (string?)toggle.Attribute("Click") == "ToggleAlwaysOnTop" &&
            (string?)toggle.Attribute("ToolTip") == "开启后窗口始终保持在桌面最前面，方便录屏或对照操作",
            "窗口置顶开关的名称、点击事件和提示");
        Require((string?)toggle.Attribute("DockPanel.Dock") == "Right" &&
            (toggle.ElementsBeforeSelf().LastOrDefault() == notifications || toggle.ElementsAfterSelf().FirstOrDefault() == notifications),
            "窗口置顶应与系统消息提醒并排显示在共用底栏右侧");

        string window = Source("MainWindow.xaml.cs");
        Require(Regex.IsMatch(window, @"\bprivate\s+void\s+ToggleAlwaysOnTop\s*\(\s*object\??\s+\w+\s*,\s*RoutedEventArgs\s+\w+\s*\)") &&
            Regex.IsMatch(window, @"\b_settings\.AlwaysOnTop\s*=\s*AlwaysOnTop\.IsChecked\s*==\s*true\b") &&
            Regex.IsMatch(window, @"\b_settings\.AlwaysOnTopChanged\s*\+=\s*ShowAlwaysOnTop\b"),
            "底栏置顶开关应保存设置并接收托盘更改");
        string update = Regex.Match(window, @"\bShowAlwaysOnTop\s*\(\s*bool\s+enabled\s*\)\s*\{[^{}]*\}").Value;
        Require(Regex.IsMatch(update, @"\bTopmost\s*=\s*enabled\b") &&
            Regex.IsMatch(update, @"\bAlwaysOnTop\.IsChecked\s*=\s*enabled\b"),
            "置顶设置应同时更新主窗口和底栏勾选状态");
        Require(Regex.IsMatch(window, @"\bInitializeComponent\(\);[^{}]*ShowAlwaysOnTop\(_settings\.AlwaysOnTop\)") &&
            Regex.IsMatch(window, @"\bActivated\s*\+=\s*[^;]*RefreshWindowSettings\(\)") &&
            Regex.IsMatch(window, @"\bvoid\s+Open\(\)\s*\{[^{}]*RefreshWindowSettings\(\);[^{}]*\bShow\(\)") &&
            Regex.IsMatch(window, @"\bvoid\s+RefreshWindowSettings\(\)\s*\{[^{}]*_settings\.Refresh\(\)"),
            "启动、激活及从托盘还原时均应采用当前置顶设置");
        const string caption = "\"窗口置顶\"";
        string tray = Source("TrayService.cs", caption);
        Require(CheckedTrayItem(tray, "_alwaysOnTop", caption) &&
            Regex.IsMatch(tray, @"\b_alwaysOnTop\.Click\s*\+=\s*[^;]*\bAlwaysOnTopClicked\?\.Invoke\s*\(\s*_alwaysOnTop\.Checked\s*\)"),
            "托盘菜单的窗口置顶开关应传递勾选状态");
        Console.WriteLine("PASS  Always on top  |  shared status bar + tray menu (static only)");
    }

    private static void CheckDialogOwners()
    {
        string operations = Source("MainWindow.Operations.cs");
        Require(Regex.IsMatch(operations, @"\bnew\s+BindingWindow\s*\([^;]*\)\s*\{[^{}]*\bOwner\s*=\s*this\b"),
            "工程设置窗口应指定主窗口为所属窗口");
        Require(Regex.Matches(operations, @"\b_prompts\.Confirm\s*\(\s*this\s*,").Count ==
            Regex.Matches(operations, @"\b_prompts\.Confirm\s*\(").Count &&
            Regex.IsMatch(Source("DesktopPrompts.cs"), @"\bMessageBox\.Show\s*\(\s*owner\s*,"),
            "移除、名称表导入和恢复的确认框应使用主窗口作为所属窗口");
        foreach (var (file, count, owner) in new[] { ("BindingWindow.xaml.cs", 2, "this"),
                     ("DiffPanel.xaml.cs", 1, @"Window\.GetWindow\s*\(\s*this\s*\)") })
        {
            string source = Source(file);
            int total = Regex.Matches(source, @"\bShowDialog\s*\(").Count;
            Require(total >= count && Regex.Matches(source, $@"\bShowDialog\s*\(\s*{owner}\s*\)").Count == total,
                file + " 文件和文件夹选择器应指定当前所属窗口");
        }
        Console.WriteLine("PASS  Dialog owners  |  project editor, confirmations and pickers (static only)");
    }

    private static void CheckPrompts()
    {
        var assembly = Assembly.GetExecutingAssembly();
        Require(!assembly.GetManifestResourceNames().Contains("DiffConfirmWindow.xaml"), "不再使用独立差异确认窗");
        var confirmations = new List<string>();
        const string tokens =
            @"\b(?:private|public|internal|protected)\s+(?:(?:async|static|override|virtual)\s+)*[\w.<>?]+\s+(?<method>\w+)\s*\(" +
            @"|\b(?<call>Confirm|ShowRisk|ShowDialog)\s*\(";
        foreach (string file in new[] { "MainWindow.xaml.cs", "MainWindow.Events.cs", "MainWindow.Operations.cs",
                     "BindingWindow.xaml.cs", "DiffPanel.xaml.cs" })
        {
            string code = Source(file, "\"confirm_required\"");
            if (file == "MainWindow.Events.cs")
                Require(code.Contains("\"confirm_required\""), "须保留待审核事件处理");
            Require(!Regex.IsMatch(code, @"\b(?:DiffConfirmWindow|MessageBox)\b"), file + " 不应直接弹窗");
            if (file is "BindingWindow.xaml.cs" or "DiffPanel.xaml.cs")
            {
                Require(!Regex.IsMatch(code, @"\bConfirm\s*\("), file + " 不应二次确认");
                continue; // User-invoked file pickers are still allowed.
            }
            if (file == "MainWindow.Operations.cs")
                Require(Regex.IsMatch(code, @"ScanAndSyncCurrent\([^)]*\)\s*=>\s*await\s+ScanSelected\(true\)") &&
                    Regex.IsMatch(code, @"ScanCurrent\([^)]*\)\s*=>\s*await\s+ScanSelected\(false\)"),
                    "一键同步和仅预览使用不同的扫描参数");
            string method = "";
            foreach (Match token in Regex.Matches(code, tokens))
            {
                if (token.Groups["method"].Success)
                {
                    method = token.Groups["method"].Value;
                    continue;
                }
                string call = token.Groups["call"].Value;
                Require(file == "MainWindow.Operations.cs", $"{file} · {method} 不应调用 {call}");
                if (call == "Confirm") confirmations.Add(method);
                else Require(call == "ShowDialog" && method is "EditProject" or "ImportNamesClicked" or "ExportNamesClicked", $"{method} 不应调用 {call}");
            }
        }
        Require(confirmations.Order(StringComparer.Ordinal).SequenceEqual(["ImportNamesClicked", "RemoveProject", "Rollback"]),
            "移除、导入名称和恢复前确认");
    }

    public static async Task<int> Main(string[] args)
    {
        if (args.Length != 0) return 2;
        var main = Markup("MainWindow");
        var editor = Markup("BindingWindow");
        var panel = Markup("DiffPanel");
        CheckWording(main, editor, panel);
        CheckIfaFields(editor);
        Require(Named(editor, "HmiDevice").Name.LocalName == "TextBox" &&
            (bool?)Named(editor, "HmiDevice").Attribute("IsReadOnly") != true, "可手动填写设备名称");
        Require((bool?)Named(editor, "Vendor").Attribute("IsEditable") == true &&
            Named(Markup("App"), "PART_EditableTextBox").Name.LocalName == "TextBox", "允许自由输入厂商");
        Require(new[] { "VerticalScrollBarVisibility", "HorizontalScrollBarVisibility" }.All(property =>
            (string?)Named(main, "WindowViewport").Attribute(property) == "Auto"), "小窗口双向滚动");
        Require(!Source("MainWindow.xaml.cs").Contains("Workspace.IsEnabled"), "等待服务时仍可查看对比与历史");
        CheckLocalService();
        CheckVersions();
        CheckButton(main, "ReviewNotice", "查看待处理项", "OpenPending");
        CheckSystemNotifications(main);
        CheckAlwaysOnTop(main);
        CheckDialogOwners();
        CheckPrompts();
        CheckReview(panel);
        foreach (var name in new[] { "Projects", "Runs", "Backups" }) CheckTable(Named(main, name), name);
        Require(Named(editor, "FormFields").Ancestors().Any(e => e.Name.LocalName == "ScrollViewer") &&
            !Named(editor, "FormButtons").Ancestors().Any(e => e.Name.LocalName == "ScrollViewer"),
            "绑定窗滚动表单和固定操作栏");
        Require(Named(main, "Reconnect").Attribute("Click") != null, "引擎连接入口");
        var bindings = Named(main, "BindingCard");
        Require((double?)bindings.Attribute("MinHeight") >= 240 &&
            Named(main, "Projects").Ancestors().Contains(bindings), "工程绑定区最小高度");
        Require((string?)Named(main, "BindingViewport").Attribute("VerticalScrollBarVisibility") == "Auto",
            "小窗口可滚动查看最近活动");
        foreach (var name in new[] { "Activity", "Status" })
        {
            var line = Named(main, name);
            Require((string?)line.Attribute("TextWrapping") == "NoWrap" &&
                (string?)line.Attribute("TextTrimming") == "CharacterEllipsis", name + " 单行省略");
        }
        foreach (string grid in new[] { "Projects", "Runs" })
        {
            Require(Named(main, grid).Descendants().Any(x => (string?)x.Attribute("Content") == "{Binding Badge}"),
                grid + " 执行模式");
        }
        var choices = Named(editor, "HmiMode").Elements().Select(e => (string?)e.Attribute("Tag"));
        Require(choices.SequenceEqual(new[] { "auto", "online", "offline" }), "同步执行模式");
        foreach (string name in new[] { "InspectCpuButton", "InspectButton", "SaveButton" })
            Require(Named(editor, name).Attribute("Click") != null, name);
        Require((string?)Named(editor, "AllowHeadlessOpen").Attribute("IsChecked") == "False", "无头探测须手动启用");
        Require(Named(panel, "PlanMode").Attribute("ContentTemplate") != null, "执行回执徽标");
        Require(Named(panel, "ItemsGrid").Descendants().Any(x =>
            ((string?)x.Attribute("SelectedValue"))?.StartsWith("{Binding RenameMode,", StringComparison.Ordinal) == true),
            "改名策略");
        foreach (string name in new[] { "Export", "DryButton", "ApplyButton" })
            Require(Named(panel, name).Attribute("Click") != null, name);
        Console.WriteLine("PASS  XAML contracts + non-modal review (static only)");
        await CheckReviewWorkflow(main, panel);
        await CheckInstanceAsync();
        await CheckCatalogAsync();
        await CheckRestoreHistoryAsync();
        CheckRetry();
        Console.WriteLine($"PASS  UiCheck  |  {_checks} checks  |  no GUI, in-memory transport only");
        return 0;
    }
}
