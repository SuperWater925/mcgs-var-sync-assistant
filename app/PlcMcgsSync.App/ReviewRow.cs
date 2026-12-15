using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;

namespace PlcMcgsSync.App;

internal sealed class ReviewRow : INotifyPropertyChanged
{
    internal const string Cascade = "cascade_rename";
    internal const string Keep = "keep_hmi_alias";
    private const string CascadeLabel = "同步修改触摸屏变量名";
    private const string KeepLabel = "保留触摸屏原名";
    private const string NativeName = "由触摸屏软件命名";
    public const string ForceNotice = "勾选后将强制执行";
    private static string Usage(int count) => $"画面或脚本用到 {count} 处";
    public static string ReferenceWarning(int count) => $"{Usage(count)}，{ForceNotice}";
    internal static string DefaultRenameMode(DiffItem diff) => diff.AliasLocked ? Keep : Cascade;

    // Never infer a device from the variable name, row number or a path prefix.
    // Re-evaluate from the original evidence if the binding changes or becomes unknown.
    internal static SyncPlan ForDevice(SyncPlan plan, string? device)
    {
        string? own = string.IsNullOrWhiteSpace(device) ? null : "MCGS.设备窗口." + device;
        DiffItem[]? changed = null;
        for (int index = 0; index < plan.Items.Length; ++index)
        {
            var source = plan.Items[index];
            var raw = source.RawHmiReferences ?? source.HmiReferences;
            if (raw == null) continue;
            bool found = own != null && raw.Contains(own, StringComparer.Ordinal);
            if (!found && source.RawHmiReferences == null) continue;
            var business = found ? raw.Where(path => path != own).ToArray() : raw;
            if (found && source.RawHmiReferences != null && source.HmiReferences != null &&
                source.HmiReferences.SequenceEqual(business, StringComparer.Ordinal)) continue;
            changed ??= (DiffItem[])plan.Items.Clone();
            changed[index] = source with { HmiReferences = business, RawHmiReferences = found ? raw : null };
        }
        return changed == null ? plan : Display.WithItems(plan, changed);
    }

    private readonly DiffItem item;
    private readonly string _nameIssue;
    private bool _selected;
    private string _renameMode;

    public ReviewRow(DiffItem item, bool canApply, bool policyB, string? mode = null)
    {
        this.item = item;
        if (item.RawHmiReferences is { } original)
            OwnDevicePath = original.Except(item.HmiReferences ?? [], StringComparer.Ordinal).FirstOrDefault();
        _renameMode = DefaultRenameMode(item);
        // Classify the original engine wording first. Presentation must never affect a safety check.
        var reason = Display.ReviewReason(item.Reason);
        _nameIssue = NamingIssue(item, reason);
        var blocked = NamingConflict ? _nameIssue : FixedBlockReason(item, reason);
        Blocked = blocked.Length != 0;
        BlockReason = Blocked ? Display.Friendly(blocked) : "";
        ChangeReason = reason.Length == 0 ? "" : Display.Friendly(reason);
        Available = canApply && !Blocked;
        // An explicit empty list supersedes legacy review flags. Missing reference
        // data may inherit auto_apply only for actions supported by older engines.
        Safe = !Blocked && !policyB && !(Rename && item.AliasLocked) &&
            (item.HmiReferences is { Length: 0 } ||
             (item.HmiReferences is null && item.ExecutionTier == "auto_apply" &&
              item.Action is "ADD" or "UPDATE_METADATA" or "UPDATE_ACCESS"));
        _selected = Available && Safe;
    }
    public DiffItem Item => item;
    public bool Rename => item.Action == "RENAME_CANDIDATE";
    public bool Orphan => item.Action == Display.OrphanAction;
    public bool Cleanup => Display.IsCleanup(item.Action);
    public bool NamingConflict => _nameIssue.Length > 0;
    public string? OwnDevicePath { get; }
    public bool OwnDeviceBinding => OwnDevicePath != null;
    public int ReferenceCount => item.HmiReferences?.Length ?? 0;
    public bool HasReferences => ReferenceCount > 0;
    public bool NeedsCheck => Cleanup || Rename || item.Action == "UPDATE_TYPE" || item.RequiresReferenceCheck || HasReferences || OwnDeviceBinding;
    public bool Blocked { get; }
    public string BlockReason { get; }

