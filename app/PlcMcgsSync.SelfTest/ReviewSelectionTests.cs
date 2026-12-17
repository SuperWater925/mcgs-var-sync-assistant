using System;
using System.Linq;
using System.Xml.Linq;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ReviewSelectionTests
{
    public static int Run()
    {
        int checks = 0;
        void Check(bool ok, string what)
        {
            if (!ok) throw new InvalidOperationException("对比结果勾选验证失败 · " + what);
            checks++;
        }

        // Inspect the embedded markup without loading WPF or creating a window.
        using var markup = typeof(ReviewSelectionTests).Assembly.GetManifestResourceStream("DiffPanel.xaml")
            ?? throw new InvalidOperationException("缺少对比结果布局");
        var panel = XDocument.Load(markup);
        var grid = panel.Descendants().Single(x => x.Name.LocalName == "DataGrid");
        Check(((int?)grid.Attribute("FrozenColumnCount") ?? 0) == 0 &&
            !grid.Descendants().Any(x => x.Name.LocalName is "GroupStyle" or "DataGrid.GroupStyle"),
            "对比表禁用冻结列和分组重绘");
        var columns = grid.Elements().Single(x => x.Name.LocalName == "DataGrid.Columns").Elements().ToArray();
        var first = columns.First();
        Check(first.Descendants().Count(x => x.Name.LocalName == "CheckBox") == 2, "首列同时提供列头和单行勾选");
        Check(columns.All(x => (int)x.Attribute("MinWidth")! > 0) &&
            (string?)grid.Attribute("ScrollViewer.HorizontalScrollBarVisibility") == "Auto" &&
            columns.Skip(1).Select(x => (string?)x.Attribute("Header")).SequenceEqual(
                ["修改内容", "PLC 变量", "触摸屏变量名", "类型", "画面使用情况"]),
            "窄窗口仍能容纳勾选列和五个中文标题");
        var commands = panel.Descendants().Where(x => x.Name.LocalName == "Button")
            .Select(x => (string?)x.Attribute("Content")).ToArray();
        Check(commands.Contains("写入前检查") && commands.Contains("同步已选变量") && commands.Contains("导出对比结果"),
            "对比结果提供检查、同步和导出入口");

        var clean = new DiffItem { ItemId = "clean", Action = "DELETE", HmiVarName = "旧温度", HmiReferences = [] };
        var mixed = clean with { ItemId = "mixed", HmiVarName = "运行", HmiReferences = ["MCGS.设备窗口.设备0", "主画面"] };
        var own = clean with { ItemId = "own", HmiVarName = "旧料号", HmiReferences = ["MCGS.设备窗口.设备0"] };
        var source = new SyncPlan("r", "b", "option_a", "t", new(5, 1, 4),
            [clean, mixed, own, clean with { ItemId = "system", IsSystem = true },
             clean with { ItemId = "add", Action = "ADD", HmiVarName = "设定值" }]);
        var plan = ReviewRow.ForDevice(source, "设备0", ["设备0"]);
        var rows = plan.Items.Select(item => new ReviewRow(item, true, false)).ToArray();
        var list = new ReviewSelection(rows);
        string[] Picked() => list.Visible.Where(row => row.Selected).Select(row => row.Item.ItemId).ToArray();
        Check(list.Count() is { Selected: 3, Eligible: 4, Forced: 0, Blocked: 1, HeaderState: null },
            "初始半选，系统行不计入全选分母");
        Check(rows[2].Selected && !rows[2].HasReferences && rows[2].OwnDeviceBinding &&
            rows[1].ReferenceCount == 1 && !rows[1].Selected, "本设备连接和画面使用情况单独处理");
        Check(rows[0].Color == rows[1].Color && rows[0].Tint == rows[1].Tint &&
            rows[0].StatusTint != rows[1].StatusTint, "仅在状态列提醒画面正在使用，操作颜色不变");
        list.ToggleAll();
        Check(list.Count() is { HeaderState: true, Selected: 4, Forced: 1 } && !rows[3].Selected,
            "从半选切到全选，选中画面正在使用的变量，跳过受保护的变量");
        list.ToggleAll();
        Check(list.Count() is { HeaderState: false, Selected: 0, Forced: 0 }, "再点列头全部取消");
        list.Choose(PickMode.All);
        list.Choose(PickMode.SafeOnly);
        Check(Picked() is ["clean", "own", "add"], "仅选可自动同步项替换全选范围");
        list.Filter("DELETE", 0);
        Check(rows[4].Selected && list.Visible.Length == 4 && list.HiddenSelected == 1, "隐藏行保留勾选");
        list.Choose(PickMode.All);
        Check(ReviewRow.Request(plan.RunId, list.Visible, false).ItemIds is ["clean", "mixed", "own"],
            "全选只提交筛选范围内可选行");
        list.Toggle(rows[3]);
        list.Toggle(rows[4]);
        Check(!rows[3].Selected && rows[4].Selected, "不切换受保护或隐藏的行");
        list.Toggle(rows[1]);
        Check(list.Count() is { Selected: 2, Forced: 0, HeaderState: null }, "单行切换更新表头和使用提醒");
        list.Filter("", 4);
        list.ToggleAll();
        Check(Picked() is ["mixed"] && list.Count().HeaderState == true, "仅选中画面正在使用的变量");
        list.Filter("", 0);
        Check(Picked() is ["clean", "mixed", "own", "add"] && list.Count().HeaderState == true && list.HiddenSelected == 0, "清除筛选后保留跨筛选勾选");
        list.Choose(PickMode.Clear);
        Check(!rows.Any(row => row.Selected), "工具栏清空");
        list.Filter("", 3);
        list.ToggleAll();
        Check(list.Count() is { Eligible: 0, HeaderState: false }, "全为拦截项时表头不可选");
        list.Filter("UPDATE_TYPE", 0);
        list.ToggleAll();
        Check(list.Visible.Length == 0 && list.Count().HeaderState == false, "空视图保持未选");
        var manual = new ReviewSelection([new ReviewRow(clean, true, true), new ReviewRow(own, false, false)]);
        manual.ToggleAll();
        Check(manual.Count() is { Eligible: 1, Selected: 1, HeaderState: true }, "手动确认可全选，不选只读项");
        manual.Choose(PickMode.SafeOnly);
        Check(manual.Count().Selected == 0, "手动确认无默认勾选项");
        var reviewOnly = new ReviewRow(plan.Items[2] with { CleanupMode = "review_only" }, true, false);
        var legacy = new ReviewSelection([new ReviewRow(clean, true, false), reviewOnly]);
        Check(reviewOnly.OwnDeviceBinding && !reviewOnly.HasReferences && !reviewOnly.Selected,
            "仅供审阅项即使只连接本设备也不能默认勾选");
        legacy.Choose(PickMode.All);
        legacy.Choose(PickMode.SafeOnly);
        Check(ReviewRow.Request(plan.RunId, legacy.Visible, true).ItemIds is ["clean"],
            "仅选可自动同步项时排除先前勾选的仅供审阅项");
        return checks;
    }
}
