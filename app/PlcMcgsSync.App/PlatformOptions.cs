using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace PlcMcgsSync.App;

internal sealed record PlatformIssue(string Field, string Message);

// Offline capability hints only. The engine owns device identification and rechecks
// the actual project/driver before native operations.
internal static class DriverCatalog
{
    private const string Stu = "mcgs_stu", Pro = "mcgs_pro";
    private const string S7Plus = "siemens_s7plus", FreeTag = "inovance_freetag";
    private const string S7Tcp = "siemens_s7_tcp", OpcUa = "codesys_opcua";

    private static readonly DriverSpec[] Specs =
    [
        new("auto", "自动匹配", [], "hybrid", [Stu, Pro],
            [PlatformOptions.Tia, PlatformOptions.Ifa, PlatformOptions.Table, PlatformOptions.Xml],
            [], false, false, "根据 PLC 类型选择通信驱动，能否写入取决于所选驱动。"),
        new(S7Plus, "西门子 S7Plus（1200/1500）",
            ["Siemens_S7plus_1200_1500_Tag.ui", "Siemens_S7Plus", "S7Plus"],
            "symbolic", [Stu, Pro], [PlatformOptions.Tia], [Stu, Pro], true, true,
            "使用博图工程中的变量名，可选全部可读写或按 PLC 权限。"),
        new(FreeTag, "汇川 Inovance FreeTag", ["Inovance_EVOs_Ethernet_FreeTag.ui", "Inovance_FreeTag"],
            "symbolic", [Stu], [PlatformOptions.Ifa], [Stu], true, false,
            "需使用汇川 iFA 导出的变量和 McgsStu 的 FreeTag 设备。"),
        new(S7Tcp, "西门子 S7 TCP",
            ["Siemens_1200_Ex.ui", "Siemens_1500.ui", "Siemens_S7_TCP*", "S7-1200*TCP*"],
            "absolute", [Stu, Pro], [PlatformOptions.Table], [], false, false, "按变量表中的 S7 地址通信。"),
        new("siemens_smart200", "西门子 S7-200 / SMART",
            ["Smart200_Ex.ui", "S7_200PPI.ui", "S7200CP243_1_Ex.ui", "*S7*200*SMART*"],
            "absolute", [Stu, Pro], [PlatformOptions.Table], [], false, false, "S7-200 系列按地址通信，不能使用 S7Plus 变量名。"),
        new("modbus_tcp", "Modbus TCP", ["ModbusTCP*.ui", "*Modbus_TCP*.ui"],
            "absolute", [Stu, Pro], [PlatformOptions.Table], [], false, false, "请核对寄存器类型、站号及字节序。"),
        new("mitsubishi_mc", "三菱 MC / SLMP", ["Mitsubishi_MC*.ui", "Mitsubishi_SLMP*.ui", "FX*Ethernet*.ui"],
            "absolute", [Stu, Pro], [PlatformOptions.Table], [], false, false, "使用三菱软元件地址。"),
        new("xinje_plc", "信捷 PLC", ["XinJe*.ui", "Thinget*.ui", "信捷*"],
            "absolute", [Stu, Pro], [PlatformOptions.Table], [], false, false, "使用信捷寄存器及位地址。"),
        new(OpcUa, "CODESYS / OPC UA", ["CodesysTag.ui", "OPCUAClient.ui", "OPC_UA*"],
            "symbolic", [Stu, Pro], [PlatformOptions.Xml], [], false, false, "读取 CODESYS 导出的 PLC 变量文件（XML）。"),
        new("unknown", "未识别的驱动", [], "hybrid", [], [], [], false, false, "未识别出驱动，不能写入。")
    ];

    private static DriverSpec? Find(string? id) => Array.Find(Specs, d => d.DriverId == id);

