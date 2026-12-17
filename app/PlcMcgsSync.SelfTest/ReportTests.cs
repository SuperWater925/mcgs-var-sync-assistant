using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using Microsoft.VisualBasic.FileIO;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ReportTests
{
    public static int Run()
    {
        int count = 0;
        void Check(bool condition, string message)
        {
            if (!condition) throw new InvalidDataException("报告回读失败 · " + message);
            ++count;
        }

        var dir = Directory.CreateDirectory(Path.Combine(AppContext.BaseDirectory, "report-" + Guid.NewGuid().ToString("N")));
        string csv = Path.Combine(dir.FullName, "变更.csv");
        string md = Path.Combine(dir.FullName, "对比结果.md");
        const string note = "一区,\"设定\" | 目标\r\n<script> & [链接](test)";
        var plan = new SyncPlan("run-1", "bind-1", "option_a", "2026-12-12T03:45:00Z", new(5, 1, 4),
        [
            new() { ItemId = "i1", Action = "ADD", ExecutionTier = "auto_apply", SymbolicPath = "DB.新增",
                NewType = "Bool", NewComment = note, HmiVarName = "=1+1", Reason = "  +2" },
            new() { ItemId = "i2", Action = "RENAME_CANDIDATE", ExecutionTier = "require_confirm",
                OldSymbolicPath = "DB.旧", SymbolicPath = "DB.新", Confidence = .975, HmiVarName = "人工别名",
                AliasLocked = true, OldType = "Int16", NewType = "Float32", OldComment = "温度", NewComment = "温度设定",
                OldAccess = "RW", NewAccess = "RO" },
            new() { ItemId = "i3", Action = "DELETE", ExecutionTier = "require_confirm", SymbolicPath = "DB.旧值",
                HmiReferences = ["主画面", "报警 | 列表"], BlockedByReferences = true, OldComment = "-5", HmiVarName = "@A1" },
            new() { ItemId = "i4", Action = "VISIBILITY_REVOKED", ExecutionTier = "require_confirm",
                HmiReferences = null, SymbolicPath = "DB.不可见", Reason = "\t=1" },
            new() { ItemId = "i5", Action = "CONFLICT_HMI_DRIFT", ExecutionTier = "require_confirm",
                SymbolicPath = "DB.冲突", Reason = "\uFEFF＝1" }
        ]) { ExecutionMode = "online_stu", NativeCompileVerified = false };
        PlanReportExporter.ExportCsv(plan, csv);
        PlanReportExporter.ExportMarkdown(plan, md);
        var bytes = File.ReadAllBytes(csv);
        Check(bytes.AsSpan().StartsWith(Encoding.UTF8.GetPreamble()), "CSV UTF-8 BOM");
        var body = new UTF8Encoding(false, true).GetString(bytes);
        Check(body.Contains("\"\"设定\"\"") && body.EndsWith("\r\n", StringComparison.Ordinal), "引号和 CRLF");
        var rows = ReadCsv(csv);
        Check(rows.Count == 5, "换行注释不应拆行");
        Check(rows[0].Keys.Take(4).SequenceEqual(["处理方式", "修改内容", "具体操作", "旧 PLC 路径"]) &&
            rows[0]["具体操作"] == "在触摸屏工程中添加变量" && rows[1]["具体操作"].Contains("保留触摸屏原名"),
            "CSV 前四列位置不变，内部动作代码改为中文说明");
        Check(rows.All(r => r["记录号"] == "run-1" && r["工程编号"] == "bind-1" && r["同步方式"] == "自动同步") &&
            rows[0]["变更编号"] == "i1" && rows[0]["原同步建议"] == "自动同步" && rows[1]["原同步建议"] == "手动确认",
            "保留记录、工程和变更编号，同步建议用中文显示");
        Check(rows.All(r => r["变更总数"] == "5" && r["可自动同步"] == "1" && r["需手动选择"] == "3" &&
            r["已拦截"] == "1" && r["画面或脚本正在使用"] == "1" && r["变更统计"].Contains("删除 1")), "摘要区分画面正在使用和已拦截的变量");
        Check(rows[0]["新注释"] == note && rows[0]["新 PLC 路径"] == "DB.新增", "中文、逗号、引号与多行内容");
        Check(rows[0]["触摸屏变量名"] == "'=1+1" && rows[0]["变更原因"] == "'  +2", "公式前缀与前导空白");
        Check(rows[2]["旧注释"] == "'-5" && rows[2]["触摸屏变量名"] == "'@A1", "减号与 @ 前缀");
        Check(rows[3]["变更原因"] == "'\t=1" && rows[4]["变更原因"] == "'\uFEFF＝1", "控制字符与全角等号");
        Check(rows[1]["旧 PLC 路径"] == "DB.旧" && rows[1]["新 PLC 路径"] == "DB.新" &&
            rows[1]["改名可能性"] == "97.5%", "改名路径与可能性");
        Check(rows[1]["名称状态"].Contains("已锁定") && rows[1]["触摸屏变量名"] == "人工别名", "手工别名");
        Check(rows[2]["旧 PLC 路径"] == "DB.旧值" && rows[2]["新 PLC 路径"] == "", "删除路径");
        Check(rows[2]["是否拦截"] == "否" && rows[2]["拦截原因"] == "" && rows[2]["处理方式"].Contains("需手动选择") &&
            rows[2]["画面使用情况"].Contains("画面或脚本用到 2 处") && rows[2]["画面使用情况"].Contains("勾选后将强制执行") &&
            rows[2]["画面使用情况"].Contains("主画面") && rows[2]["画面使用情况"].Contains("报警 | 列表"),
            "删除画面正在使用的变量时保留位置与强制执行提醒，忽略旧版拦截标记");
        Check(rows[3]["拦截原因"] == "" && rows[3]["画面使用情况"] == "未提供画面使用情况" &&
            rows[4]["拦截原因"].Contains("冲突"), "清单缺失与真实通道冲突区分");
        const string uncertainCleanup = "可能涉及设备通道，请核对获批范围";
        Check(rows[2]["同步说明"] == uncertainCleanup && rows[3]["同步说明"] == uncertainCleanup &&
            rows[2]["关联设备通道"] == "未提供通道清单", "删除和 PLC 取消外部访问缺少范围证据时提醒核对获批路径");

        var report = File.ReadAllText(md, new UTF8Encoding(false, true));
        Check(report.Contains("记录号") && report.Contains("工程编号") && report.Contains("变更编号") &&
            report.Contains("run-1") && report.Contains("bind-1") && report.Contains("i1"), "报告来源");
        Check(new[] { "RENAME_CANDIDATE", "VISIBILITY_REVOKED", "auto_apply", "require_confirm", "option_a" }
            .All(code => !body.Contains(code) && !report.Contains(code)) &&
            rows[3]["修改内容"] == "PLC 取消外部访问" && report.Contains("PLC 取消外部访问"),
            "两种报告都用中文说明变更和同步方式");
        Check(System.Net.WebUtility.HtmlDecode(report).Contains("在线同步 · 待检查") &&
            rows[0]["写入方式"] == "在线同步 · 待检查", "报告保留本次写入方式与编译检查状态");
        Check(report.Contains("## 可自动同步") && report.Contains("## 需手动选择") && report.Contains("## 已拦截"), "处理方式");
        Check(report.Contains("可能改名（97.5%）") && report.Contains("DB.旧") && report.Contains("DB.新") &&
            report.Contains("人工别名") && report.Contains("已锁定"), "路径与别名");
        Check(report.Contains("Int16 → Float32") && report.Contains("可读写 → 只读") && report.Contains("温度 → 温度设定"),
            "类型、权限和注释变化");
        Check(report.Contains("报警 \\| 列表") && report.Contains("主画面") &&
            report.Contains("画面或脚本用到 2 处") && report.Contains("勾选后将强制执行") && report.Contains("需手动选择"),
            "Markdown 管道符、使用位置与执行提醒");
        Check(report.Contains("<br>&lt;script&gt; &amp; \\[链接\\]") && !report.Contains("<script>"), "Markdown 转义");
        Check(report.Split(uncertainCleanup).Length == 3 && !report.Contains("同时删除"),
            "Markdown 对两处清理范围未知的操作均提示核对");

        var optionB = plan with { Policy = "option_b", Summary = new(5, 0, 5) };
        PlanReportExporter.ExportCsv(optionB, csv);
        Check(ReadCsv(csv).All(r => r["同步方式"].Contains("手动确认") && r["可自动同步"] == "0" &&
            r["需手动选择"] == "4" && r["已拦截"] == "1"),
            "手动确认时全部需手动选择");

        var readOnly = plan with { Items = [plan.Items[0], plan.Items[2]], RealWriteSupported = false };
        PlanReportExporter.ExportCsv(readOnly, csv);
        PlanReportExporter.ExportMarkdown(readOnly, md);
        var readOnlyRows = ReadCsv(csv);
        Check(readOnlyRows.All(r => r["写入方式"] == "仅查看对比（暂不支持写入）" && r["处理方式"] == "仅查看对比（暂不支持写入）" &&
            r["可自动同步"] == "0" && r["需手动选择"] == "0") &&
            readOnlyRows[1]["画面使用情况"].Contains("报警 | 列表") && !readOnlyRows[1]["画面使用情况"].Contains("强制执行") &&
            !File.ReadAllText(md).Contains("强制执行"), "仅查看的报告保留使用位置，不提示执行");

        const string orphanAction = "ORPHAN_HMI_VARIABLE";
        var orphan = new DiffItem
        {
            Action = orphanAction, ItemId = "o1", ExecutionTier = "require_confirm", HmiVarName = "备用温度",
            HmiReferences = [], ReferenceChecked = true, Reason = "未绑定设备", CleanupMode = "delete_variable"
        };
        var cleanup = plan with
        {
            Summary = new(4, 0, 4),
            Items =
            [
                orphan,
                orphan with { ItemId = "o2", HmiVarName = "锁定别名", AliasLocked = true,
                    OldSymbolicPath = "工艺.旧温度", SymbolicPath = "锁定别名", HmiReferences = ["温区 | 报警"] },
                orphan with { ItemId = "o3", HmiVarName = "缺失引用清单", HmiReferences = null, ReferenceChecked = null },
                orphan with { ItemId = "o4", HmiVarName = "旧温度", ReferenceChecked = false, ScanComplete = false,
                    Reason = "未绑定设备；引用扫描不完整，存在未覆盖区域" }
            ]
        };
        PlanReportExporter.ExportCsv(cleanup, csv);
        PlanReportExporter.ExportMarkdown(cleanup, md);
        var cleanupRows = ReadCsv(csv);
        Check(cleanupRows.Count == 4 && cleanupRows.All(r => r["修改内容"] == "清理多余变量" && !r.ContainsKey("动作代码") &&
            r["变更统计"] == "清理多余变量 4" && r["可自动同步"] == "2" && r["需手动选择"] == "2" && r["已拦截"] == "0"),
            "清理多余变量动作与统计");
        Check(cleanupRows.All(r => r["新 PLC 路径"] == "") && cleanupRows[0]["旧 PLC 路径"] == "" &&
            cleanupRows[1]["旧 PLC 路径"] == "工艺.旧温度", "清理多余变量无新 PLC 路径");
        Check(cleanupRows[0]["触摸屏变量名"] == "备用温度" && cleanupRows[0]["是否拦截"] == "否" &&
            cleanupRows[0]["处理方式"] == "可自动同步" && cleanupRows[0]["拦截原因"] == "",
            "确认画面未用到后可自动同步，兼容旧版同步建议");
        Check(cleanupRows[1]["触摸屏变量名"] == "锁定别名" && cleanupRows[1]["名称状态"].Contains("已锁定") &&
            cleanupRows[1]["画面使用情况"].Contains("温区 | 报警") && cleanupRows[1]["画面使用情况"].Contains("勾选后将强制执行"),
            "多余变量的名称与画面使用提醒");
        Check(cleanupRows.Skip(1).All(r => r["是否拦截"] == "否" && r["拦截原因"] == "") &&
            cleanupRows[2]["画面使用情况"] == "未提供画面使用情况" && cleanupRows[3]["画面使用情况"] == "画面未用到" &&
            cleanupRows[3]["变更原因"] == Display.Friendly("未绑定设备"), "保留实际变更依据，忽略旧版提示");
        var cleanupText = File.ReadAllText(md);
        Check(cleanupText.Contains("清理多余变量 4") &&
            cleanupText.Contains("清理多余变量 | — | — | 备用温度"),
            "Markdown 多余变量统计与空路径");
        Check(cleanupText.Contains("工艺.旧温度 | — | 锁定别名") && cleanupText.Contains("温区 \\| 报警") &&
            cleanupText.Contains("勾选后将强制执行") && cleanupText.Contains("未提供画面使用情况") &&
            !cleanupText.Contains("引用扫描") && !cleanupText.Contains("未覆盖区域"),
            "Markdown 多余变量的名称、画面与使用情况");
        Check(cleanupRows.All(r => r["同步说明"] == "仅删除触摸屏变量" && r["具体操作"] == r["同步说明"]) &&
            cleanupText.Contains("仅删除触摸屏变量") && !cleanupText.Contains("同时删除") &&
            cleanupRows[0]["变更原因"] == Display.Friendly(orphan.Reason), "两种报告都列明只删除变量的清理范围与原因");

        const string ownPath = "MCGS.设备窗口.加热炉";
        const string otherPath = "MCGS.设备窗口.加热炉备用";
        var byDevice = ReviewRow.ForDevice(plan with
        {
            Items =
            [
                orphan with { HmiReferences = [ownPath], ScanComplete = false },
                plan.Items[2] with { HmiReferences = [ownPath, "温控画面", otherPath] }
            ]
        }, "加热炉", ["加热炉"]);
        PlanReportExporter.ExportCsv(byDevice, csv);
        PlanReportExporter.ExportMarkdown(byDevice, md);
        var deviceRows = ReadCsv(csv);
        Check(deviceRows.Count == 2 && deviceRows.All(r => r["本设备连接"] == ownPath &&
            r["画面或脚本正在使用"] == "1" && r["可自动同步"] == "1" && r["需手动选择"] == "1") &&
            deviceRows[0]["画面使用情况"] == "画面未用到" && deviceRows[0]["处理方式"] == "可自动同步",
            "本设备连接独立列示，报告只统计其他使用位置");
        Check(deviceRows[1]["画面使用情况"].Contains("画面或脚本用到 2 处") && deviceRows[1]["画面使用情况"].Contains(otherPath) &&
            deviceRows[1]["画面使用情况"].Contains("温控画面") && deviceRows[1]["画面使用情况"].Contains("勾选后将强制执行"),
            "CSV 仅扣除完整路径匹配的绑定");
        var deviceText = File.ReadAllText(md);
        Check(deviceText.Contains("本设备连接") && deviceText.Contains("画面未用到 | " + ownPath) &&
            deviceText.Contains("画面或脚本用到 2 处") && deviceText.Contains(otherPath) && deviceText.Contains("温控画面"),
            "Markdown 同时保留原始绑定路径与画面位置");

        const string ambiguous = "MCGS.设备窗口.TCP.Dev.2";
        var flat = plan.Items[2] with { ItemId = "flat", HmiReferences = [ambiguous], ExecutionTier = "auto_apply" };
        var bySegments = ReviewRow.ForDevice(plan with
        {
            Items =
            [
                flat,
                flat with { ItemId = "other-parent", ReferenceDevicePaths = [["TCP.Dev", "2"]] },
                flat with { ItemId = "own", ReferenceDevicePaths = [["TCP", "Dev", "2"]] }
            ]
        }, "2", ["TCP", "Dev", "2"]);
        PlanReportExporter.ExportCsv(bySegments, csv);
        PlanReportExporter.ExportMarkdown(bySegments, md);
        var segmentRows = ReadCsv(csv);
        Check(segmentRows.Count == 3 && segmentRows.All(r => r["可自动同步"] == "1" &&
            r["需手动选择"] == "2" && r["画面或脚本正在使用"] == "2") &&
            segmentRows[2]["本设备连接"] == ambiguous && segmentRows[2]["画面使用情况"] == "画面未用到" &&
            segmentRows[2]["处理方式"] == "可自动同步", "CSV 仅统计分段完全匹配的结构化引用为本设备连接");
        var segmentLines = File.ReadAllLines(md).Select(line => System.Net.WebUtility.HtmlDecode(line)).ToArray();
        Check(segmentLines.Single(line => line.EndsWith(" | own |", StringComparison.Ordinal))
            .Contains($"画面未用到 | {ambiguous} |"), "Markdown 将结构化匹配的路径单列为本设备连接");
        foreach (string id in new[] { "flat", "other-parent" })
        {
            var entry = segmentRows.Single(r => r["变更编号"] == id);
            Check(entry["本设备连接"] == "" && entry["处理方式"].Contains("需手动选择") &&
                entry["画面使用情况"].Contains(ambiguous) && entry["画面使用情况"].Contains(ReviewRow.ForceNotice) &&
                segmentLines.Single(line => line.EndsWith($" | {id} |", StringComparison.Ordinal))
                    .Contains($" | {entry["画面使用情况"]} | — |"),
                $"CSV 和 Markdown 保留多段扁平引用或其他父设备的同名引用及手选提醒（{id}）");
        }

        var shared = plan.Items[2] with
        {
            CleanupMode = "delete_channel_and_variable", HmiReferences = [], HmiVarName = "共享温度",
            ApprovedChannelPaths = ["A.Blocks.DB.X", "A.Blocks.DB.Y"]
        };
        var channels = ReviewRow.ForDevice(plan with
        {
            Items =
            [
                shared,
                shared with { ItemId = "subset", BoundChannels = ["=通道|甲", "通道乙"],
                    ApprovedChannelPaths = ["=通道|甲"], HmiReferences = [ambiguous] },
                shared with { ItemId = "legacy", BoundChannels = ["通道丙"], ApprovedChannelPaths = null,
                    CleanupMode = "review_only", Reason = "旧计划仅供审阅" },
                orphan with { BoundChannels = [], ApprovedChannelPaths = [] },
                shared with { ItemId = "empty", ApprovedChannelPaths = [] },
                shared with { ItemId = "bound", BoundChannels = ["通道丁"], ApprovedChannelPaths = null, CleanupMode = null },
                shared with { ItemId = "old", ApprovedChannelPaths = null }
            ]
        }, "2", ["TCP.Dev", "2"]);
        PlanReportExporter.ExportCsv(channels, csv);
        PlanReportExporter.ExportMarkdown(channels, md);
        var channelRows = ReadCsv(csv);
        Check(channelRows[0]["关联设备通道"] == "未提供通道清单" &&
            channelRows[0]["获批通道路径"] == "A.Blocks.DB.X、A.Blocks.DB.Y" &&
            channelRows[1]["关联设备通道"] == "'=通道|甲、通道乙" && channelRows[1]["获批通道路径"] == "'=通道|甲",
            "CSV 独立导出所有关联通道和获批路径，保持公式转义");
        Check(channelRows[1]["本设备连接"] == "" && channelRows[1]["画面使用情况"].Contains(ambiguous) &&
            !channelRows[1]["画面使用情况"].Contains("通道乙") && channelRows[1]["处理方式"].Contains("需手动选择"),
            "带点号的父链无法核实，保留使用位置，通道清单不混入引用列");
        Check(channelRows[2]["关联设备通道"] == "通道丙" && channelRows[2]["获批通道路径"] == "未提供获批路径" &&
            channelRows[3]["关联设备通道"] == "无关联通道" && channelRows[3]["获批通道路径"] == "无获批路径",
            "CSV 区分旧计划缺失与显式空清单");
        var channelText = File.ReadAllText(md);
        var lines = channelText.Split('\n', StringSplitOptions.TrimEntries);
        string[] expectedNotes = ["同时删除获批通道和触摸屏变量", "同时删除获批通道和触摸屏变量",
            "仅供审阅，请核对清理范围", "仅删除触摸屏变量", "无获批通道，请核对清理范围",
            uncertainCleanup, "可能同时删除设备通道和触摸屏变量，请核对获批范围"];
        Check(channelRows.Select(r => r["具体操作"]).SequenceEqual(expectedNotes) &&
            channelRows.Select(r => r["同步说明"]).SequenceEqual(expectedNotes) &&
            channelRows.All(r => lines.Single(line => line.EndsWith($" | {r["变更编号"]} |", StringComparison.Ordinal))
                .Contains($" | {r["同步说明"]} |")),
            "清理说明按获批、仅审阅、仅变量、无获批、仅关联和旧版明确连删区分，两份报告逐行一致");
        Check(channelText.Contains("关联设备通道 | 获批通道路径 | 画面使用情况") &&
            channelText.Contains("未提供通道清单 | A.Blocks.DB.X、A.Blocks.DB.Y |") &&
            channelText.Contains("=通道\\|甲、通道乙 | =通道\\|甲 |") && channelText.Contains(ambiguous) &&
            channelText.Contains("通道丙 | 未提供获批路径 |") && channelText.Contains("无关联通道 | 无获批路径 |"),
            "Markdown 分列保留清单范围、特殊字符、未知和空值");

        string[] actions = ["ADD", "UPDATE_METADATA", "UPDATE_ACCESS", "RENAME_CANDIDATE", "UPDATE_TYPE",
            "DELETE", "VISIBILITY_REVOKED", orphanAction];
        var allActions = plan with
        {
            Summary = new(8, 8, 0),
            Items = actions.Select(action => new DiffItem
            {
                ItemId = action, Action = action, HmiReferences = [], ExecutionTier = "auto_apply"
            }).ToArray()
        };
        PlanReportExporter.ExportCsv(allActions, csv);
        var automatic = ReadCsv(csv);
        Check(automatic.Count == 8 && automatic.All(r => r["可自动同步"] == "8" && r["处理方式"] == "可自动同步" &&
            r["是否拦截"] == "否" && r["画面使用情况"] == "画面未用到"), "画面未用到时八类操作均可自动同步");
        PlanReportExporter.ExportCsv(allActions with { Policy = "option_b" }, csv);
        Check(ReadCsv(csv).All(r => r["可自动同步"] == "0" && r["需手动选择"] == "8" && r["是否拦截"] == "否"),
            "手动确认时不自动同步");

        string nativeName = "设备0_PLC_Blocks_数据块_1_" + new string('温', 110);
        var nativePlan = plan with { Items = [plan.Items[0] with { HmiVarName = nativeName }] };
        PlanReportExporter.ExportCsv(nativePlan, csv);
        PlanReportExporter.ExportMarkdown(nativePlan, md);
        var nativeRow = ReadCsv(csv).Single();
        Check(nativeRow["触摸屏变量名"] == nativeName && nativeRow["是否拦截"] == "否" &&
            nativeRow["可自动同步"] == "1" && File.ReadAllText(md).Contains(nativeName),
            "CSV 和 Markdown 完整保留原厂设备前缀及长名称");

        const string tooLong = "变量名超过 McgsPro 在线模式的 62 字节限制";
        const string duplicate = "与既有实时库变量重名";
        const string protectedChannel = "跨设备通道不可编辑，请核对受保护设备";
        const string usage = "page=温区画面 / control=当前温度";
        var rename = plan.Items[1] with { ItemId = "r1", AliasLocked = false, HmiReferences = [usage] };
        var strict = plan with
        {
            ExecutionMode = "offline_mcs", Summary = new(6, 0, 6),
            Items =
            [
                rename,
                plan.Items[1],
                new() { ItemId = "a1", Action = "ADD", ExecutionTier = "require_confirm",
                    SymbolicPath = new string('温', 32), CleanupMode = "name_conflict", Reason = tooLong },
                new() { ItemId = "a2", Action = "ADD", ExecutionTier = "require_confirm",
                    SymbolicPath = "急停", HmiVarName = "急停", CleanupMode = "name_conflict", Reason = duplicate },
                orphan with { ItemId = "o5", BoundChannels = ["=设备0", "设备1 | 温度"], Blocked = true,
                    CleanupMode = "review_only", Reason = protectedChannel },
                orphan with { ItemId = "o6", HmiVarName = "系统时间", IsSystem = true, HmiReferences = ["时钟画面"] }
            ]
        };
        PlanReportExporter.ExportCsv(strict, csv);
        PlanReportExporter.ExportMarkdown(strict, md);
        var decisions = ReadCsv(csv);
        var review = File.ReadAllText(md);
        Check(decisions[0]["同步说明"].Contains("同步修改触摸屏变量名") && decisions[0]["是否拦截"] == "否" &&
            decisions[0]["画面使用情况"].Contains("勾选后将强制执行") &&
            decisions[0]["画面使用情况"].Contains(Display.ReferenceLocation(usage)) && review.Contains("温区画面") &&
            review.Contains(decisions[0]["同步说明"]), "离线改名默认更新触摸屏名称，画面用到时允许手动选择");
        Check(decisions[1]["同步说明"].Contains("保留") && decisions[1]["是否拦截"] == "否",
            "锁定别名仅允许更改通道");
        Check(decisions.Skip(2).Take(2).All(r => r["同步说明"].Contains("变量名冲突") &&
            r["是否拦截"] == "是" && r["拦截原因"].Length > 0 && r["可自动同步"] == "0") &&
            decisions[2]["变更原因"] == Display.Friendly(tooLong) && decisions[3]["变更原因"] == Display.Friendly(duplicate),
            "变量名冲突时说明原因并禁止自动同步");
        Check(review.Contains("变量名冲突") && review.Contains(Display.Friendly(tooLong)) && review.Contains(Display.Friendly(duplicate)) &&
            decisions[2]["触摸屏变量名"] == "" && decisions[3]["触摸屏变量名"] == "急停",
            "Markdown 明示冲突，导出不拼接哈希别名");
        Check(decisions[4]["关联设备通道"] == "'=设备0、设备1 | 温度" && review.Contains("设备1 \\| 温度") &&
            decisions[4]["画面使用情况"] == "画面未用到" &&
            decisions[4]["是否拦截"] == "是" && decisions[4]["拦截原因"].Contains(Display.Friendly(protectedChannel)) &&
            review.Contains(Display.Friendly(protectedChannel)), "跨设备拦截原因、关联通道和公式转义");
        Check(decisions[5]["是否拦截"] == "是" && decisions[5]["拦截原因"].Contains("系统变量") &&
            decisions[5]["画面使用情况"].Contains("时钟画面") && !decisions[5]["画面使用情况"].Contains("强制执行"),
            "画面正在使用受保护的系统变量时仍禁止同步");
        var modes = new Dictionary<string, string> { [rename.ItemId] = "keep_hmi_alias", ["i2"] = "cascade_rename" };
        PlanReportExporter.ExportCsv(strict, csv, modes);
        PlanReportExporter.ExportMarkdown(strict, md, modes);
        var changed = ReadCsv(csv);
        Check(changed[0]["同步说明"].Contains("保留") && changed[0]["是否拦截"] == "否" &&
            changed[1]["同步说明"] == decisions[1]["同步说明"] && File.ReadAllText(md).Contains(changed[0]["同步说明"]),
            "导出保留工程师改名选择，拒绝绕开别名锁定");

        var empty = optionB with { Items = [], Summary = new(0, 0, 0) };
        PlanReportExporter.ExportCsv(empty, csv);
        PlanReportExporter.ExportMarkdown(empty, md);
        var zero = ReadCsv(csv).Single();
        Check(zero["变更总数"] == "0" && zero["变更统计"] == "无变更" && zero["变更编号"].Length == 0 &&
            zero["获批通道路径"] == "", "CSV 无变更");
        Check(File.ReadAllText(md).Contains("无变更") && !File.ReadAllText(md).Contains("DB.旧"), "Markdown 无变更");
        var previous = File.ReadAllBytes(csv);
        try
        {
            PlanReportExporter.ExportCsv(plan with { RunId = "\uD800" }, csv);
            throw new InvalidDataException("未拒绝无效 UTF-16。");
        }
        catch (EncoderFallbackException)
        {
            Check(previous.SequenceEqual(File.ReadAllBytes(csv)), "编码失败后旧报告应保持完整");
        }
        if (OperatingSystem.IsWindows())
        {
            bool denied = false;
            using (File.Open(csv, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            {
                try { PlanReportExporter.ExportCsv(plan, csv); }
                catch (Exception ex) when (ex is UnauthorizedAccessException or IOException) { denied = true; }
            }
            Check(denied && previous.SequenceEqual(File.ReadAllBytes(csv)), "持续占用时拒绝替换，原报告保持完整");
            PlanReportExporter.ExportCsv(plan, csv);
            Check(bytes.SequenceEqual(File.ReadAllBytes(csv)), "解除占用后完整导出");
        }
        Check(dir.EnumerateFiles().Count() == 2, "写入结束未遗留临时文件");
        File.Delete(csv);
        File.Delete(md);
        dir.Delete();
        return count;
    }

    // Use a separate, built-in delimited text reader so a quoting defect cannot pass by symmetry.
    private static List<Dictionary<string, string>> ReadCsv(string path)
    {
        using var reader = new TextFieldParser(path, Encoding.UTF8)
        {
            HasFieldsEnclosedInQuotes = true, TrimWhiteSpace = false
        };
        reader.SetDelimiters(",");
        var headers = reader.ReadFields()!;
        var result = new List<Dictionary<string, string>>();
        while (!reader.EndOfData)
        {
            var fields = reader.ReadFields()!;
            if (fields.Length != headers.Length) throw new InvalidDataException("CSV 列数不匹配。");
            result.Add(headers.Zip(fields).ToDictionary(p => p.First, p => p.Second));
        }
        return result;
    }
}