    // A policy-B ADD also needs confirmation. Only an actual naming failure is a hard stop.
    private static string NamingIssue(DiffItem diff, string reason)
    {
        if (diff.CleanupMode == "name_conflict")
            return string.IsNullOrWhiteSpace(reason) ? "触摸屏变量名冲突，请核对名称后重新对比。" : reason;
        if (diff.Action != "ADD") return "";
        // Older engines report naming errors in prose. A byte count or device prefix
        // alone says nothing about whether the native variable name is valid.
        var unresolved = reason.Replace("命名冲突已按规则解决", "").Replace("未发现重名", "")
            .Replace("无重名", "").Replace("不存在同名", "").Replace("未超长", "")
            .Replace("未超过", "").Replace("不超过", "").Replace("没有超过", "");
        if (unresolved.Contains("重名") || unresolved.Contains("同名冲突") || unresolved.Contains("已有同名") ||
            unresolved.Contains("存在同名") || unresolved.Contains("变量名重复") || unresolved.Contains("名称重复") ||
            unresolved.Contains("命名冲突") || unresolved.Contains("名称冲突") || unresolved.Contains("变量名冲突") ||
            unresolved.Contains("超长") || unresolved.Contains("名称过长") || unresolved.Contains("变量名过长") ||
            unresolved.Contains("名称超过") || unresolved.Contains("变量名超过") ||
            unresolved.Contains("名称长度超过") || unresolved.Contains("变量名长度超过") ||
            (unresolved.Contains("超过") && (unresolved.Contains("字节") || unresolved.Contains("长度上限"))))
            return reason;

        string name = diff.HmiVarName ?? "";
        if (diff.AliasLocked || name.Length < 11 || name[^11] != '_' || !name[^10..].All(Uri.IsHexDigit))
            return "";
        string plc = Display.PlcName(diff.SymbolicPath ?? "");
        return plc != name[^10..] && !plc.EndsWith(name[^11..], StringComparison.Ordinal)
            ? "变量名末尾多出 10 个字符，与 PLC 名称不一致。请核对原名后重新对比。" : "";
    }

    private static bool ProtectedName(string? value)
    {
        var name = value?.Trim();
        if (string.IsNullOrEmpty(name)) return false;
        return name.Equals("InputSTime", StringComparison.OrdinalIgnoreCase) ||
            name.Equals("InputETime", StringComparison.OrdinalIgnoreCase) ||
            name.Equals("InputUser1", StringComparison.OrdinalIgnoreCase) ||
            name.Equals("InputUser2", StringComparison.OrdinalIgnoreCase) ||
            name.EndsWith("通讯状态", StringComparison.Ordinal) || name.EndsWith("通信状态", StringComparison.Ordinal);
    }