    public static DriverSpec[] List(string? hmiPlatform) =>
        Specs.Where(d => d.DriverId != "unknown").Select(d => d with
        {
            UiPatterns = [.. d.UiPatterns],
            SupportedHmiPlatforms = [.. d.SupportedHmiPlatforms],
            CompatiblePlcPlatforms = [.. d.CompatiblePlcPlatforms],
            RealWriteHmiPlatforms = [.. d.RealWriteHmiPlatforms],
            RealWriteSupported = string.IsNullOrWhiteSpace(hmiPlatform)
                ? d.RealWriteSupported : d.RealWriteHmiPlatforms.Contains(hmiPlatform)
        }).ToArray();

    public static string Label(string driverId) =>
        Find(driverId)?.DisplayName ?? "未识别的驱动";

    public static string Addressing(string addressingMode) => addressingMode switch
    {
        "symbolic" => "按变量名通信",
        "absolute" => "按地址通信",
        "hybrid" => "按变量名或地址通信",
        _ => "未识别出通信方式"
    };

    public static DriverRegistry Registry(string? plcPlatform, string? hmiPlatform, string? hmiDriver,
        string? hmiMode, bool fallback = false) =>
        new(List(hmiPlatform), string.IsNullOrWhiteSpace(plcPlatform)
            ? null : Check(plcPlatform, hmiPlatform, hmiDriver, hmiMode)) { IsFallback = fallback };

    public static DriverCompatibility Check(string? plcPlatform, string? hmiPlatform,
        string? hmiDriver = "auto", string? hmiMode = null)
    {
        var (recommended, plcName) = plcPlatform switch
        {
            PlatformOptions.Tia => (S7Plus, "西门子博图 TIA Portal"),
            PlatformOptions.Ifa => (FreeTag, "汇川 iFA Evolution"),
            PlatformOptions.Table => (S7Tcp, "通用 PLC 变量表"),
            PlatformOptions.Xml => (OpcUa, "CODESYS / PLC 变量文件（XML）"),
            _ => ("unknown", "未知 PLC")
        };
        var selected = string.IsNullOrWhiteSpace(hmiDriver) ? "auto" : hmiDriver.Trim();
        var driver = Find(selected == "auto" ? recommended : selected);
        var resolved = driver?.DriverId ?? "unknown";
        var mode = ExecutionBadge.NormalizeMode(hmiMode);
        var expectedHmi = mode switch
        {
            "offline_mcs" or "online_stu" => Stu,
            "offline_mcp" or "online_pro" => Pro,
            _ => null
        };
        hmiPlatform ??= expectedHmi ?? Stu;
        var hmiName = hmiPlatform == Stu ? "McgsStu" : "McgsPro";
        DriverCompatibility Error(string reason) => new(false, "error", recommended, resolved, false, reason);

        if (recommended == "unknown" || hmiPlatform is not (Stu or Pro))
            return Error("请重新选择 PLC 类型和触摸屏组态软件。");
        if (mode != "auto" && expectedHmi != hmiPlatform)
            return Error($"写入方式与 {hmiName} 不匹配，请重新选择。");
        if (driver is null || resolved == "unknown")
            return Error($"未识别出 {plcName} 的通信驱动，请检查触摸屏设备设置。");
        if (!driver.CompatiblePlcPlatforms.Contains(plcPlatform))
            return Error($"{plcName} 与“{driver.DisplayName}”不匹配，请选择“{Label(recommended)}”。");
        if (!driver.SupportedHmiPlatforms.Contains(hmiPlatform))
        {
            if (selected == "auto")
                return new(true, "warning", recommended, resolved, false,
                    $"{hmiName} 不支持用“{driver.DisplayName}”写入。可查看并导出对比结果。");
            return Error($"{hmiName} 不支持 {plcName} 的“{driver.DisplayName}”，请核对触摸屏软件和驱动。");
        }
        if (!driver.RealWriteHmiPlatforms.Contains(hmiPlatform))
        {
            return new(true, "warning", recommended, resolved, false,
                $"“{driver.DisplayName}”可查看并导出对比结果，暂不支持写入。");
        }
        return new(true, "ok", recommended, resolved, true,
            $"“{driver.DisplayName}”适用于所选 PLC 和触摸屏。同步前请核对设备名称。");
    }
}

