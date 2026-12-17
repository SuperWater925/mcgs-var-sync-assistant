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
        Find(driverId)?.DisplayName ?? driverId;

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
        var resolved = driver?.DriverId ?? selected;
        hmiPlatform ??= "mcgs_stu";
        // Recommendations are offline hints. Only the engine can authorize a new combination.
        bool supported = driver != null && driver.CompatiblePlcPlatforms.Contains(plcPlatform)
            && driver.RealWriteHmiPlatforms.Contains(hmiPlatform)
            && ExecutionBadge.ForPlatform(hmiMode, hmiPlatform) == ExecutionBadge.NormalizeMode(hmiMode);
        if (!supported)
            return new(true, "warning", recommended, resolved, false,
                $"“{Label(resolved)}”与{plcName}可先对比变量，写入能力由服务确认。");
        return new(true, "ok", recommended, resolved, true,
            $"推荐使用“{driver!.DisplayName}”，请核对工程中的设备。");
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

    public static string FileFilter(string platform) => (platform switch
    {
        Tia => "博图工程、归档及本地会话|*.ap*;*.als*;*.ams*;*.zap*",
        Ifa => "汇川 iFA 工程 (*.fasln;*.inoapp;*.xml;*.json)|*.fasln;*.inoapp;*.xml;*.json",
        Table => "PLC 变量表 (*.csv;*.tsv;*.txt;*.xlsx;*.xlsm)|*.csv;*.tsv;*.txt;*.xlsx;*.xlsm",
        Xml => "PLC 变量文件（XML） (*.xml)|*.xml",
        "mcgs_stu" => "McgsStu 工程 (*.MCS)|*.MCS",
        "mcgs_pro" => "McgsPro 工程 (*.MCP)|*.MCP",
        _ => "工程文件|*.*"
    }) + "|所有文件 (*.*)|*.*";

    public static string Hint(string platform) => platform switch
    {
        Tia => "选择博图工程、归档或本地会话（.ap、.zap、.als、.ams 加版本号）。默认只在博图已打开的工程中查找 CPU。",
        Ifa => "选择 .fasln、.inoapp、XML、JSON 或工程文件夹。多个全局变量表名称用逗号隔开，留空读取全部。",
        Table => "选择 CSV、TSV、TXT、XLSX 或 XLSM 变量表。可输入品牌或型号。",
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
            Ifa => new(Read("include_gvls"), IsOpenApi(binding.PlcPlatform, binding.PlcFilter),
                Read("ifa_addr") is { Length: > 0 } address ? address : LocalAddress),
            Table or Xml => new(Vendor: Read("include_vendors", "vendors", "vendor"),
                Prefixes: Read("include_prefixes", "prefixes", "prefix")),
            _ => new()
        };
    }

    internal static bool IsOpenApi(string platform, Dictionary<string, JsonElement> filter) =>
        platform == Ifa && filter.TryGetValue("ifa_mode", out var mode) &&
        mode.ValueKind == JsonValueKind.String && "openapi".Equals(mode.GetString()?.Trim(), StringComparison.OrdinalIgnoreCase);

    internal static Dictionary<string, JsonElement> PublicFilter(BindingInfo binding, bool dropRawRoot = false) =>
        BindingOptions.PublicCopy(binding.PlcFilter, dropRawRoot || IsOpenApi(binding.PlcPlatform, binding.PlcFilter));

    public static bool HasRawRoot(BindingInfo binding) =>
        !IsOpenApi(binding.PlcPlatform, binding.PlcFilter) &&
        binding.PlcFilter.TryGetValue("raw_root", out var value) && !string.IsNullOrWhiteSpace(value.ToString());

    // Only the original, persisted OpenAPI binding may keep its empty project path.
    internal bool CanKeepEmptyPath(BindingInfo original, string platform) =>
        platform == Ifa && UseOpenApi && !string.IsNullOrWhiteSpace(original.BindingId) &&
        original.PlcProjectPath == "" && IsOpenApi(original.PlcPlatform, original.PlcFilter);

    public PlatformIssue? Prepare(BindingInfo original, BindingInfo draft, out BindingInfo result)
    {
        result = original;
        var driverId = string.IsNullOrWhiteSpace(draft.HmiDriver) ? "auto" : draft.HmiDriver.Trim();
        var mode = ExecutionBadge.NormalizeMode(draft.HmiMode);
        var candidate = draft with
        {
            BindingId = original.BindingId,
            Name = draft.Name.Trim(),
            PlcProjectPath = draft.PlcProjectPath.Trim().Trim('"'),
            PlcCpu = draft.PlcCpu.Trim(),
            HmiDriver = driverId,
            HmiMode = mode,
            HmiOptions = BindingOptions.PublicCopy(draft.HmiOptions),
            HmiProjectPath = draft.HmiProjectPath.Trim().Trim('"'),
            HmiDevice = draft.HmiDevice.Trim()
        };
        var error = Validate(original, candidate);
        if (error is not null) return error;
        return PrepareFilter(original, candidate, out result);
    }

    // A PLC probe does not depend on binding name, target HMI or a previously exported XML tree.
    public PlatformIssue? PrepareCpuInspection(BindingInfo original, string platform, string path, out BindingInfo source)
    {
        var candidate = original with { PlcPlatform = platform, PlcProjectPath = path.Trim().Trim('"'), PlcCpu = "" };
        source = original;
        var issue = ValidateSource(original, candidate);
        if (issue != null) return issue;
        return PrepareFilter(original, candidate, out source, cpuProbe: true);
    }

    private PlatformIssue? PrepareFilter(BindingInfo original, BindingInfo candidate, out BindingInfo result, bool cpuProbe = false)
    {
        result = original;
        bool changed = original.PlcPlatform != candidate.PlcPlatform;
        var previous = changed ? new PlatformOptions() : FromBinding(original);
        var address = string.IsNullOrWhiteSpace(IfaAddress) ? previous.IfaAddress : IfaAddress.Trim();
        var filter = PublicFilter(original, dropRawRoot: cpuProbe || changed ||
            candidate.PlcCpu != original.PlcCpu ||
            !EngineApiClient.SamePath(candidate.PlcProjectPath, original.PlcProjectPath) ||
            candidate.PlcPlatform == Ifa && (UseOpenApi || address != previous.IfaAddress));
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
            var names = SplitFilter(text).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            if (names.Length == 0) filter.Remove(key);
            else filter[key] = JsonSerializer.SerializeToElement(names);
        }

        if (candidate.PlcPlatform == Ifa)
        {
            SetList("include_gvls", Gvls, previous.Gvls);
            if (UseOpenApi && (!Uri.TryCreate(address, UriKind.Absolute, out var endpoint) ||
                endpoint.Scheme is not ("http" or "https") || endpoint.Host.Length == 0 || endpoint.Port == 0))
                return new(nameof(IfaAddress), "请填写有效的 HTTP 或 HTTPS 接口地址。");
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

    // A separator inside a quoted PLC identifier or a multidimensional
    // subscript belongs to the symbol, not to the surrounding filter list.
    private static IEnumerable<string> SplitFilter(string text)
    {
        int first = 0, depth = 0;
        bool quoted = false;
        for (int i = 0; i < text.Length; i++)
        {
            char c = text[i];
            if (c == '"') quoted = !quoted;
            if (quoted) continue;
            if (c == '[') depth++;
            if (c == ']' && depth > 0) depth--;
            if (depth != 0 || c is not (',' or '，' or ';' or '；' or '\r' or '\n' or '\t')) continue;
            var item = text[first..i].Trim();
            if (item.Length > 0) yield return item;
            first = i + 1;
        }
        var last = text[first..].Trim();
        if (last.Length > 0) yield return last;
    }

    private PlatformIssue? ValidateSource(BindingInfo original, BindingInfo binding)
    {
        if (binding.PlcPlatform is not (Tia or Ifa or Table or Xml))
            return new(nameof(binding.PlcPlatform), "请选择 PLC 软件或文件类型。");
        if (binding.PlcProjectPath == "" && CanKeepEmptyPath(original, binding.PlcPlatform)) return null;
        return IsFullPath(binding.PlcProjectPath) ? null :
            new(nameof(binding.PlcProjectPath), "请填写 PLC 工程或变量文件的完整路径。");
    }

    public static string PathHint(string platform, string path)
    {
        path = path.Trim().Trim('"');
        if (path.Length == 0 || Directory.Exists(path)) return Hint(platform);
        string ext = Path.GetExtension(path).ToLowerInvariant();
        bool expected = platform switch
        {
            Tia => Regex.IsMatch(ext, @"^\.(?:ap|als|ams|zap)\d+(?:_\d+)?$"),
            Ifa => ext is ".fasln" or ".inoapp" or ".json" or ".xml",
            Table => ext is ".csv" or ".tsv" or ".txt" or ".xlsx" or ".xlsm",
            Xml => ext == ".xml",
            _ => true
        };
        return expected ? Hint(platform) : "文件扩展名不常见，读取时将由服务检查格式。" + Hint(platform);
    }

    private PlatformIssue? Validate(BindingInfo original, BindingInfo binding)
    {
        if (binding.Name.Length == 0) return new(nameof(binding.Name), "请填写工程名称。");
        if (ValidateSource(original, binding) is { } issue) return issue;
        if (binding.HmiPlatform is not ("mcgs_stu" or "mcgs_pro"))
            return new(nameof(binding.HmiPlatform), "请选择触摸屏组态软件。");
        if (!IsFullPath(binding.HmiProjectPath))
            return new(nameof(binding.HmiProjectPath), "请填写触摸屏工程文件的完整路径。");
        if (binding.SyncPolicy is not ("option_a" or "option_b"))
            return new(nameof(binding.SyncPolicy), "请选择自动同步或手动确认。");
        if (binding.S7PlusDirectionPolicy is not ("native" or "tia"))
            return new(nameof(binding.S7PlusDirectionPolicy), "请选择读写权限设置。");
        return null;
    }

    internal static bool IsFullPath(string path)
    {
        if (!Path.IsPathFullyQualified(path) || path.IndexOfAny(Path.GetInvalidPathChars()) >= 0) return false;
        var plain = path.StartsWith(@"\\?\", StringComparison.Ordinal) ? path[4..] : path;
        return plain.IndexOfAny(['*', '?']) < 0 && plain.IndexOf(':', Math.Min(2, plain.Length)) < 0;
    }
}