    private static string FixedBlockReason(DiffItem diff, string reason)
    {
        if (diff.IsSystem || ProtectedName(diff.HmiVarName) ||
            (Display.IsCleanup(diff.Action) && string.IsNullOrWhiteSpace(diff.HmiVarName) && ProtectedName(diff.SymbolicPath)))
            return "系统变量和设备通讯状态受保护，不能修改。";
        if (diff.HasConflict || diff.Action == "CONFLICT_HMI_DRIFT")
            return "触摸屏通道或变量名冲突，请核对后重新对比。" + reason;
        if (diff.Action is not ("ADD" or "UPDATE_METADATA" or "UPDATE_ACCESS" or "RENAME_CANDIDATE" or
            "DELETE" or "VISIBILITY_REVOKED" or Display.OrphanAction or "UPDATE_TYPE"))
            return "暂不支持同步这类变更。";
        if (reason.Contains("未知驱动") ||
            ((reason.Contains("通道") || reason.Contains("驱动") || reason.Contains("设备")) &&
             (reason.Contains("不可编辑") || reason.Contains("受保护") || reason.Contains("禁止编辑"))))
            return "设备通道无法修改，已拦截这个变量的同步。" + reason;
        return "";
    }
    public string[] ReferenceLines => (item.RawHmiReferences ?? item.HmiReferences)?
        .Select((reference, index) => $"{index + 1}.  {Display.ReferenceLocation(reference)}" +
            (OwnDeviceBinding && reference == OwnDevicePath ? "（本设备连接）" : "")).ToArray() ?? [];
    public bool Available { get; }
    public bool Safe { get; }
    public bool ReviewAdd => item.Action == "ADD" && !Safe;
    public string Group => NamingConflict ? "已拦截 · 触摸屏变量名冲突" : Blocked ? "已拦截 · 请检查变量和设备通道"
        : !Available ? "仅供查看" : HasReferences ? "画面或脚本正在使用 · 需手动选择"
        : Safe ? "可自动同步" : "需手动选择";
    public bool Selected
    {
        get => _selected;
        set
        {
            if ((value && !Available) || _selected == value) return;
            _selected = value;
            PropertyChanged?.Invoke(this, new(nameof(Selected)));
        }
    }
    public void SetAutoSelection(bool value)
    {
        if (!value || Safe) Selected = value;
    }
    public event PropertyChangedEventHandler? PropertyChanged;
    public bool CanChangeRename => Available && Rename && !item.AliasLocked;
    public string RenameMode
    {
        get => _renameMode;
        set
        {
            if (!Rename || item.AliasLocked || value is not (Cascade or Keep) || value == _renameMode) return;
            _renameMode = value;
            PropertyChanged?.Invoke(this, new(nameof(RenameMode)));
            PropertyChanged?.Invoke(this, new(nameof(RenameDescription)));
            PropertyChanged?.Invoke(this, new(nameof(VariableDisplay)));
            PropertyChanged?.Invoke(this, new(nameof(ShortSummary)));
            PropertyChanged?.Invoke(this, new(nameof(DetailText)));
        }
    }
    public string RenameDescription => !Rename ? "" : RenameMode == Cascade
        ? CascadeLabel + "，" + NativeName : KeepLabel + "，只更新设备通道";
    public string VariableDisplay => NamingConflict ? "变量名冲突，已拦截"
        : Rename && RenameMode == Cascade ? Change(item.HmiVarName, NativeName)
        : item.HmiVarName;
    private static readonly KeyValuePair<string, string>[] KeepOnly = [new(Keep, KeepLabel)];
    private static readonly KeyValuePair<string, string>[] Strategies = [new(Cascade, CascadeLabel), new(Keep, KeepLabel)];
    public KeyValuePair<string, string>[] Modes => item.AliasLocked ? KeepOnly : Strategies;
    public string Path => Orphan ? (DeleteBoth ? "未找到对应的 PLC 变量" : "未连接 PLC 通道")
        : Rename ? $"{item.OldSymbolicPath} → {item.SymbolicPath}" : item.SymbolicPath;
    public string ChangeReason { get; }
    public bool ShowBlockReason => Blocked && !NamingConflict && BlockReason != ChangeReason;
    public string Reason => NamingConflict ? $"变量名冲突 · {BlockReason}"
        : Rename ? Join($"改名可能性 {item.Confidence:P0}", ChangeReason)
        : Cleanup ? Join(Display.CleanupDescription, ChangeReason)
        : ReviewAdd && Available ? Join("需手动选择", ChangeReason) : ChangeReason;
    public string Alias => item.AliasLocked ? "名称已锁定" : "名称未锁定";
    internal static string? Access(string? value) => value switch
    {
        "RW" => "可读写", "RO" => "只读", "WO" => "只写", _ => value
    };
    private string AccessChange => Change(Access(item.OldAccess), Access(item.NewAccess));
    public string Type => item.Action == "UPDATE_ACCESS" && item.OldAccess != null
        ? AccessChange : Change(item.OldType, item.NewType);
    public string Comment => Change(item.OldComment, item.NewComment);
    public string Impact => item.HmiReferences switch
    {
        { Length: > 0 } refs => (Available ? ReferenceWarning(refs.Length) : Usage(refs.Length)) +
            " · " + string.Join("、", refs.Select(Display.ReferenceLocation)),
        _ when Blocked => BlockReason,
        _ when OwnDevicePath is { } path => $"画面未用到 · 仅连接本设备 · {Display.ReferenceLocation(path)}",
        { Length: 0 } => "画面未用到",
        _ => NeedsCheck ? "未提供画面使用情况" : "—"
    };
    public string ActionName => item.Action switch
    {
        "ADD" => "新增", "UPDATE_METADATA" => "修改注释", "UPDATE_ACCESS" => "修改读写权限",
        "RENAME_CANDIDATE" => "可能改名", "UPDATE_TYPE" => "修改类型", "DELETE" => "删除",
        Display.OrphanAction => Display.OrphanLabel,
        "VISIBILITY_REVOKED" => "PLC 取消外部访问", "CONFLICT_HMI_DRIFT" => "触摸屏设置冲突", _ => "未知变更"
    };
    public string ShortAction => item.Action switch
    {
        "RENAME_CANDIDATE" => "改名", "UPDATE_TYPE" => "改类型", "UPDATE_METADATA" => "改注释",
        "UPDATE_ACCESS" => "改权限",
        _ => ActionName
    };
    private bool DeleteBoth => Cleanup && (OwnDeviceBinding || item.BoundChannels is { Length: > 0 } ||
        item.CleanupMode == "delete_channel_and_variable");
    private string CleanupSummary => DeleteBoth ? Display.CleanupDescription : "删除触摸屏变量";
    private static string Join(params string?[] fields) =>
        string.Join(" · ", fields.Where(text => !string.IsNullOrWhiteSpace(text)));
    public string ShortSummary
    {
        get
        {
            string text = Display.SingleLine(item.Action switch
            {
                "ADD" => Join(item.NewType, item.NewComment) is { Length: > 0 } added ? added : "新增变量",
                "RENAME_CANDIDATE" => Join(RenameMode == Cascade ? CascadeLabel : KeepLabel, $"改名可能性 {item.Confidence:P0}"),
                "UPDATE_METADATA" => Comment,
                "UPDATE_TYPE" => Type,
                "UPDATE_ACCESS" => AccessChange,
                _ when Cleanup => CleanupSummary,
                _ => Blocked ? BlockReason : ChangeReason
            });
            if (text.Length <= 36) return text;
            int end = char.IsHighSurrogate(text[35]) ? 35 : 36;
            return text[..end] + "…";
        }
    }