// Validate path syntax here. The engine checks actual files and their lock state.
internal sealed record PlatformOptions(
    string Gvls = "", bool UseOpenApi = false, string IfaAddress = PlatformOptions.LocalAddress,
    string Vendor = "", string Prefixes = "")
{
    public const string Tia = "tia_portal";
    public const string Ifa = "inovance_ifa";
    public const string Table = "tabular_plc";
    public const string Xml = "codesys_plcopen";
    public const string LocalAddress = "http://127.0.0.1:9000";

    public static string FileFilter(string platform) => platform switch
    {
        Tia => "博图工程 (*.ap*)|*.ap*",
        Ifa => "汇川 iFA 工程 (*.fasln;*.inoapp)|*.fasln;*.inoapp",
        Table => "PLC 变量表 (*.csv;*.tsv;*.xlsx)|*.csv;*.tsv;*.xlsx",
        Xml => "PLC 变量文件（XML） (*.xml)|*.xml",
        "mcgs_stu" => "McgsStu 工程 (*.MCS)|*.MCS",
        "mcgs_pro" => "McgsPro 工程 (*.MCP)|*.MCP",
        _ => ""
    };

    public static string Hint(string platform) => platform switch
    {
        Tia => "选择博图工程（如 .ap21、.ap20）。默认只在博图已打开的工程中查找 CPU。",
        Ifa => "选择 .fasln、.inoapp 或工程文件夹。多个全局变量表名称用逗号隔开，留空读取全部。",
        Table => "选择 CSV、TSV 或 XLSX 变量表。支持西门子 S7 地址、三菱、信捷和 Modbus。",
        Xml => "选择 CODESYS 导出的 PLC 变量文件（XML）。可按变量名开头筛选，多项用逗号隔开。",
        _ => "请选择 PLC 软件或文件类型。"
    };

    // Older projects can contain multiple vendors. Translate the caption, keeping the saved IDs as the selection value.
    public static string VendorLabel(string value) =>
        string.Join("、", value.Split(new[] { ',', '，', ';', '；' }, StringSplitOptions.TrimEntries)
            .Select(name => name.ToLowerInvariant() switch
            {
                "siemens" => "西门子 S7",
                "mitsubishi" => "三菱",
                "xinje" => "信捷",
                "modbus" => "Modbus",
                "codesys" => "CODESYS",
                _ => name
            }));

    public static PlatformOptions FromBinding(BindingInfo binding)
    {
        string Read(params string[] keys)
        {
            var key = keys.FirstOrDefault(binding.PlcFilter.ContainsKey);
            if (key == null) return "";
            var value = binding.PlcFilter[key];
            return value.ValueKind == JsonValueKind.Array
                ? string.Join(", ", value.EnumerateArray().Select(item => item.ToString()))
                : value.ToString();
        }

        return binding.PlcPlatform switch
        {
            Ifa => new(Read("include_gvls"), Read("ifa_mode") == "openapi",
                Read("ifa_addr") is { Length: > 0 } address ? address : LocalAddress),
            Table or Xml => new(Vendor: Read("include_vendors", "vendors", "vendor"),
                Prefixes: Read("include_prefixes", "prefixes", "prefix")),
            _ => new()
        };
    }

    public static bool HasRawRoot(BindingInfo binding) =>
        binding.PlcFilter.TryGetValue("raw_root", out var value) && !string.IsNullOrWhiteSpace(value.ToString());

    public PlatformIssue? Prepare(BindingInfo original, BindingInfo draft, out BindingInfo result)
    {
        result = original;
        var driverId = string.IsNullOrWhiteSpace(draft.HmiDriver) ? "auto" : draft.HmiDriver.Trim();
        var mode = ExecutionBadge.NormalizeMode(draft.HmiMode);
        var check = DriverCatalog.Check(draft.PlcPlatform, draft.HmiPlatform, driverId, mode);
        var candidate = draft with
        {
            BindingId = original.BindingId,
            Name = draft.Name.Trim(),
            PlcProjectPath = draft.PlcProjectPath.Trim().Trim('"'),
            PlcCpu = draft.PlcCpu.Trim(),
            S7PlusDirectionPolicy = check.ResolvedDriver == "siemens_s7plus" ? draft.S7PlusDirectionPolicy : "native",
            HmiDriver = driverId,
            HmiMode = mode,
            HmiOptions = new(draft.HmiOptions),
            HmiProjectPath = draft.HmiProjectPath.Trim().Trim('"'),
            HmiDevice = draft.HmiDevice.Trim()
        };
        var error = Validate(candidate);
        if (error is not null) return error;
        if (!check.Compatible) return new(nameof(BindingInfo.HmiDriver), check.Reason);
        return PrepareFilter(original, candidate, out result);
    }

    // A PLC probe does not depend on binding name, target HMI or a previously exported XML tree.
    public PlatformIssue? PrepareCpuInspection(BindingInfo original, string platform, string path, out BindingInfo source)
    {
        var candidate = original with { PlcPlatform = platform, PlcProjectPath = path.Trim().Trim('"'), PlcCpu = "" };
        source = original;
        var issue = ValidateSource(candidate);
        if (issue != null) return issue;
        var options = this with { UseOpenApi = false, IfaAddress = LocalAddress };
        issue = options.PrepareFilter(original, candidate, out source);
        if (issue != null) return issue;
        // The inspection endpoint accepts source filters, but rejects local tool and replay settings.
        foreach (var key in source.PlcFilter.Keys.ToArray())
        {
            var name = key.TrimStart('-').Replace('-', '_').ToLowerInvariant();
            if (name is "raw_root" or "ifa_addr" or "ifa_tool" or "ifa_tool_path" or "tool" or "tool_path"
                or "collector_path" or "skill_root" || (name == "ifa_mode" && platform != Ifa))
                source.PlcFilter.Remove(key);
        }
        return null;
    }

    private PlatformIssue? PrepareFilter(BindingInfo original, BindingInfo candidate, out BindingInfo result)
    {
        result = original;
        bool changed = original.PlcPlatform != candidate.PlcPlatform;
        var previous = changed ? new PlatformOptions() : FromBinding(original);
        var filter = new Dictionary<string, JsonElement>(original.PlcFilter);
        if (changed || (candidate.PlcPlatform == Ifa && UseOpenApi != previous.UseOpenApi) ||
            candidate.PlcCpu != original.PlcCpu ||
            !string.Equals(candidate.PlcProjectPath, original.PlcProjectPath, StringComparison.OrdinalIgnoreCase))
            filter.Remove("raw_root");
        if (changed)
        {
            // Remove only known source-specific settings. Keep any extension keys.
            foreach (var key in new[] { "ifa_mode", "ifa_addr", "ifa_device_id", "no_inoapp",
                "include_gvls", "exclude_gvls", "vendor", "default_vendor", "include_prefixes", "exclude_prefixes",
                "path_prefix", "include_containers", "exclude_containers", "include_vendors",
                "vendors", "exclude_vendors", "prefix", "prefixes", "include_groups", "exclude_groups", "groups", "group" })
                filter.Remove(key);
        }

        void SetList(string key, string text, string oldText)
        {
            if (text == oldText) return; // Keep existing scalar and list encodings intact.
            string[] names = text.Split(new[] { ',', '，', ';', '；', '\r', '\n' },
                StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries)
                .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            if (names.Length == 0) filter.Remove(key);
            else filter[key] = JsonSerializer.SerializeToElement(names);
        }

        if (candidate.PlcPlatform == Ifa)
        {
            SetList("include_gvls", Gvls, previous.Gvls);
            var address = string.IsNullOrWhiteSpace(IfaAddress) ? LocalAddress : IfaAddress.Trim().TrimEnd('/').ToLowerInvariant();
            if (address is not (LocalAddress or "http://localhost:9000"))
                return new(nameof(IfaAddress), "iFA 接口地址只可填 http://127.0.0.1:9000 或 http://localhost:9000。");
            filter["ifa_addr"] = JsonSerializer.SerializeToElement(address);
            filter["ifa_mode"] = JsonSerializer.SerializeToElement(UseOpenApi ? "openapi" : "offline");
        }
        if (candidate.PlcPlatform is Table or Xml)
        {
            if (Prefixes != previous.Prefixes)
            {
                filter.Remove("prefix");
                filter.Remove("prefixes");
                SetList("include_prefixes", Prefixes, previous.Prefixes);
            }
            if (Vendor != previous.Vendor)
            {
                filter.Remove("vendors");
                filter.Remove("include_vendors");
                filter.Remove("default_vendor");
                if (string.IsNullOrWhiteSpace(Vendor)) filter.Remove("vendor");
                else filter["vendor"] = JsonSerializer.SerializeToElement(Vendor.Trim());
            }
        }
        result = candidate with { PlcFilter = filter };
        return null;
    }

    private static PlatformIssue? ValidateSource(BindingInfo binding)
    {
        if (binding.PlcPlatform is not (Tia or Ifa or Table or Xml))
            return new(nameof(binding.PlcPlatform), "请选择 PLC 软件或文件类型。");
        string path = binding.PlcProjectPath;
        bool folder = binding.PlcPlatform == Ifa && (Path.EndsInDirectorySeparator(path) || !Path.HasExtension(path));
        if (!IsFullPath(folder ? Path.TrimEndingDirectorySeparator(path) : path))
            return new(nameof(binding.PlcProjectPath), "请填写 PLC 工程或变量文件的完整路径。");
        string ext = Path.GetExtension(path).ToLowerInvariant();
        bool matches = binding.PlcPlatform switch
        {
            Tia => Regex.IsMatch(ext, @"^\.ap[0-9]+(_[0-9]+)?$"),
            Ifa => folder || ext is ".fasln" or ".inoapp",
            Table => ext is ".csv" or ".tsv" or ".xlsx",
            Xml => ext == ".xml",
            _ => false
        };
        return matches ? null : new(nameof(binding.PlcProjectPath), Hint(binding.PlcPlatform));
    }

    private static PlatformIssue? Validate(BindingInfo binding)
    {
        if (binding.Name.Length == 0) return new(nameof(binding.Name), "请填写工程名称。");
        if (ValidateSource(binding) is { } issue) return issue;
        if (binding.HmiPlatform is not ("mcgs_stu" or "mcgs_pro"))
            return new(nameof(binding.HmiPlatform), "请选择触摸屏组态软件。");
        if (binding.HmiDevice.Length == 0) return new(nameof(binding.HmiDevice), "请填写触摸屏工程中的设备名称。");
        string expected = binding.HmiPlatform == "mcgs_pro" ? ".MCP" : ".MCS";
        if (!IsFullPath(binding.HmiProjectPath) || !binding.HmiProjectPath.EndsWith(expected, StringComparison.OrdinalIgnoreCase))
            return new(nameof(binding.HmiProjectPath), $"请填写 {expected} 工程文件的完整路径。");
        if (binding.SyncPolicy is not ("option_a" or "option_b"))
            return new(nameof(binding.SyncPolicy), "请选择自动同步或手动确认。");
        if (binding.S7PlusDirectionPolicy is not ("native" or "tia"))
            return new(nameof(binding.S7PlusDirectionPolicy), "请选择读写权限设置。");
        return null;
    }

    private static bool IsFullPath(string path) =>
        Path.IsPathFullyQualified(path) && path.IndexOfAny(Path.GetInvalidPathChars()) < 0 &&
        path.IndexOfAny(['*', '?']) < 0 && path.IndexOf(':', 2) < 0 &&
        !string.IsNullOrWhiteSpace(Path.GetFileNameWithoutExtension(path));
}
