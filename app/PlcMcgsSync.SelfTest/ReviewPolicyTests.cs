using System;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using PlcMcgsSync.App;

namespace PlcMcgsSync.SelfTest;

internal static class ReviewPolicyTests
{
    public static async Task<(int Checks, int Exchanges)> RunAsync()
    {
        int checks = 0;
        void Check(bool ok, string description)
        {
            if (!ok) throw new InvalidOperationException("同步审核规则校验失败 · " + description);
            ++checks;
        }
        static SyncPlan Plan(params DiffItem[] items) =>
            new("run", "b", "option_a", "t", new(items.Length, 0, items.Length), items) { HmiMode = "offline_mcs" };
        void Rejected(SyncPlan before, SyncPlan latest, ApplyRequest request, string cause)
        {
            try { ReviewRow.CheckSelection(before, latest, request); }
            catch (InvalidOperationException ex) { Check(ex.Message.Contains(cause), cause); return; }
            throw new InvalidOperationException("未拦截变更 · " + cause);
        }

        var rename = new DiffItem
        {
            ItemId = "r", Action = "RENAME_CANDIDATE", ExecutionTier = "require_confirm",
            HmiVarName = "数据块_1_温度", SymbolicPath = "数据块_1.温度设定", OldSymbolicPath = "数据块_1.温度"
        };
        var row = new ReviewRow(rename, true, false);
        Check(row.Modes.Select(m => m.Value).SequenceEqual(["同步修改触摸屏变量名", "保留触摸屏原名"]) &&
            row.Modes.Select(m => m.Key).SequenceEqual(["cascade_rename", "keep_hmi_alias"]),
            "改名方式显示中文，提交值保持不变");
        Check(!row.Selected && row.RenameMode == "cascade_rename" && row.Modes[0].Key == row.RenameMode &&
            row.VariableDisplay == "数据块_1_温度 → 由触摸屏软件命名" && row.RenameDescription.Contains("由触摸屏软件命名") &&
            row.Path == "数据块_1.温度 → 数据块_1.温度设定" && row.CanChangeRename, "同步修改触摸屏变量名时保留新旧 PLC 路径，目标名交由触摸屏软件生成");
        row.Selected = true;
        var execute = ReviewRow.Request("run", [row], false);
        Check(execute.RenameModes["r"] == "cascade_rename" && !execute.DryRun, "勾选后同步修改触摸屏变量名");
        row.RenameMode = "keep_hmi_alias";
        var keep = ReviewRow.Request("run", [row], true);
        Check(keep.RenameModes["r"] == "keep_hmi_alias" && row.VariableDisplay == rename.HmiVarName &&
            row.RenameDescription.Contains("保留触摸屏原名") && keep.DryRun, "工程师主动保留触摸屏原名");
        var locked = rename with { AliasLocked = true, HmiReferences = [] };
        var protectedRow = new ReviewRow(locked, true, false) { RenameMode = "cascade_rename" };
        Check(!protectedRow.Safe && !protectedRow.Selected && protectedRow.Available, "名称锁定后仅可手动勾选");
        protectedRow.Selected = true;
        Check(!protectedRow.CanChangeRename && protectedRow.Modes.Length == 1 && protectedRow.VariableDisplay == locked.HmiVarName &&
            ReviewRow.Request("run", [protectedRow], false).RenameModes["r"] == "keep_hmi_alias", "名称已锁定时不能改名");
        Rejected(Plan(rename), Plan(locked), execute, "锁定");
        var used = rename with { HmiReferences = ["首页/文字框", "配方/历史温度"] };
        var offline = new ReviewRow(used, true, false, "offline_mcp");
        Check(!offline.Blocked && !offline.Selected && offline.CanChangeRename && offline.Available &&
            offline.Impact.Contains("画面或脚本用到 2 处，勾选后将强制执行") &&
            offline.Impact.Contains("首页/文字框") && offline.Impact.Contains("配方/历史温度"),
            "离线时显示画面使用数量、风险与具体位置");
        const string rawLocation = "page=温控画面 / control=当前温度";
        string location = Display.ReferenceLocation(rawLocation);
        var locationRow = new ReviewRow(used with { HmiReferences = [rawLocation] }, true, false);
        Check(locationRow.Item.HmiReferences is [rawLocation] && locationRow.ReferenceCount == 1 &&
            locationRow.ReferenceLines.Single().Contains(location) && locationRow.Impact.Contains(location) &&
            locationRow.DetailText.Contains(location) && !locationRow.Selected,
            "使用位置只在显示时转换，保留原始判断依据");
        offline.Selected = true;
        offline.RenameMode = "keep_hmi_alias";
        Check(offline.Selected && !offline.Blocked, "切换为仅改通道保留手动勾选");
        offline.RenameMode = "cascade_rename";
        var forcedRename = ReviewRow.Request("run", [offline], false);
        Check(offline.Selected && forcedRename.RenameModes["r"] == ReviewRow.Cascade, "画面正在使用时允许手选改名");
        ReviewRow.CheckSelection(Plan(rename), Plan(used), execute);
        ReviewRow.CheckSelection(Plan(used), Plan(used with { HmiReferences = ["其他画面"] }), forcedRename);
        ReviewRow.CheckSelection(Plan(used), Plan(used), keep);
        Check(new ReviewRow(used, true, false, "online_stu").Available, "在线同样允许手选改名");
        Rejected(Plan(rename), Plan(rename with { OldSymbolicPath = "其他温度" }), execute, "已选变量发生变化");
        Rejected(Plan(rename), Plan(rename), execute with { RenameModes = [] }, "改名方式");

        foreach (string action in new[] { "ADD", "UPDATE_METADATA", "UPDATE_ACCESS", "UPDATE_TYPE",
                     "RENAME_CANDIDATE", "DELETE", "VISIBILITY_REVOKED", "ORPHAN_HMI_VARIABLE" })
        {
            var empty = new DiffItem
            {
                ItemId = "id", Action = action, HmiVarName = "温度", HmiReferences = [],
                ScanComplete = false, ReferenceChecked = false, RequiresReferenceCheck = true,
                Blocked = true, BlockedByReferences = true,
                ExecutionTier = "require_confirm", Reason = "缺少完整引用记录，无法安全删除"
            };
            var safe = new ReviewRow(empty, true, false);
            Check(safe.Safe && safe.Selected && safe.Available && !safe.Blocked && safe.Impact == "画面未用到",
                action + " 明确空清单优先于旧引用扫描标记");
            var auto = ReviewRow.Request("run", [safe], false);
            var unscanned = empty with { HmiReferences = null, ExecutionTier = "auto_apply" };
            foreach (var source in new[] { empty, unscanned })
            {
                var reviewOnly = source with { CleanupMode = "review_only" };
                var review = new ReviewRow(reviewOnly, true, false);
                review.SetAutoSelection(true);
                Check(review is { Available: true, Safe: false, Selected: false },
                    action + " 仅供审阅不因空清单或旧协议自动执行标记而默认勾选");
                Rejected(Plan(empty), Plan(reviewOnly), auto, "仅供审阅");
            }
            var unknown = new ReviewRow(unscanned, true, false);
            bool inherited = action is "ADD" or "UPDATE_METADATA" or "UPDATE_ACCESS";
            Check(unknown.Available && unknown.Safe == inherited && unknown.Selected == inherited &&
                unknown.Impact.Contains("未提供"), action + " 未提供清单和明确空清单区分");
            unknown.Selected = true;
            Check(unknown.Selected, action + " 缺少扫描允许手选");
            ReviewRow.CheckSelection(Plan(empty), Plan(unscanned), auto);
            Check(!new ReviewRow(unscanned with { ExecutionTier = "require_confirm" }, true, false).Selected,
                action + " 旧待确认项缺少清单不能静默执行");
            var affected = empty with { ItemId = "other", HmiReferences = ["首页/告警"] };
            var manualRow = new ReviewRow(affected, true, false);
            manualRow.SetAutoSelection(true);
            Check(manualRow.HasReferences && manualRow.Available && !manualRow.Selected && !manualRow.Safe &&
                manualRow.ReferenceLines.Single().Contains("首页/告警") && manualRow.Impact.Contains(ReviewRow.ForceNotice),
                action + " 画面正在使用时仅允许手动选择");
            Check(ReviewRow.Request("run", [safe, manualRow], false).ItemIds is ["id"],
                action + " 默认提交排除画面正在使用的变量");
            safe.Selected = false;
            manualRow.Selected = true;
            var forced = ReviewRow.Request("run", [safe, manualRow], false);
            Check(forced.ItemIds is ["other"] && !safe.Selected && !forced.DryRun, action + " 单项手选不影响其他复选框");
            ReviewRow.CheckSelection(Plan(affected), Plan(affected with { HmiReferences = null }), forced);
            var changedRef = affected with { ItemId = "id" };
            Rejected(Plan(empty), Plan(changedRef), auto, "手动勾选");
            var refreshed = new ReviewRow(changedRef, true, false) { Selected = true };
            ReviewRow.CheckSelection(Plan(changedRef), Plan(changedRef), ReviewRow.Request("run", [refreshed], false));
            var allManual = new ReviewRow(empty, true, true);
            Check(!allManual.Selected && !allManual.Safe && allManual.Available, action + " 手动确认时始终需要人工勾选");
            var readOnly = new ReviewRow(empty, false, false) { Selected = true };
            Check(!readOnly.Available && !readOnly.Selected && readOnly.Safe, action + " 只读仍能统计安全项但不能选中");
            var readOnlyRef = new ReviewRow(affected, false, false);
            Check(readOnlyRef.Impact.Contains("首页/告警") && !readOnlyRef.Impact.Contains(ReviewRow.ForceNotice),
                action + " 仅查看时显示使用位置且不提示强制执行");
        }

        var ordinary = new DiffItem { ItemId = "x", Action = "DELETE", HmiVarName = "普通温度", HmiReferences = [] };
        const string deviceName = "加热炉A";
        const string ownPath = "MCGS.设备窗口." + deviceName;
        const string otherPath = "MCGS.设备窗口.加热炉B";
        var ownOnly = ordinary with
        {
            HmiReferences = [ownPath], BlockedByReferences = true, ScanComplete = false,
            Reason = "PLC 变量已删除；引用扫描不完整，存在未覆盖区域"
        };
        var original = Plan(ownOnly);
        var ownPlan = ReviewRow.ForDevice(original, deviceName, [deviceName]);
        var self = new ReviewRow(ownPlan.Items.Single(), true, false);
        Check(self.OwnDeviceBinding && self.OwnDevicePath == ownPath && !self.HasReferences &&
            self.Safe && self.Selected && self.Available && self.ReferenceCount == 0 &&
            self.StatusLabel.Contains("仅连接本设备") && self.ReferenceLines.Single().Contains(ownPath) &&
            self.ReferenceLines.Single().Contains("本设备连接"), "单段扁平引用精确匹配顶层设备时可同步删除且保留原始位置");
        Check(self.ChangeReason == Display.Friendly("PLC 变量已删除") && !self.Reason.Contains("引用扫描") &&
            self.DetailText.Contains(ownPath) && !self.DetailText.Contains("未覆盖") &&
            !self.DetailText.Contains(ReviewRow.ForceNotice) && self.Reason.Contains("请核对获批范围") &&
            !self.Reason.Contains("同时删除"), "本设备连接不代表已获批删除通道");
        Check(original.Items[0].HmiReferences is [ownPath] && ownPlan.Items[0].HmiReferences is [] &&
            ownPlan.Summary is { AutoApplyCount: 1, RequireConfirmCount: 0 } &&
            ReferenceEquals(ReviewRow.ForDevice(ownPlan, deviceName, [deviceName]), ownPlan), "不改原始计划且可重复规范化");
        Check(!new ReviewRow(ownPlan.Items[0], true, true).Selected &&
            !new ReviewRow(ownPlan.Items[0], false, false).Available,
            "本设备连接仍遵循手动确认和只读限制");
        foreach (var unresolved in new string?[] { null, "", "  ", "加热炉", "加热炉B" })
        {
            var restored = ReviewRow.ForDevice(ownPlan, unresolved, [deviceName]);
            var retained = new ReviewRow(restored.Items[0], true, false);
            Check(retained.HasReferences && !retained.Selected && !retained.OwnDeviceBinding &&
                retained.ReferenceLines.Single().Contains(ownPath) && restored.Summary.AutoApplyCount == 0,
                "缺失或不匹配的设备名保留原始位置");
        }
        Check(ReviewRow.ForDevice(ownPlan, deviceName).Items[0].HmiReferences is [ownPath],
            "顶层设备也需要明确的完整路径，缺少路径时恢复原始引用");
        const string firstPort = "MCGS.设备窗口.机架A.COM1.PLC";
        const string secondPort = "MCGS.Device_Window.机架A.COM2.PLC";
        var portItem = ordinary with { HmiReferences = [secondPort], BlockedByReferences = true };
        var singlePort = Plan(portItem with { ReferenceDevicePaths = [["机架A", "COM2", "PLC"]] });
        string[]?[] unresolvedPaths = [null, [], ["PLC"], ["COM2", "PLC"], ["机架A", "COM1", "PLC"], ["机架B", "COM2", "PLC"]];
        foreach (var path in unresolvedPaths)
        {
            var retained = new ReviewRow(ReviewRow.ForDevice(singlePort, "PLC", path).Items[0], true, false);
            Check(!retained.OwnDeviceBinding && !retained.Selected && retained.Item.HmiReferences is [secondPort] &&
                retained.Impact.Contains(secondPort), "计划仅见一台同名设备，缺失或不同的父链也不能推断为本设备");
        }
        var malformed = Plan(ordinary with { HmiReferences = ["MCGS.Devices.机架A. .PLC", "MCGS.Dev_ices.机架A.COM2.PLC"] });
        Check(ReferenceEquals(malformed, ReviewRow.ForDevice(malformed, "PLC", ["机架A", " ", "PLC"])) &&
            ReferenceEquals(malformed, ReviewRow.ForDevice(malformed, "PLC", ["机架A", "COM2", "PLC"])),
            "空白父节点和未知窗口名称都不能作为本设备的证据");
        const string screen = "MCGS.画面.机架A.COM1.PLC";
        const string flatSecondPort = "MCGS.设备窗口.机架A.COM2.PLC";
        var ports = Plan(ordinary with
        {
            HmiReferences = [firstPort, "未知引用", secondPort, flatSecondPort, screen],
            ReferenceDevicePaths = [["机架A", "COM1", "PLC"], null, ["机架A", "COM2", "PLC"], null, null]
        });
        var onFirst = ReviewRow.ForDevice(ports, "plc", ["机架A", "com1", "PLC"]);
        var onSecond = ReviewRow.ForDevice(onFirst, "PLC", ["机架A", "COM2", "PLC"]);
        Check(onFirst.Items[0].HmiReferences is ["未知引用", secondPort, flatSecondPort, screen] &&
            onSecond.Items[0].HmiReferences is [firstPort, "未知引用", flatSecondPort, screen] &&
            ReviewRow.ForDevice(onSecond, "PLC", []).Items[0].HmiReferences is
                [firstPort, "未知引用", secondPort, flatSecondPort, screen],
            "切换同名设备按原始下标排除结构化匹配项，保留其他父设备、未知引用、多段扁平引用和画面的顺序");
        const string dottedLocation = "MCGS.设备窗口.TCP.Dev.2";
        var dottedItem = ordinary with
        {
            HmiReferences = [dottedLocation], BlockedByReferences = true, ExecutionTier = "auto_apply"
        };
        var dotted = Plan(dottedItem) with { Summary = new(1, 1, 0) };
        var identical = Plan(dottedItem with
        {
            HmiReferences = [dottedLocation, dottedLocation, dottedLocation],
            ReferenceDevicePaths = [null, ["TCP", "Dev", "2"], ["TCP.Dev", "2"]]
        });
        var firstTarget = ReviewRow.ForDevice(identical, "2", ["TCP", "Dev", "2"]);
        var secondTarget = ReviewRow.ForDevice(firstTarget, "2", ["TCP.Dev", "2"]);
        foreach (var (view, ownIndex) in new[] { (firstTarget, 1), (secondTarget, 2) })
        {
            var mixedRow = new ReviewRow(view.Items.Single(), true, false);
            var lines = mixedRow.ReferenceLines;
            Check(mixedRow is { OwnDeviceBinding: true, ReferenceCount: 2, Selected: false, Safe: false } &&
                lines.Count(line => line.Contains("本设备连接")) == 1 && lines[ownIndex].Contains("本设备连接"),
                "相同文本的多条引用按原始位置标记本设备，扁平引用不得被连带排除");
        }
        string[][] ambiguousPaths = [["TCP", "Dev", "2"], ["TCP", "Dev.2"], ["TCP.Dev", "2"], ["TCP.Dev.2"]];
        foreach (var path in ambiguousPaths)
        {
            var flat = ReviewRow.ForDevice(dotted, path[^1], path);
            var retained = new ReviewRow(flat.Items.Single(), true, false);
            retained.SetAutoSelection(true);
            Check(retained is { OwnDeviceBinding: false, Safe: false, Selected: false, ReferenceCount: 1 } &&
                retained.Item.HmiReferences is [dottedLocation] && flat.Summary.AutoApplyCount == 0 &&
                retained.ReferenceLines.Single().Contains(dottedLocation) && retained.Impact.Contains(ReviewRow.ForceNotice),
                $"多段扁平引用不能证明目标分段 [{string.Join(", ", path)}]，保留原始位置并要求手选");

            var structured = Plan(dottedItem with { ReferenceDevicePaths = [path.ToArray()] });
            var matching = ReviewRow.ForDevice(structured, path[^1], path);
            var matched = new ReviewRow(matching.Items.Single(), true, false);
            Check(matched is { OwnDevicePath: dottedLocation, Safe: true, Selected: true, ReferenceCount: 0 } &&
                matching.Summary.AutoApplyCount == 1 && structured.Items[0].HmiReferences is [dottedLocation],
                $"结构化路径逐段匹配 [{string.Join(", ", path)}] 时仅排除本设备连接");
            foreach (var target in ambiguousPaths.Where(candidate => !candidate.SequenceEqual(path)))
            {
                var changed = ReviewRow.ForDevice(matching, target[^1], target);
                var mismatch = new ReviewRow(changed.Items.Single(), true, false);
                Check(mismatch is { OwnDeviceBinding: false, Safe: false, Selected: false, Item.HmiReferences: [dottedLocation] } &&
                    changed.Summary.AutoApplyCount == 0,
                    $"相同显示文本的设备从 [{string.Join(", ", path)}] 切换到 [{string.Join(", ", target)}] 后恢复引用");
            }
        }
        var ownPort = ReviewRow.ForDevice(singlePort, "PLC", ["机架A", "COM2", "PLC"]);
        var flatPort = ReviewRow.ForDevice(Plan(portItem), "PLC", ["机架A", "COM2", "PLC"]);
        Check(new ReviewRow(flatPort.Items.Single(), true, false) is
            { OwnDeviceBinding: false, Safe: false, Selected: false, Item.HmiReferences: [secondPort] },
            "多段扁平引用即使各段均不含点号且与目标一致，也不能排除");
        var portRequest = ReviewRow.Request("run", [new ReviewRow(ownPort.Items.Single(), true, false)], true);
        Rejected(ownPort, flatPort, portRequest, "手动勾选");
        var ambiguousPort = ReviewRow.ForDevice(ownPort, "PLC", ["机架A.COM2", "PLC"]);
        Check(ambiguousPort.Items.Single().HmiReferences is [secondPort] && ambiguousPort.Summary.AutoApplyCount == 0,
            "切换到含点号的父节点时从原始引用恢复风险提示及统计");
        Rejected(ownPort, ambiguousPort, portRequest, "手动勾选");
        var multiple = ownOnly with
        {
            HmiReferences = [otherPath, ownPath, "温控画面", ownPath + ".通道", ownPath + "1", "前缀" + ownPath, ownPath]
        };
        var mixed = ReviewRow.ForDevice(Plan(multiple), deviceName, [deviceName]);
        var actual = new ReviewRow(mixed.Items[0], true, false);
        Check(actual.HasReferences && !actual.Safe && !actual.Selected && actual.Available && actual.ReferenceCount == 5 &&
            actual.StatusLabel == "画面或脚本用到 5 处" && actual.Impact.Contains("用到 5 处") &&
            actual.DetailText.Contains("温控画面") && actual.DetailText.Contains(ReviewRow.ForceNotice) &&
            actual.ReferenceLines.Length == 7 && actual.ReferenceLines[1].Contains("本设备连接") &&
            actual.ReferenceLines[2].Contains("温控画面"), "精确排除自身设备，保留其他设备、画面、子路径与相似前后缀");
        var switched = ReviewRow.ForDevice(mixed, "加热炉B", ["加热炉B"]);
        Check(switched.Items[0].HmiReferences is { Length: 6 } remaining && remaining[0] == ownPath &&
            remaining[^1] == ownPath, "更换绑定设备从原始有序位置重新判断");
        var ownRequest = ReviewRow.Request("run", [self], false);
        ReviewRow.CheckSelection(ownPlan, ReviewRow.ForDevice(Plan(ownOnly), deviceName, [deviceName]), ownRequest);
        Rejected(ownPlan, mixed, ownRequest, "手动勾选");
        actual.Selected = true;
        ReviewRow.CheckSelection(mixed, mixed, ReviewRow.Request("run", [actual], false));
        var protectedSelf = ReviewRow.ForDevice(Plan(ownOnly with
        {
            Blocked = true, BlockedByReferences = false, Reason = "跨设备通道不可编辑；引用扫描不完整，存在未覆盖区域"
        }), deviceName, [deviceName]);
        var protectedDevice = new ReviewRow(protectedSelf.Items[0], true, false);
        Check(protectedDevice.Blocked && !protectedDevice.Selected &&
            protectedDevice.DetailText.Contains("不可编辑") && !protectedDevice.DetailText.Contains("未覆盖"),
            "清除旧扫描提示时保留真实设备保护");
        foreach (var (action, label) in new[]
        {
            ("ADD", "新增"), ("DELETE", "删除"), ("RENAME_CANDIDATE", "改名"), ("UPDATE_TYPE", "改类型"),
            ("UPDATE_METADATA", "改注释"), ("ORPHAN_HMI_VARIABLE", "清理多余变量"),
            ("VISIBILITY_REVOKED", "PLC 取消外部访问"), ("UPDATE_ACCESS", "改权限")
        })
        {
            var compact = new ReviewRow(ordinary with
            {
                Action = action, OldComment = "旧注释", NewComment = "新注释\r\n含换行",
                OldType = "Int", NewType = "Real", OldAccess = "RW", NewAccess = "RO"
            }, true, false);
            Check(compact.ShortAction == label && compact.ShortSummary.Length is > 0 and <= 37 &&
                !compact.ShortSummary.Contains('\n') && compact.StatusLabel == "画面未用到 · 可自动同步" &&
                compact.DetailText.Contains("旧注释 → 新注释 含换行") && !compact.DetailText.Contains('\n') &&
                compact.StatusInk != actual.StatusInk && compact.StatusTint != actual.StatusTint,
                action + " 紧凑动作、单行摘要和明细");
        }
        foreach (var name in new[] { "InputSTime", "inputetime", "InputUser1", "INPUTUSER2", "设备0_通讯状态",
                     "设备2通信状态" })
        {
            var system = new ReviewRow(ordinary with { HmiVarName = name, IsSystem = true }, true, false) { Selected = true };
            Check(new ReviewRow(ordinary with { HmiVarName = name }, true, false).Available,
                "用户命名与系统名称相似时按身份判定");
            Check(system.Blocked && !system.Safe && !system.Selected && !system.Available, name + " 系统变量保护");
        }
        Check(new ReviewRow(ordinary with { HmiVarName = "@A1" }, true, false).Available,
            "普通变量不能按名称前缀推断为系统变量");
        foreach (var target in new[]
        {
            ordinary with { IsSystem = true }, ordinary with { HasConflict = true },
            ordinary with { Action = "CONFLICT_HMI_DRIFT" }, ordinary with { Action = "UNKNOWN" },
            ordinary with { Blocked = true, Reason = "设备通道受保护", HmiReferences = ["首页"] }
        })
        {
            var denied = new ReviewRow(target, true, false) { Selected = true };
            Check(denied.Blocked && !denied.Available && !denied.Selected && !denied.Safe &&
                denied.ActionName != target.Action && denied.ShortAction != target.Action,
                "冲突、受保护或未知的变更不可勾选，显示中文说明");
        }

        foreach (string action in new[] { "ORPHAN_HMI_VARIABLE", "DELETE", "VISIBILITY_REVOKED" })
        {
            var cleanup = new DiffItem
            {
                ItemId = "d", Action = action, HmiVarName = "历史温度", HmiVarId = 42, ExecutionTier = "auto_apply",
                HmiReferences = [], ReferenceChecked = true, ScanComplete = true,
                BoundChannels = ["设备0/温度", "设备1/温度"], CleanupMode = "delete_channel_and_variable"
            };
            var linked = new ReviewRow(cleanup, true, false);
            Check(linked.Cleanup && linked.Selected && linked.Safe &&
                linked.Reason.Contains("可能同时删除设备通道和触摸屏变量") && linked.DetailText.Contains("请核对获批范围"),
                action + " 旧回执明确连删时保留风险提醒，缺少获批清单时不认定授权");
            foreach (var (source, expected) in new[]
            {
                (cleanup with { CleanupMode = null }, "可能涉及设备通道"),
                (cleanup with { ApprovedChannelPaths = [] }, "无获批通道"),
                (cleanup with { CleanupMode = "delete_variable" }, "仅删除触摸屏变量"),
                (cleanup with { CleanupMode = "review_only" }, "仅供审阅"),
                (cleanup with { CleanupMode = "review_only", ApprovedChannelPaths = ["设备0/温度"] }, "仅供审阅"),
                (cleanup with { CleanupMode = "delete_variable", ApprovedChannelPaths = ["设备0/温度"] }, "清理方式与获批路径不一致")
            })
            {
                var scoped = new ReviewRow(source, true, false);
                Check(new[] { scoped.Reason, scoped.ShortSummary, scoped.DetailText }
                    .All(text => text.Contains(expected) && !text.Contains("同时删除")) &&
                    (!scoped.Orphan || scoped.Path != "未连接 PLC 通道"),
                    $"{action} {expected}，关联记录本身不授权删除");
            }
            var request = ReviewRow.Request("run", [linked], false);
            Check(request.ItemIds is ["d"] && request.RenameModes.Count == 0, action + " 只提交当前所选项");
            var other = cleanup with { BoundChannels = ["设备0/温度", "设备2/温度"] };
            Rejected(Plan(cleanup), Plan(other), request, "通道");
            var approved = cleanup with { ApprovedChannelPaths = ["设备0/温度"] };
            Rejected(Plan(cleanup), Plan(approved), request, "获批通道路径");
            Rejected(Plan(approved), Plan(approved with { ApprovedChannelPaths = ["设备1/温度"] }), request, "获批通道路径");
            Rejected(Plan(approved), Plan(other with { ApprovedChannelPaths = approved.ApprovedChannelPaths }), request, "关联设备通道");
            Rejected(Plan(cleanup), Plan(cleanup with { CleanupMode = "delete_variable" }), request, "清理方式");
            var denied = cleanup with { Blocked = true, CleanupMode = "review_only", Reason = "跨设备通道不可编辑，设备1 驱动受保护" };
            var blocked = new ReviewRow(denied, true, false) { Selected = true };
            Check(!blocked.Selected && blocked.BlockReason.Contains(Display.Friendly(denied.Reason)), action + " 不可编辑通道拦截整项");
            Rejected(Plan(cleanup), Plan(denied), request, "设备1");
            Rejected(Plan(cleanup), Plan(cleanup with { HmiVarId = 43 }), request, "已选变量发生变化");
            Rejected(Plan(cleanup), Plan(cleanup with { HmiReferences = ["画面"] }), request, "手动勾选");
            Rejected(Plan(cleanup), Plan(cleanup with { HmiReferences = null, CleanupMode = "review_only" }), request, "手动勾选");
        }

        var add = new DiffItem { ItemId = "a", Action = "ADD", ExecutionTier = "auto_apply", SymbolicPath = "急停" };
        var normal = new ReviewRow(add, true, false);
        Check(Display.PlcName("PLC.Tags.默认变量表.Q13_7") == "Q13_7" &&
            Display.PlcName("DB_1.配方[2].温区__设定") == "DB_1_配方_2_温区__设定" &&
            Display.PlcName("DB_1.设定[0]") == "DB_1_设定_0", "PLC 源路径后缀校验保留数组下标与下划线");
        var coded = new ReviewRow(add with { CleanupMode = "name_conflict" }, true, false);
        Check(coded.NamingConflict && !coded.Safe && !coded.Available && coded.BlockReason.Length > 0,
            "引擎只提供 name_conflict 标记时仍明确拦截");
        var resolved = new ReviewRow(add with { ExecutionTier = "require_confirm", CleanupMode = "",
            HmiVarName = "急停_手动指定", Reason = "命名冲突已按规则解决，请确认新别名" }, true, false);
        Check(!resolved.NamingConflict && resolved.Available && resolved.ReviewAdd && !resolved.Safe,
            "工程师解决冲突后仍需主动确认");
        var policyB = new ReviewRow(add with { ExecutionTier = "require_confirm" }, true, true);
        Check(normal.Safe && !normal.NamingConflict && policyB.ReviewAdd && !policyB.Blocked && !policyB.Safe,
            "普通待确认项与命名冲突区分");
        var ambiguous = new ReviewRow(add with { ExecutionTier = "require_confirm", Reason = "存在多个或冲突的重命名候选" }, true, false);
        Check(ambiguous.Available && ambiguous.ReviewAdd && !ambiguous.NamingConflict, "疑似改名仍可人工确认");
        Check(new ReviewRow(add with { SymbolicPath = new string('中', 30) + "𠮷" }, true, false).Safe,
            "缺少触摸屏变量名时不按 PLC 路径字节数推断冲突");
        foreach (var (path, name) in new[]
        {
            ("数据块_1.Static_1", "设备0_PLC_Blocks_数据块_1_Static_1"),
            ("PLC.Tags.默认变量表.Q13_7", "设备0_PLC_Tags_默认变量表_Q13_7"),
            ("Application.GVL.温区[2].实际温度", "设备0_Application_GVL_温区_2_实际温度"),
            ("急停", "设备0_急停"),
            ("PLC.Tags.默认变量表.Q_0123456789", "设备0_PLC_Tags_默认变量表_Q_0123456789"),
            ("PLC.Tags.默认变量表.abcdef0123", "设备0_PLC_Tags_默认变量表_abcdef0123"),
            ("急停", "设备0_急停_012345678G")
        })
        {
            var native = add with { SymbolicPath = path, HmiVarName = name };
            var accepted = new ReviewRow(native, true, false) { Selected = true };
            Check(accepted.Selected && accepted.Safe && accepted.VariableDisplay == name &&
                !accepted.NamingConflict, $"保留原厂变量名 {name}");
            ReviewRow.CheckSelection(Plan(native), Plan(native), ReviewRow.Request("run", [accepted], false));
        }
        foreach (int bytes in new[] { 110, 120, 136, 270 })
        {
            const string prefix = "设备0_Application_GVL_";
            var fullName = prefix + new string('温', bytes / 2 - prefix.Length - 2) + "𠮷";
            var source = add with { HmiVarName = fullName, Reason = "PLC 新增合规变量" };
            var longRow = new ReviewRow(source, true, false) { Selected = true };
            Check(Encoding.Unicode.GetByteCount(longRow.VariableDisplay) == bytes &&
                longRow.VariableDisplay == fullName && longRow.Selected && longRow.Safe && !longRow.NamingConflict,
                $"{bytes} 字节原厂名完整显示并允许提交");
            ReviewRow.CheckSelection(Plan(source), Plan(source), ReviewRow.Request("run", [longRow], true));
            var manual = new ReviewRow(source with { ExecutionTier = "require_confirm" }, true, true);
            Check(manual.Available && !manual.Safe && manual.ReviewAdd, $"{bytes} 字节原厂名仍遵循手动确认");
            Rejected(Plan(source), Plan(source with { CleanupMode = "name_conflict", Reason = "原厂校验失败" }),
                ReviewRow.Request("run", [longRow], false), Display.Friendly("原厂校验失败"));
        }
        Check(new ReviewRow(add with { Reason = "原厂变量名为 162 字节，未发现重名" }, true, false).Safe,
            "字节统计与通过检查的提示不表示命名失败");
        Check(new ReviewRow(add with { Reason = "名称未超过当前模式的 512 字节上限" }, true, false).Safe,
            "引擎通过在线长度检查");
        const string natural = "温度_0123456789";
        Check(new ReviewRow(add with { SymbolicPath = natural, HmiVarName = natural }, true, false).Safe,
            "PLC 原生同名的十六进制结尾不误拦截");
        foreach (var normalName in new[]
        {
            add with { Reason = "与既有实时库变量重名" },
            add with { Reason = "名称超长，超过 62 字节 UTF-16LE", ExecutionTier = "require_confirm" },
            add with { HmiVarName = "设备0_急停", Reason = "变量名长度超过原厂支持范围" },
            add with { Reason = "实时库名超过 McgsStu 在线写入上限 512 字节" },
            add with { HmiVarName = "设备0_急停", Reason = "与现有变量重名" },
            add with { HmiVarName = "急停_a1b2c3d4e5" },
            add with { SymbolicPath = "", HmiVarName = "设备0_急停_a1b2c3d4e5" },
            add with { HmiVarName = "设备0_PLC_Tags_默认变量表_急停_A1b2C3D4e5" }
        })
        {
            Check(new ReviewRow(normalName, true, false) is { Available: true, NamingConflict: false },
                "自然后缀和无结构化冲突标记的说明不能用于拦截");
            var conflict = normalName with { CleanupMode = "name_conflict" };
            var rejected = new ReviewRow(conflict, true, false) { Selected = true };
            Check(rejected.NamingConflict && rejected.Blocked && !rejected.Selected && !rejected.Safe &&
                rejected.Color != normal.Color && rejected.Reason.Contains(rejected.BlockReason) &&
                rejected.Group.Contains("变量名冲突"), "命名问题保留原因、突出显示并阻断自动执行");
            Rejected(Plan(conflict), Plan(conflict), new("run", ["a"], [], true), rejected.BlockReason);
            if (add.HmiVarName != conflict.HmiVarName)
                Rejected(Plan(add), Plan(conflict), new("run", ["a"], [], true), "已选变量发生变化");
        }

        using var wire = new ContractTransport();
        using var http = wire.CreateClient();
        var api = new EngineApiClient(http);
        wire.Expect("POST /api/bindings/b/scan", """
            {"ok":true,"run_id":"run","plan":{"run_id":"run","binding_id":"b","generated_at":"t","policy":"option_a",
            "summary":{"total_items":6,"auto_apply_count":4,"require_confirm_count":2},
            "items":[{"item_id":"a","action":"ADD","execution_tier":"auto_apply","symbolic_path":"急停","cleanup_mode":"name_conflict","reason":"与既有实时库变量重名"},
                     {"item_id":"b","action":"ADD","execution_tier":"require_confirm","cleanup_mode":"name_conflict","reason":"变量名超过 62 字节"},
                     {"item_id":"d","action":"DELETE","execution_tier":"auto_apply","hmi_references":[],
                      "blocked":true,"cleanup_mode":"review_only","reason":"跨设备通道不可编辑","bound_channels":["设备1/温度"]},
                     {"item_id":"legacy","action":"DELETE","execution_tier":"auto_apply","hmi_references":[],"cleanup_mode":"review_only"},
                     {"item_id":"unknown","action":"DELETE","execution_tier":"auto_apply","hmi_references":["MCGS.设备窗口.COM1.PLC",null]},
                     {"item_id":"joint","action":"DELETE","execution_tier":"require_confirm","hmi_references":["首页"],
                      "hmi_var_name":"温度","cleanup_mode":"delete_channel_and_variable"}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var received = (await api.ScanAsync("b", new())).Plan;
        var reviewed = ReviewRow.ForDevice(received, "PLC", ["COM1", "PLC"]);
        var rows = reviewed.Items.Select(i => new ReviewRow(i, true, false)).ToArray();
        Check(rows.Take(3).All(r => r.Blocked && !r.Safe) && rows.Count(r => r.NamingConflict) == 2 &&
            rows[2].Item is { BoundChannels: ["设备1/温度"] }, "检查命名和同时删除的风险");
        Check(rows[3] is { Blocked: false, Safe: false, Selected: false, Item.HmiReferences: [] } &&
            rows.All(r => !r.Selected) && reviewed.Summary.AutoApplyCount == 0,
            "旧协议缺少 blocked 时仅供审阅项仍不进入默认勾选和桌面重算的自动同步统计");
        Check(rows[4] is { OwnDeviceBinding: false, ReferenceCount: 2, Safe: false, Selected: false } &&
            rows[4].ReferenceLines[0].Contains("MCGS.设备窗口.COM1.PLC") &&
            rows[4].ReferenceLines[1].Contains("未提供使用位置"), "旧回执的多段扁平引用和未知位置均保留并阻止自动勾选");
        var run = new RunInfo("run", "b", "manual", "option_a", "partial", "t", Plan: received, AppliedIds: ["d"]);
        Check(Display.Remaining(run)?.Summary is { AutoApplyCount: 0, RequireConfirmCount: 5 }, "部分执行后不将命名冲突或仅供审阅项列为安全项");
        Check(rows[2].ChannelSummary.Contains("未提供获批路径") && rows[3].ChannelSummary == "",
            "旧计划的关联清单不能充当获批路径，没有通道信息时省略详情");
        var joint = rows[5];
        Check(joint.Item is { BoundChannels: null, ApprovedChannelPaths: null } &&
            joint.ShortSummary.Contains("可能同时删除设备通道和触摸屏变量") && joint.DetailText.Contains("请核对获批范围"),
            "旧回执仅有连删方式也保留通道风险提示");
        joint.Selected = true;
        Rejected(reviewed, Plan(joint.Item with { CleanupMode = null }), ReviewRow.Request("run", [joint], false), "清理方式");

        // Older plans may carry retirement approval without the full channel inventory.
        wire.Expect("POST /api/bindings/b/scan", """
            {"ok":true,"run_id":"run","plan":{"run_id":"run","binding_id":"b","policy":"option_a","generated_at":"t",
             "hmi_mode":"offline_mcs","execution_mode":"offline_mcs","real_write_supported":true,"native_compile_verified":false,
             "summary":{"total_items":1,"auto_apply_count":1,"require_confirm_count":0,"by_action":{"DELETE":1}},
             "items":[{"item_id":"diff_001","action":"DELETE","execution_tier":"auto_apply","canonical_key":"DB.X",
                       "symbolic_path":"DB.X","old_symbolic_path":"DB.X","hmi_var_name":"共享值","hmi_var_id":37,
                       "requires_reference_check":true,"hmi_references":[],"cleanup_mode":"delete_channel_and_variable",
                       "approved_channel_paths":["A.Blocks.DB.X","A.Blocks.DB.Y"],"reason":"PLC 变量已删除"}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var shared = (await api.ScanAsync("b", new())).Plan;
        var retired = shared.Items.Single();
        var retirement = new ReviewRow(retired, true, false);
        Check(retired is { BoundChannels: null, ApprovedChannelPaths: ["A.Blocks.DB.X", "A.Blocks.DB.Y"] } &&
            retirement.ChannelSummary.Contains("未提供通道清单") &&
            retirement.ChannelSummary.Contains("获批通道路径 A.Blocks.DB.X、A.Blocks.DB.Y") &&
            retirement.DetailText.Contains(retirement.ChannelSummary) && retirement.ShortSummary.Contains("获批 2 条") &&
            retirement.Reason.Contains("同时删除获批通道和触摸屏变量"),
            "真实扫描字段保留两条获批路径，关联清单缺失时不从原因或获批清单推断");
        var selection = ReviewRow.Request(shared.RunId, [retirement], true);
        string[]?[] changedApprovals = [null, [], ["A.Blocks.DB.X"], ["A.Blocks.DB.X", "A.Blocks.DB.Y", "A.Blocks.DB.Z"],
            ["A.Blocks.DB.X", "B.Blocks.DB.Y"], ["A.Blocks.DB.X", "A.Blocks.DB.y"], ["A.Blocks.DB.X", "A.Blocks.DB.X"]];
        foreach (var paths in changedApprovals)
            Rejected(shared, Plan(retired with { ApprovedChannelPaths = paths }), selection, "获批通道路径");
        var reordered = Plan(retired with { ApprovedChannelPaths = ["A.Blocks.DB.Y", "A.Blocks.DB.X"] });
        ReviewRow.CheckSelection(shared, reordered, selection);
        Check(reordered.Items.Single().ApprovedChannelPaths is ["A.Blocks.DB.Y", "A.Blocks.DB.X"],
            "获批集合换序仍可通过，复核不改变报告顺序");
        wire.Expect("POST /api/bindings/b/scan", """
            {"ok":true,"run_id":"run","plan":{"run_id":"run","binding_id":"b","policy":"option_a","generated_at":"t",
             "summary":{"total_items":1,"auto_apply_count":0,"require_confirm_count":1},
             "items":[{"item_id":"shared","action":"DELETE","hmi_var_name":"共享值","cleanup_mode":"delete_channel_and_variable",
               "bound_channels":["A.Blocks.DB.X","B.Blocks.DB.Y"],"approved_channel_paths":["A.Blocks.DB.X"]}]}}
            """, """{"trigger":"manual","force_full":false,"auto_execute_safe":false}""");
        var subset = new ReviewRow((await api.ScanAsync("b", new())).Plan.Items.Single(), true, false);
        Check(subset.BoundChannelText == "A.Blocks.DB.X、B.Blocks.DB.Y" && subset.ApprovedChannelText == "A.Blocks.DB.X" &&
            subset.ShortSummary.Contains("关联 2 条 · 获批 1 条"), "扫描回执分别映射全部已绑定路径和本次获批子集");
        wire.AssertComplete();
        return (checks, wire.Count);
    }
}