    public string StatusLabel => Blocked ? NamingConflict ? "变量名冲突 · 已拦截" : "已拦截"
        : HasReferences ? Usage(ReferenceCount)
        : !Available ? "仅供查看"
        : OwnDeviceBinding ? "画面未用到 · 仅连接本设备"
        : item.HmiReferences == null ? Safe ? "可自动同步" : "需手动选择"
        : Safe ? "画面未用到 · 可自动同步" : "画面未用到 · 需手动选择";
    public string StatusInk => Blocked ? "#A72532" : HasReferences ? "#A44305"
        : !Available || item.HmiReferences == null ? "#52677F" : "#086647";
    public string StatusTint => Blocked ? "#FEE9EB" : HasReferences ? "#FFF0D9"
        : !Available || item.HmiReferences == null ? "#EAF0F5" : "#DEF6EA";

    public string DetailText
    {
        get
        {
            string? reference = item.HmiReferences is { Length: > 0 } refs
                ? Join(Available ? ForceNotice : null, string.Join("、", refs.Take(2).Select(Display.ReferenceLocation)) +
                    (refs.Length > 2 ? "…" : ""))
                : OwnDevicePath is { } path ? Display.ReferenceLocation(path) : null;
            string? comment = item.OldComment != item.NewComment ? $"注释 {Comment}" : null;
            string? change = Blocked ? BlockReason : Rename ? Join($"改名可能性 {item.Confidence:P0}", RenameDescription) :
                Cleanup ? CleanupSummary :
                item.Action == "UPDATE_TYPE" ? $"类型 {Type}" :
                item.Action == "UPDATE_ACCESS" ? $"权限 {AccessChange}" : null;
            string text = Display.SingleLine(Join(reference, change, comment,
                Blocked || ChangeReason == change ? null : ChangeReason));
            return text.Length == 0 ? ShortSummary : text;
        }
    }

    // The action chip identifies the operation. Only the status chip flags business references.
    public string Color => Blocked ? "#B42D33" : item.Action switch
    {
        "ADD" => "#08764A", "UPDATE_METADATA" => "#1558B0", "RENAME_CANDIDATE" => "#A34A04",
        "UPDATE_TYPE" => "#7440B2", "UPDATE_ACCESS" => "#155F84", Display.OrphanAction => "#9D174D", _ => "#B42D33"
    };
    public string Tint => Blocked ? "#FEE9EB" : item.Action switch
    {
        "ADD" => "#DEF6EA", "UPDATE_METADATA" => "#E6F1FF", "RENAME_CANDIDATE" => "#FFF0D9",
        "UPDATE_TYPE" => "#F0E8FF", "UPDATE_ACCESS" => "#DEEFF9", Display.OrphanAction => "#FCE7F3", _ => "#FEE9EB"
    };
    private static string Change(string? from, string? to)
    {
        string a = string.IsNullOrWhiteSpace(from) ? "—" : from;
        string b = string.IsNullOrWhiteSpace(to) ? "—" : to;
        return a == b ? a : $"{a} → {b}";
    }

    public static ApplyRequest Request(string runId, IEnumerable<ReviewRow> rows, bool dryRun)
    {
        var selected = rows.Where(r => r.Available && r.Selected).ToArray();
        if (selected.Length == 0) throw new InvalidOperationException("请先选择要同步的变量。");
        return new(runId, selected.Select(r => r.Item.ItemId).ToArray(),
            selected.Where(r => r.Rename).ToDictionary(r => r.Item.ItemId, r => r.RenameMode), dryRun);
    }

    // Confirm the identities again. If a default selection acquired references,
    // let the user see its new warning and opt in before forcing the operation.
    public static void CheckSelection(SyncPlan reviewed, SyncPlan latest, ApplyRequest request)
    {
        if (reviewed.RunId != request.RunId || reviewed.RunId != latest.RunId || reviewed.BindingId != latest.BindingId)
            throw new InvalidOperationException("对比结果或工程设置已变化，请重新对比。");
        var before = reviewed.Items.ToDictionary(i => i.ItemId);
        var current = latest.Items.ToDictionary(i => i.ItemId);
        foreach (string id in request.ItemIds)
        {
            if (!before.TryGetValue(id, out var original) || !current.TryGetValue(id, out var item) ||
                item.Action != original.Action || item.HmiVarName != original.HmiVarName ||
                item.HmiVarId != original.HmiVarId || item.SymbolicPath != original.SymbolicPath ||
                item.OldSymbolicPath != original.OldSymbolicPath || item.CanonicalKey != original.CanonicalKey)
                throw new InvalidOperationException("已选变量发生变化，请从同步记录打开最新结果。");
            var row = new ReviewRow(item, true, latest.Policy == "option_b",
                ExecutionBadge.ModeOf(latest) ?? ExecutionBadge.ModeOf(reviewed));
            if (row.Rename)
            {
                if (!request.RenameModes.TryGetValue(id, out var requested) || requested is not (Cascade or Keep))
                    throw new InvalidOperationException("请选择改名方式。");
                if (item.AliasLocked && requested == Cascade)
                    throw new InvalidOperationException("名称已锁定，请保留触摸屏原名。");
                row.RenameMode = requested;
            }
            if (!row.Available) throw new InvalidOperationException($"{item.HmiVarName} · {row.BlockReason}");
            if (row.Cleanup && (!(original.BoundChannels ?? []).SequenceEqual(item.BoundChannels ?? []) ||
                (original.CleanupMode is "delete_variable" or "delete_channel_and_variable" &&
                 item.CleanupMode is "delete_variable" or "delete_channel_and_variable" &&
                 original.CleanupMode != item.CleanupMode)))
                throw new InvalidOperationException("关联设备通道或清理方式已变化，请重新对比。");
            if (row.HasReferences && original.HmiReferences is not { Length: > 0 } &&
                new ReviewRow(original, true, reviewed.Policy == "option_b").Safe)
                throw new InvalidOperationException($"有新的画面或脚本用到 {item.HmiVarName}，请查看最新结果后手动勾选。");
        }
    }
}
