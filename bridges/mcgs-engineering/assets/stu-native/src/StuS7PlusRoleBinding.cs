using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;

// In-process bridge helpers. The addresses are recovered anew from file-backed
// executable sections and MSVC RTTI, then compared to the loaded module.
internal sealed partial class StuS7PlusRoleBinding
{
    private const string Frame = "55 8B EC 6A FF 68 ?? ?? ?? ?? 64 A1 00 00 00 00 50 ";
    private const string Cookie = "A1 ?? ?? ?? ?? 33 C5 50 8D 45 F4 64 A3 00 00 00 00 ";
    private sealed class Site
    {
        internal int Rva, Length;
        internal bool Code, Iat;
    }
    private readonly PeImage ui;
    private readonly PeImage ag;
    private readonly string path, companionPath;
    private readonly Dictionary<string, Site> roles = new Dictionary<string, Site>(StringComparer.Ordinal);

    internal IntPtr UiBase { get; private set; }
    internal IntPtr UiModule { get { return UiBase; } }
    internal IntPtr AgLinkBase { get; private set; }
    internal IntPtr AgLink { get { return AgLinkBase; } }
    internal int ControllerDeviceOffset { get { return 8; } }
    internal int DeviceTagManagerOffset { get { return 0x50; } }
    internal int DeviceProjectKeyOffset { get; private set; }
    internal int DeviceTagManagerOwnerOffset { get { return DeviceTagManagerOffset + 4; } }
    internal int ParserRecordBytes { get { return 120; } }
    internal int MemoryBufferBytes { get { return 0x28; } }
    internal IntPtr NarrowStringAssign { get { return Bound("NarrowStringAssign"); } }
    // Only the optional metadata probe allocates native narrow strings. Resolve
    // scalar operator delete from the same UI's named import before allocating.
    internal IntPtr NativeDelete {
        get {
            const string symbol = "??3@YAXPAX@Z";
            Check(UiBase != IntPtr.Zero && IntPtr.Size == 4, "Native string release needs the loaded x86 driver.");
            string provider = null;
            int slot = ui.ImportName(null, symbol, name => provider = name);
            Check(!String.IsNullOrEmpty(provider), "Missing operator delete provider.");
            ui.VerifyLoaded(UiBase, new Site { Rva = slot, Length = IntPtr.Size, Iat = true });
            IntPtr imported = Marshal.ReadIntPtr(IntPtr.Add(UiBase, slot));
            IntPtr runtime = GetModuleHandle(provider);
            Check(runtime != IntPtr.Zero && imported != IntPtr.Zero && GetProcAddress(runtime, symbol) == imported,
                "The driver's scalar operator delete import does not match its loaded runtime.");
            return imported;
        }
    }
    internal IntPtr ParserFactory { get { return Bound("ParserFactory"); } }
    internal IntPtr ParserAttachApi { get { return Bound("ParserAttachApi"); } }
    internal IntPtr ParserParse { get { return Bound("ParserParse"); } }
    internal IntPtr ParserRecords { get { return Bound("ParserRecords"); } }
    internal IntPtr ReleaseParserOwner { get { return Bound("ReleaseParserOwner"); } }
    internal IntPtr ManagerImportParser { get { return Bound("ManagerImportParser"); } }
    internal IntPtr DeviceCacheRead { get { return Bound("DeviceCacheRead"); } }
    internal IntPtr DeviceCacheOwnerVtable { get { return Bound("DeviceCacheOwnerVtable"); } }
    internal IntPtr BufferCreate { get { return Bound("BufferCreate"); } }
    internal IntPtr BufferDestroy { get { return Bound("BufferDestroy"); } }
    internal IntPtr BufferAttach { get { return Bound("BufferAttach"); } }
    internal IntPtr ManagerSerialize { get { return Bound("ManagerSerialize"); } }
    internal IntPtr ManagerDeserialize { get { return Bound("ManagerDeserialize"); } }
    internal IntPtr ManagerGetTree { get { return Bound("ManagerGetTree"); } }
    internal IntPtr AddSelectedPath { get { return Bound("AddSelectedPath"); } }
    internal IntPtr GetSelectedChannelInfos { get { return Bound("GetSelectedChannelInfos"); } }
    internal IntPtr FreeSelectedChannelInfos { get { return Bound("FreeSelectedChannelInfos"); } }
    internal IntPtr ParserVtable { get { return Bound("ParserVtable"); } }
    internal IntPtr ControllerVtable { get { return Bound("ControllerVtable"); } }
    internal IntPtr DeviceVtable { get { return Bound("DeviceVtable"); } }
    internal IntPtr BufferVtable { get { return Bound("BufferVtable"); } }
    internal IntPtr ManagerOwnerVtable { get { return Bound("ManagerOwnerVtable"); } }
    internal IntPtr MfcCStringAssign { get { return Mfc("MfcCStringAssign", 1516); } }
    internal IntPtr MfcCStringConstruct { get { return Mfc("MfcCStringConstruct", 296); } }
    internal IntPtr MfcCStringDestroy { get { return Mfc("MfcCStringDestroy", 1039); } }

    private StuS7PlusRoleBinding(string image, IntPtr module, IntPtr agModule, string agPath)
    {
        path = Path.GetFullPath(image);
        ui = new PeImage(path);
        companionPath = agPath;
        if (companionPath != null) {
            ag = new PeImage(companionPath);
            foreach (string export in CompanionExports) ag.ExportRva(export);
        }
        UiBase = module;
        AgLinkBase = agModule;
        LocateRoles();
        if (module == IntPtr.Zero)
            return;
        Check(IntPtr.Size == 4, "S7Plus loaded binding requires x86.");
        RequireModulePath(module, path);
        foreach (Site site in roles.Values)
            ui.VerifyLoaded(module, site);
        if (agModule != IntPtr.Zero)
            RequireModulePath(agModule, agPath);
    }

    internal static StuS7PlusRoleBinding Locate(string image)
    {
        return new StuS7PlusRoleBinding(image, IntPtr.Zero, IntPtr.Zero, null);
    }

    internal static StuS7PlusRoleBinding Resolve(IntPtr module, string image)
    {
        string folder = Path.GetDirectoryName(Path.GetFullPath(image));
        string sibling = SelectCompanion(Directory.EnumerateFiles(folder, "AGLink*.dll", SearchOption.TopDirectoryOnly),
            file => GetModuleHandle(file) != IntPtr.Zero);
        return Resolve(module, image, GetModuleHandle(sibling), sibling);
    }

    internal static string SelectCompanion(IEnumerable<string> files, Func<string, bool> loaded)
    {
        var candidates = files.Where(file => Path.GetExtension(file).Equals(".dll", StringComparison.OrdinalIgnoreCase))
            .ToList();
        var active = candidates.Where(loaded).ToList();
        if (active.Count != 0) candidates = active;
        // Prefer the driver's conventional companion when there is more than one helper.
        if (candidates.Count > 1) {
            string standard = candidates.FirstOrDefault(file =>
                String.Equals(Path.GetFileName(file), "AGLink40.dll", StringComparison.OrdinalIgnoreCase));
            if (standard != null) return standard;
        }
        Check(candidates.Count == 1, "A unique AGLink companion was not found next to the S7Plus driver.");
        return candidates[0];
    }

    internal static StuS7PlusRoleBinding Resolve(IntPtr module, string image, IntPtr agModule, string agPath)
    {
        Check(module != IntPtr.Zero, "Selected S7Plus UI is not loaded.");
        string sibling = Path.GetFullPath(agPath);
        Check(String.Equals(Path.GetDirectoryName(sibling), Path.GetDirectoryName(Path.GetFullPath(image)),
                StringComparison.OrdinalIgnoreCase) && Path.GetFileName(sibling).StartsWith("AGLink", StringComparison.OrdinalIgnoreCase)
                && Path.GetExtension(sibling).Equals(".dll", StringComparison.OrdinalIgnoreCase),
            "The AGLink companion must be a driver-sibling DLL.");
        // Some workflows resolve roles before the sibling has been loaded. They
        // can inspect or report the role set, but AgLinkExport requires a handle.
        return new StuS7PlusRoleBinding(image, module, agModule, sibling);
    }

    internal Dictionary<string, object> Describe()
    {
        var report = new Dictionary<string, object>(StringComparer.Ordinal);
        foreach (KeyValuePair<string, Site> row in roles)
            report.Add(row.Key, new Dictionary<string, object> {
                { "rva", "0x" + row.Value.Rva.ToString("x", CultureInfo.InvariantCulture) },
                { "checked_bytes", row.Value.Length }, { "executable", row.Value.Code },
            });
        return new Dictionary<string, object> {
            { "image_path", path }, { "mode", "current_pe_opcode_and_rtti" },
            { "loaded_bytes_verified", UiBase != IntPtr.Zero },
            { "aglink_loaded_exact_sibling", AgLinkBase != IntPtr.Zero },
            { "aglink_path", companionPath },
            { "controller_device_offset", ControllerDeviceOffset },
            { "device_tag_manager_offset", DeviceTagManagerOffset },
            { "device_project_key_offset", DeviceProjectKeyOffset },
            { "device_tag_manager_owner_offset", DeviceTagManagerOwnerOffset },
            { "roles", report },
        };
    }

    internal IntPtr UiRva(int rva, bool executable)
    {
        Check(UiBase != IntPtr.Zero, "No live S7Plus module has been bound.");
        ui.Validate(rva, 1, executable);
        return IntPtr.Add(UiBase, rva);
    }

    internal IntPtr UiExport(string name) { return Export(ui, UiBase, name); }
    internal IntPtr AgLinkExport(string name) { return Export(ag, AgLinkBase, name); }

    internal int AgLinkApiSlot(string name)
    {
        int nameRva = Unique(ui.Find(Encoding.ASCII.GetBytes(name + "\0").Select(value => (int)value).ToArray(),
            false), name + " resolver literal");
        int iat = ui.ImportName("kernel32.dll", "GetProcAddress");
        int[] resolverPattern = Mask("8B 35 ?? ?? ?? ??");
        var resolverSites = ui.References(iat).Where(site =>
            ui.IsInCode(site - 2, resolverPattern.Length) && ui.Matches(site - 2, resolverPattern)).ToArray();
        var candidates = new List<Tuple<int, int, int, int>>();
        foreach (int operand in ui.References(nameRva))
        {
            int push = operand - 1;
            if (!ui.IsInCode(push, 5) || !ui.Matches(push, Mask("68 ?? ?? ?? ??")))
                continue;
            int[] origins = resolverSites.Where(site => push > site && push - site < 0x4000).Take(2).ToArray();
            if (origins.Length != 1)
                continue;
            int resolverCall = ui.FirstOpcodePair(push + 5, 30, 0xff, 0xd6);
            if (resolverCall < 0)
                continue;
            int nextCall = ui.FirstOpcodePair(resolverCall + 2, 42, 0xff, 0xd6);
            if (nextCall < 0)
                continue;
            for (int at = resolverCall + 2; at + 3 <= nextCall; ++at)
            {
                int slot = ui.ApiStoreSlot(at, nextCall);
                if (slot >= 0)
                {
                    candidates.Add(Tuple.Create(push, nextCall + 2 - push, slot, origins[0] - 2));
                    break;
                }
            }
        }
        Check(candidates.Count == 1, "S7Plus AGLink symbol-table slot missing or ambiguous: " + name);
        Tuple<int, int, int, int> row = candidates[0];
        Check(row.Item3 > 0 && row.Item3 <= 0x39c && (row.Item3 & 3) == 0,
            "S7Plus AGLink API slot exceeds the verified dispatch object: " + name);
        if (UiBase != IntPtr.Zero)
        {
            ui.VerifyLoaded(UiBase, new Site { Rva = row.Item4, Length = resolverPattern.Length, Code = true });
            ui.VerifyLoaded(UiBase, new Site { Rva = row.Item1, Length = row.Item2, Code = true });
        }
        return row.Item3;
    }

    private static IntPtr Export(PeImage image, IntPtr module, string name)
    {
        Check(image != null && module != IntPtr.Zero, "No exact loaded module for " + name);
        int rva = image.ExportRva(name);
        image.VerifyLoaded(module, new Site { Rva = rva, Length = 16, Code = true });
        IntPtr entry = GetProcAddress(module, name);
        Check(entry == IntPtr.Add(module, rva), "Loaded export address disagrees: " + name);
        return entry;
    }

    private IntPtr Mfc(string name, int ordinal)
    {
        IntPtr address = Marshal.ReadIntPtr(Bound(name));
        IntPtr mfc = GetModuleHandle("mfc110u.dll");
        Check(mfc != IntPtr.Zero && address != IntPtr.Zero
            && address == GetProcAddressOrdinal(mfc, new IntPtr(ordinal)),
            "Loaded MFC IAT disagrees with ordinal witness: " + name);
        return address;
    }

    private IntPtr Bound(string name)
    {
        Site site = roles[name];
        return UiRva(site.Rva, site.Code);
    }

    private void Add(string name, int rva, int length, bool code, bool iat = false)
    {
        ui.Validate(rva, length, code);
        roles.Add(name, new Site { Rva = rva, Length = length, Code = code, Iat = iat });
    }

    private int Code(string name, string value, int branch = -1, int target = -1)
    {
        int[] pattern = Mask(value);
        IEnumerable<int> hits = ui.Find(pattern, true);
        if (branch >= 0)
            hits = hits.Where(at => ui.Rel32(at + branch) == target);
        int rva = Unique(hits, name);
        Add(name, rva, pattern.Length, true);
        return rva;
    }

    private int Table(string name, string type, int slots)
    {
        int table = ui.PrimaryTable(type, slots);
        Add(name, table, slots * 4, false);
        Add(name + "ColLink", table - 4, 4, false);
        return table;
    }

    private void ExpectCode(string name, int rva, string value)
    {
        int[] pattern = Mask(value);
        Check(ui.Matches(rva, pattern), "Unexpected code for S7Plus role " + name);
        Add(name, rva, pattern.Length, true);
    }

    private static int[] Mask(string value)
    {
        return value.Split(' ').Select(token => token == "??" ? -1
            : Int32.Parse(token, NumberStyles.HexNumber, CultureInfo.InvariantCulture)).ToArray();
    }

    private static int Unique(IEnumerable<int> values, string name)
    {
        int[] hits = values.Distinct().Take(2).ToArray();
        Check(hits.Length == 1, "S7Plus ABI role missing or ambiguous: " + name);
        return hits[0];
    }

    private static void Check(bool condition, string detail)
    {
        if (!condition)
            throw new InvalidDataException(detail);
    }

    private static void RequireModulePath(IntPtr module, string expected)
    {
        var text = new StringBuilder(32768);
        uint copied = GetModuleFileName(module, text, (uint)text.Capacity);
        Check(copied > 0 && copied < text.Capacity - 1
            && String.Equals(Path.GetFullPath(text.ToString()), Path.GetFullPath(expected), StringComparison.OrdinalIgnoreCase),
            "Loaded module path disagrees: " + expected);
    }

    [DllImport("kernel32.dll", EntryPoint = "GetModuleHandleW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern IntPtr GetModuleHandle(string name);
    [DllImport("kernel32.dll", EntryPoint = "GetModuleFileNameW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint GetModuleFileName(IntPtr module, StringBuilder name, uint size);
    [DllImport("kernel32.dll", CharSet = CharSet.Ansi, ExactSpelling = true)]
    private static extern IntPtr GetProcAddress(IntPtr module, string name);
    [DllImport("kernel32.dll", EntryPoint = "GetProcAddress", ExactSpelling = true)]
    private static extern IntPtr GetProcAddressOrdinal(IntPtr module, IntPtr ordinal);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    private static extern UIntPtr VirtualQuery(IntPtr address, out Region region, UIntPtr size);
    [StructLayout(LayoutKind.Sequential)]
    private struct Region
    {
        internal IntPtr BaseAddress;
        internal IntPtr AllocationBase;
        internal uint AllocationProtect;
        internal UIntPtr RegionSize;
        internal uint State, Protect, Type;
    }

    private void LocateRoles()
    {
        int parser = Table("ParserVtable", ".?AVSiemensS7PlusFileparser@SiemensS7Plus@@", 5);
        int parserOwner = Table("ParserOwnerVtable",
            ".?AV?$_Ref_count_obj@VSiemensS7PlusFileparser@SiemensS7Plus@@@std@@", 4);
        int device = Table("DeviceVtable", ".?AVSiemensS7PlusDeviceCtrl@SiemensS7Plus@@", 42);
        int wrapper = Table("ControllerVtable",
            ".?AV?$interface_wraper@VSiemensS7PlusDeviceCtrl@SiemensS7Plus@@@@", 29);
        int buffer = Table("BufferVtable", ".?AVMemoryBuffer@utils@@", 9);
        Table("ManagerOwnerVtable", ".?AV?$_Ref_count_obj@VDeviceTagAddress@DevTagAddressNS@@@std@@", 4);
        Table("DeviceCacheOwnerVtable", ".?AV?$_Ref_count@VTagBinaryMgr@@@std@@", 4);

        int create = ui.ExportRva("CreateDeviceCtrl");
        ExpectCode("CreateController", create,
            "6A 0C E8 ?? ?? ?? ?? 83 C4 04 85 C0 74 ?? 8B C8 E9 ?? ?? ?? ?? 33 C0 C3");
        ExpectCode("DestroyController", ui.ExportRva("DestroyDeviceCtrl"),
            "55 8B EC 8B 4D 08 85 C9 74 ?? 8B 01 6A 01 FF 10 B8 01 00 00 00 5D C2 04 00");
        int construct = ui.Rel32(create + 16);
        ExpectCode("WrapperConstructorWitness", construct, Frame + "83 EC 08 56 57 " + Cookie +
            "8B F1 89 75 F0 C7 46 04 ?? ?? ?? ?? C7 06 ?? ?? ?? ?? C7 46 04 ?? ?? ?? ?? 68 A4 00 00 00 C7 45 FC 00 00 00 00 C7 46 08 00 00 00 00 E8 ?? ?? ?? ?? 8B F8 83 C4 04 89 7D EC C6 45 FC 01 85 FF 74 ?? 8B CF E8 ?? ?? ?? ?? C7 07 ?? ?? ?? ?? C7 47 04 ?? ?? ?? ??");
        Check(ui.Relocated(construct + 53) == wrapper && ui.Relocated(construct + 113) == device,
            "Controller constructor RTTI differs.");
        ExpectCode("ControllerDeviceStore", construct + 167, "89 7E 08 8B C6");

        int factory = Code("ParserFactory", Frame + "83 EC 0C 56 " + Cookie +
            "68 8C 00 00 00 C7 45 FC 00 00 00 00 C7 45 F0 00 00 00 00 E8 ?? ?? ?? ?? 8B F0 83 C4 04 89 75 EC C7 45 FC 01 00 00 00 85 F6 74 ?? C7 46 04 01 00 00 00 C7 46 08 01 00 00 00 8D 4E 0C C7 06 ?? ?? ?? ??");
        Check(ui.Relocated(factory + 100) == parserOwner, "Parser factory owner RTTI differs.");
        int attach = Code("ParserAttachApi",
            "55 8B EC 8B 45 08 53 8B 18 56 57 8B 78 04 8B F1 85 FF 74 ?? 8D 47 08 B9 01 00 00 00 F0 0F C1 08 8B 4E 1C 85 C9 74 ?? 8D 41 08 83 CA FF F0 0F C1 10 75 ?? 8B 01 FF 50 04 89 7E 1C 5F 89 5E 18 5E 5B 5D C2 04 00");
        int parse = Code("ParserParse", Frame + "83 EC 28 53 56 57 " + Cookie +
            "8B F9 89 7D E8 33 DB 89 5D D8 8D 4F 64 C7 47 60 FF FF FF FF FF 15 ?? ?? ?? ?? 8B 47 6C 8B 77 68");
        int attachCaller = Code("ParserAttachCaller",
            "8B 4F 10 8D 77 10 8D 45 D8 50 E8 ?? ?? ?? ?? 8B 4D D0 E8 ?? ?? ?? ?? 8B 0E 89 45 C4 8D 45 C4 50 C6 45 FC 07 E8 ?? ?? ?? ?? 85 C0 74 ??",
            10, attach);
        Check(ui.Rel32(attachCaller + 36) == parse, "Parser attach/parse call pair differs.");
        ExpectCode("ParserRecords", ui.Relocated(parser + 2 * 4), "8D 41 0C C3");
        ExpectCode("ParserReleaseCaller", attachCaller + 83, "8D 4D D0 E8 ?? ?? ?? ??");
        ExpectCode("ReleaseParserOwner", ui.Rel32(attachCaller + 86),
            "56 8B 71 04 85 F6 74 ?? 57 83 CF FF 8D 4E 04 8B C7 F0 0F C1 01 75 ?? 8B 06 8B CE FF 10 8D 46 08 F0 0F C1 38 4F 75 ?? 8B 06 5F 8B CE 5E FF 60 04 5F 5E C3");

        int import = Code("ManagerImportParser", Frame + "83 EC 2C 53 56 57 " + Cookie +
            "8B F9 89 7D EC 33 D2 89 55 E8 8B 4D 08 89 55 FC 85 C9 74 ?? 8B 01 8D 55 E4 52 FF 50 04 83 38 00");
        Code("ManagerImportCaller", "8B 45 10 8B 4D EC 89 47 04 8B 45 F0 89 07 8B 09 E8 ?? ?? ?? ?? 8B 75 0C 8B F8",
            16, import);
        int bufferCreate = Code("BufferCreate",
            "C7 01 ?? ?? ?? ?? C7 41 04 00 00 00 00 C7 41 08 00 00 00 00 C7 41 0C 00 00 00 00 C7 41 10 00 00 00 00 C7 41 14 00 00 00 00 C7 41 18 00 00 00 00 C7 41 1C 00 00 00 00 C7 41 20 00 00 00 00 C7 41 24 00 00 00 00 8B C1 C3");
        int bufferDestroy = Code("BufferDestroy",
            "56 8B F1 8B 46 04 C7 06 ?? ?? ?? ?? 85 C0 74 ?? 50 FF 15 ?? ?? ?? ?? 83 C4 04 C7 46 04 00 00 00 00 C7 46 08 00 00 00 00 C7 46 0C 00 00 00 00 C7 46 10 00 00 00 00 C7 46 14 00 00 00 00 C7 46 18 00 00 00 00 C7 46 1C 00 00 00 00 C7 46 20 00 00 00 00 C7 46 24 00 00 00 00 5E C3");
        Check(ui.Relocated(bufferCreate + 2) == buffer && ui.Relocated(bufferDestroy + 8) == buffer,
            "Memory buffer constructor/destructor RTTI differs.");
        ExpectCode("BufferAttach", ui.Relocated(buffer + 7 * 4),
            "55 8B EC 51 53 56 8B F1 57 8B 4E 18 8B 56 1C 8B 5E 24 8B 7E 20 8B C1 03 45 0C 89 45 FC 8B C2 13 45 10 3B D8");

        int serializeImpl = Code("ManagerSerializeImpl", Frame + "81 EC 48 01 00 00 53 56 57 " + Cookie +
            "8B F1 8B 5D 08 85 DB 75 ?? 8D 43 65 8B 4D F4 64 89 0D 00 00 00 00 59 5F 5E 5B 8B E5 5D C2 04 00 8D 4D A4 C7 45 9C ?? ?? ?? ?? E8 ?? ?? ?? ??");
        int deserializeImpl = Code("ManagerDeserializeImpl", Frame + "81 EC 20 01 00 00 53 56 57 " + Cookie +
            "89 4D F0 8B 75 08 85 F6 75 ?? 8D 46 65 8B 4D F4 64 89 0D 00 00 00 00 59 5F 5E 5B 8B E5 5D C2 04 00");
        const string managerThunk = "55 8B EC 8B 09 5D E9 ?? ?? ?? ??";
        int serialize = Code("ManagerSerialize", managerThunk, 6, serializeImpl);
        int deserialize = Code("ManagerDeserialize", managerThunk, 6, deserializeImpl);
        Code("ManagerSerializeCaller", "8B 4E 50 8D 85 6C FE FF FF C6 45 FC 11 50 E8 ?? ?? ?? ?? 8D 85 6C FE FF FF", 14, serialize);
        int deserializeCaller = Code("ManagerDeserializeCaller",
            "8B 4E 50 8D 85 54 FF FF FF 50 E8 ?? ?? ?? ?? 8D 8D 54 FF FF FF C6 45 FC 05 E8 ?? ?? ?? ??",
            10, deserialize);
        Check(ui.Rel32(deserializeCaller + 25) == bufferDestroy, "Deserialize destruction witness differs.");

        int treeImpl = Code("ManagerGetTreeImpl",
            "56 8B F1 8B 46 50 85 C0 74 ?? 83 78 08 00 75 ?? 8B 4E 0C E8 ?? ?? ?? ?? 85 C0 74 ?? 8B CE E8 ?? ?? ?? ?? 8B 46 50 5E 8B 40 08 C3 33 C0 5E C3");
        int getTree = Code("ManagerGetTree", "8B 09 E9 ?? ?? ?? ??", 2, treeImpl);
        int deviceGetTree = ui.Relocated(device + 22 * 4);
        ExpectCode("DeviceGetTreeSlot", deviceGetTree, "8B 49 50 E9 ?? ?? ?? ??");
        Check(ui.Rel32(deviceGetTree + 3) == getTree, "Device tree vslot witness differs.");

        int addPath = Code("AddSelectedPathImpl", Frame + "83 EC 0C 53 56 " + Cookie +
            "8B F1 8B 4E 04 32 DB 85 C9 74 ?? E8 ?? ?? ?? ?? 8B C8 85 C9 74 ?? 8B 01 FF 75 08 FF 50 10 89 45 08 85 C0 74 ?? 8D 45 08 50 6A 01 8D 4D E8");
        Code("AddSelectedPath", "55 8B EC 8B 49 64 5D E9 ?? ?? ?? ??", 7, addPath);
        int selected = Code("GetSelectedChannelInfos", Frame + "81 EC FC 00 00 00 53 56 57 " + Cookie +
            "8B 5D 08 8B 5B 10 85 DB 0F 84 ?? ?? ?? ?? 8B 5B 08 85 DB 0F 84 ?? ?? ?? ?? 8B CB E8 ?? ?? ?? ?? 8B 4D 0C 8B 7D 10 6A FF FF 71 08 8B CF 8B F0 E8 ?? ?? ?? ??");
        ExpectCode("FreeSelectedChannelInfos", ui.Rel32(selected + 90), Frame + "83 EC 0C 53 56 57 " + Cookie +
            "8B F9 89 7D EC 8B 5D 08 85 DB 79 ?? E8 ?? ?? ?? ?? 8B 45 0C 85 C0 78 ?? 89 47 10 85 DB 75 ?? 39 5F 04");
        int rootName = Unique(ui.Find(Encoding.ASCII.GetBytes("MCGS_ROOT\0").Select(value => (int)value).ToArray(), false), "S7Plus root name");
        int stringCaller = Code("NarrowStringAssignCaller",
            "6A 09 68 ?? ?? ?? ?? 8D 8D 0C FF FF FF E8 ?? ?? ?? ?? 6A 09 68 ?? ?? ?? ?? 8D 4D D8 C7 45 EC 0F 00 00 00 C7 45 E8 00 00 00 00 C6 45 D8 00 E8 ?? ?? ?? ??");
        int stringAssign = ui.Rel32(stringCaller + 13);
        Check(ui.Relocated(stringCaller + 3) == rootName && ui.Relocated(stringCaller + 21) == rootName
            && ui.Rel32(stringCaller + 46) == stringAssign, "Narrow root string assignment witnesses differ.");
        ExpectCode("NarrowStringAssign", stringAssign,
            "55 8B EC 53 8B 5D 08 56 8B F1 85 DB 74 ?? 8B 4E 14 83 F9 10 72 ?? 8B 06 EB ?? 8B C6 3B D8");

        int saveEntry = ui.Relocated(device + 15 * 4);
        ExpectCode("DeviceSaveConfigSlot", saveEntry, Frame + "81 EC 88 01 00 00 53 56 57 " + Cookie.TrimEnd());
        int cacheCaller = Code("DeviceCacheReadCaller",
            "8B 8E 90 00 00 00 8D 85 54 FF FF FF 50 6A 01 C6 45 FC 12 E8 ?? ?? ?? ?? 8D 85 54 FF FF FF 50 6A 05 8D 8D 0C FF FF FF E8 ?? ?? ?? ??");
        Check(cacheCaller > saveEntry && cacheCaller - saveEntry < 0x800,
            "TLV-5 vendor-cache read call escaped the device serializer body.");
        int cacheRead = ui.Rel32(cacheCaller + 19);
        ExpectCode("DeviceCacheRead", cacheRead, "55 8B EC 8A 45 08 56 57 8B F1 84 C0 75 ?? 8B 7D 0C 8B CF E8 ?? ?? ?? ?? FF 76 04");
        Check(ui.RelativeByteBranch(cacheRead + 12) == cacheRead + 87,
            "Vendor-cache mode branch differs.");
        ExpectCode("DeviceCacheReadMode1", cacheRead + 87,
            "3C 01 75 ?? 8B 7D 0C 8B CF E8 ?? ?? ?? ?? FF 36 E8 ?? ?? ?? ?? 83 C4 04 8B CF 6A 00 50 E8 ?? ?? ?? ?? 8B 36 EB ??");

        LocateProjectKey(construct, bufferCreate, ui.Rel32(cacheCaller + 39));

        Add("MfcCStringAssign", ui.ImportOrdinal("mfc110u.dll", 1516), 4, false, true);
        Add("MfcCStringConstruct", ui.ImportOrdinal("mfc110u.dll", 296), 4, false, true);
        Add("MfcCStringDestroy", ui.ImportOrdinal("mfc110u.dll", 1039), 4, false, true);
    }

    private void LocateProjectKey(int wrapperConstructor, int bufferCreate, int writeTlv)
    {
        int writer = Code("ProjectKeyTlv10Write",
            "FF 50 1C 8B 8E ?? ?? ?? ?? E8 ?? ?? ?? ?? 50 8D 45 C4 50 E8 ?? ?? ?? ?? 83 C4 08 8D 45 EC 6A 00 6A 04 50 8B 45 C4 8D 4D C4 FF 50 1C 8B 4D 08 8D 45 C4 50 6A 0A E8 ?? ?? ?? ??");
        Check(ui.Rel32(writer + 53) == writeTlv, "Project key TLV-10 write target differs from the native outer writer.");
        ExpectCode("ProjectKeyGetterIdentity", ui.Rel32(writer + 9), "8B C1 C3");
        ExpectCode("ProjectKeyNarrowWriter", ui.Rel32(writer + 19),
            "55 8B EC 56 8B 75 08 85 F6 74 ?? 57 8B 7D 0C 6A 00 8B 47 10 6A 04 8D 4D 08 89 45 08 8B 06 51 8B CE FF 50 1C 83 7F 14 10 8B 4F 10 72 ?? 8B 3F 8B 06 6A 00 51 57 8B CE FF 50 1C 5F 5E 5D C3");

        int readTlv = Code("ProjectKeyTlv10Find",
            "E8 ?? ?? ?? ?? 8D 45 A8 50 6A 0A 8B CE C7 45 FC 00 00 00 00 E8 ?? ?? ?? ?? 3C 01 0F 85 ?? ?? ?? ??",
            0, bufferCreate);
        ExpectCode("ProjectKeyTlvLookup", ui.Rel32(readTlv + 20),
            "55 8B EC 83 EC 0C 56 8B 75 08 57 8B 79 30 8B D7 8B 47 04 80 78 0D 00 75 ?? 8D A4 24 00 00 00 00 39 70 10 73 ?? 8B 40 08 EB ?? 8B D0 8B 00 80 78 0D 00 74 ??");
        int reader = readTlv + 57;
        ExpectCode("ProjectKeyTlv10Read", reader,
            "C7 45 EC 0F 00 00 00 C7 45 E8 00 00 00 00 C6 45 D8 00 8D 45 D8 50 8D 45 A8 50 C6 45 FC 01 E8 ?? ?? ?? ?? 8B 8F ?? ?? ?? ?? 83 C4 08 8D 45 D8 50 E8 ?? ?? ?? ??");
        ExpectCode("ProjectKeyNarrowReader", ui.Rel32(reader + 30),
            "55 8B EC 51 53 8B 5D 08 C7 45 FC 00 00 00 00 85 DB 0F 84 ?? ?? ?? ?? 8B 03 6A 00 8B 40 10 6A 04 8D 4D FC 51 8B CB FF D0 84 C0 0F 84 ?? ?? ?? ??");
        ExpectCode("ProjectKeyStringAssign", ui.Rel32(reader + 48),
            "55 8B EC 8B 45 08 3B C8 74 ?? 6A FF 6A 00 50 E8 ?? ?? ?? ?? 5D C2 04 00");

        int create = Code("ProjectKeyAllocateAndStore",
            "6A 18 C6 45 FC 11 E8 ?? ?? ?? ?? 83 C4 04 89 45 E4 C6 45 FC 12 85 C0 74 ?? 8B C8 E8 ?? ?? ?? ?? EB ?? 33 C0 89 86 ?? ?? ?? ??");
        int deviceConstructor = ui.Rel32(wrapperConstructor + 106);
        Check(create > deviceConstructor && create - deviceConstructor < 0x1d0
            && ui.Rel32(create + 6) == ui.Rel32(ui.ExportRva("CreateDeviceCtrl") + 2),
            "Project key allocation is outside the verified device constructor or uses a different allocator.");
        ExpectCode("ProjectKeyStringInitialize", ui.Rel32(create + 27),
            "C7 41 14 0F 00 00 00 C7 41 10 00 00 00 00 C6 01 00 8B C1 C3");
        int offset = ui.Displacement(writer + 5);
        Check(offset > 0 && (offset & (IntPtr.Size - 1)) == 0 && offset == ui.Displacement(reader + 37)
            && offset == ui.Displacement(create + 38),
            "Project key field displacement differs between constructor and TLV-10 read/write.");
        DeviceProjectKeyOffset = offset;
    }

    private sealed class PeImage
    {
        private sealed class Section
        {
            internal int Rva, Raw, Size;
            internal bool Code;
        }
        private readonly byte[] bytes;
        private readonly uint imageBase;
        private readonly int optional;
        private readonly Section[] sections;
        private readonly HashSet<int> relocations = new HashSet<int>();
        private readonly Dictionary<uint, List<int>> relocatedReferences = new Dictionary<uint, List<int>>();

        internal PeImage(string file)
        {
            bytes = File.ReadAllBytes(file);
            Check(bytes.Length >= 0x100 && U16(0) == 0x5a4d, "Missing DOS image header.");
            int pe = checked((int)U32(0x3c));
            Check(pe >= 0x40 && U32(pe) == 0x4550 && U16(pe + 4) == 0x14c,
                "Expected native PE32 I386 image: " + file);
            optional = checked(pe + 24);
            int optionalSize = U16(pe + 20);
            Check(optionalSize >= 144 && U16(optional) == 0x10b && U32(optional + 92) >= 6,
                "Incomplete PE32 optional header.");
            imageBase = U32(optional + 28);
            int count = U16(pe + 6);
            Check(count > 0 && count < 100, "Invalid PE section count.");
            sections = new Section[count];
            int table = checked(optional + optionalSize);
            for (int i = 0; i < count; ++i)
            {
                int at = checked(table + i * 40);
                var section = new Section {
                    Rva = checked((int)U32(at + 12)), Raw = checked((int)U32(at + 20)),
                    Size = checked((int)U32(at + 16)), Code = (U32(at + 36) & 0x20000000) != 0,
                };
                Check(section.Raw <= bytes.Length && section.Size <= bytes.Length - section.Raw,
                    "Unbacked PE section bytes.");
                sections[i] = section;
            }
            for (int i = 0; i < count; ++i)
                for (int j = i + 1; j < count; ++j)
                    Check((long)sections[i].Rva + sections[i].Size <= sections[j].Rva
                        || (long)sections[j].Rva + sections[j].Size <= sections[i].Rva,
                        "Overlapping PE section mapping.");
            ReadRelocations();
        }

        private ushort U16(int at)
        {
            Check(at >= 0 && at <= bytes.Length - 2, "Truncated PE16 field.");
            return BitConverter.ToUInt16(bytes, at);
        }

        private uint U32(int at)
        {
            Check(at >= 0 && at <= bytes.Length - 4, "Truncated PE32 field.");
            return BitConverter.ToUInt32(bytes, at);
        }

        private int Directory(int index) { return checked((int)U32(optional + 96 + index * 8)); }
        private int DirectorySize(int index) { return checked((int)U32(optional + 100 + index * 8)); }
        private uint R32(int rva) { return U32(Offset(rva, 4)); }
        private ushort R16(int rva) { return U16(Offset(rva, 2)); }

        private Section FindSection(int rva, int length)
        {
            return sections.SingleOrDefault(value => rva >= value.Rva
                && (long)rva + length <= (long)value.Rva + value.Size);
        }

        private Section RequireSection(int rva, int length)
        {
            Section section = FindSection(rva, length);
            Check(section != null && length > 0, "Unbacked PE RVA " + rva.ToString("x"));
            return section;
        }

        private int Offset(int rva, int length)
        {
            Section section = RequireSection(rva, length);
            return section.Raw + (rva - section.Rva);
        }

        internal void Validate(int rva, int length, bool code)
        {
            Check(RequireSection(rva, length).Code == code,
                "Unexpected PE section role at RVA " + rva.ToString("x"));
        }

        private bool MatchesRaw(int at, int[] pattern)
        {
            for (int i = 0; i < pattern.Length; ++i)
                if (pattern[i] >= 0 && bytes[at + i] != pattern[i])
                    return false;
            return true;
        }

        internal bool Matches(int rva, int[] pattern)
        {
            return MatchesRaw(Offset(rva, pattern.Length), pattern);
        }

        internal IEnumerable<int> Find(int[] pattern, bool code)
        {
            Check(pattern.Length > 0 && pattern[0] >= 0, "Pattern needs a literal first opcode.");
            foreach (Section section in sections.Where(value => value.Code == code))
            {
                int stop = section.Raw + section.Size - pattern.Length + 1;
                for (int offset = section.Raw; offset < stop;)
                {
                    int hit = Array.IndexOf(bytes, (byte)pattern[0], offset, stop - offset);
                    if (hit < 0)
                        break;
                    if (MatchesRaw(hit, pattern))
                        yield return section.Rva + (hit - section.Raw);
                    offset = hit + 1;
                }
            }
        }

        internal int Displacement(int rva) { return unchecked((int)R32(rva)); }

        internal int RelativeByteBranch(int opcode)
        {
            int at = Offset(opcode, 2);
            return bytes[at] == 0x75 ? checked(opcode + 2 + (sbyte)bytes[at + 1]) : -1;
        }

        internal int Rel32(int opcode)
        {
            int at = Offset(opcode, 5);
            return bytes[at] == 0xe8 || bytes[at] == 0xe9
                ? checked(opcode + 5 + unchecked((int)U32(at + 1))) : -1;
        }

        internal bool HasRelocatedTarget(int from, int target)
        {
            return relocations.Contains(from) && R32(from) == checked(imageBase + (uint)target);
        }

        internal int Relocated(int rva)
        {
            Check(relocations.Contains(rva), "Expected PE HIGHLOW pointer at " + rva.ToString("x"));
            uint address = R32(rva);
            Check(address >= imageBase, "Pointer outside preferred-base image.");
            return checked((int)(address - imageBase));
        }

        private void ReadRelocations()
        {
            int first = Directory(5);
            int end = checked(first + DirectorySize(5));
            for (int at = first; at < end;)
            {
                int page = checked((int)R32(at));
                int size = checked((int)R32(at + 4));
                Check(size >= 8 && (size & 1) == 0 && size <= end - at, "Invalid PE relocation block.");
                for (int i = 8; i < size; i += 2)
                {
                    int entry = R16(at + i);
                    if ((entry >> 12) != 3)
                        continue;
                    int site = checked(page + (entry & 0xfff));
                    if (FindSection(site, 4) == null)
                        continue;
                    relocations.Add(site);
                    uint raw = R32(site);
                    List<int> sites;
                    if (!relocatedReferences.TryGetValue(raw, out sites))
                    {
                        sites = new List<int>();
                        relocatedReferences.Add(raw, sites);
                    }
                    sites.Add(site);
                }
                at += size;
            }
        }

        internal int FirstOpcodePair(int rva, int length, byte opcode, byte operand)
        {
            int at = Offset(rva, length);
            for (int i = 0; i + 2 <= length; ++i)
                if (bytes[at + i] == opcode && bytes[at + i + 1] == operand)
                    return rva + i;
            return -1;
        }

        internal int ApiStoreSlot(int rva, int limit)
        {
            int at = Offset(rva, 3);
            if (bytes[at] != 0x89)
                return -1;
            if (bytes[at + 1] == 0x47)
                return bytes[at + 2];
            if (bytes[at + 1] == 0x87 && rva + 6 <= limit)
                return checked((int)U32(at + 2));
            return -1;
        }

        internal bool IsInCode(int rva, int length)
        {
            Section section = FindSection(rva, length);
            return section != null && section.Code;
        }

        internal IEnumerable<int> References(int rva)
        {
            List<int> sites;
            return relocatedReferences.TryGetValue(checked(imageBase + (uint)rva), out sites)
                ? (IEnumerable<int>)sites : Enumerable.Empty<int>();
        }

        private bool IsCodePointer(int rva)
        {
            if (!relocations.Contains(rva))
                return false;
            int target = Relocated(rva);
            Section section = FindSection(target, 1);
            return section != null && section.Code;
        }

        internal int PrimaryTable(string name, int slots)
        {
            int literal = Unique(Find(Encoding.ASCII.GetBytes(name + "\0").Select(value => (int)value).ToArray(),
                false), name + " TypeDescriptor");
            int td = literal - 8;
            Check(R32(td + 4) == 0, "Unsupported MSVC TypeDescriptor layout.");
            var candidates = new List<int>();
            foreach (int witness in References(td))
            {
                int col = witness - 12;
                if (FindSection(col, 20) == null || !relocations.Contains(col + 16)
                    || R32(col) != 0 || R32(col + 4) != 0 || R32(col + 8) != 0)
                    continue;
                int hierarchy = Relocated(col + 16);
                if (FindSection(hierarchy, 16) == null || R32(hierarchy) != 0
                    || R32(hierarchy + 8) == 0 || !relocations.Contains(hierarchy + 12))
                    continue;
                int bases = Relocated(hierarchy + 12);
                if (!relocations.Contains(bases))
                    continue;
                int self = Relocated(bases);
                if (!relocations.Contains(self) || Relocated(self) != td)
                    continue;
                foreach (int prefix in References(col))
                {
                    Section section = FindSection(prefix, 4 + slots * 4);
                    if (section == null || section.Code)
                        continue;
                    int table = prefix + 4;
                    if (Enumerable.Range(0, slots).All(index => IsCodePointer(table + index * 4)))
                        candidates.Add(table);
                }
            }
            return Unique(candidates, name + " primary vtable");
        }

        private string Ascii(int rva)
        {
            Section section = RequireSection(rva, 1);
            int start = section.Raw + (rva - section.Rva);
            int stop = Array.IndexOf(bytes, (byte)0, start, Math.Min(1024, section.Raw + section.Size - start));
            Check(stop > start, "Invalid PE ASCII string.");
            return Encoding.ASCII.GetString(bytes, start, stop - start);
        }

        internal int ExportRva(string name)
        {
            int table = Directory(0);
            Check(table != 0, "Missing PE export table.");
            int limit = checked((int)R32(table + 20));
            int count = checked((int)R32(table + 24));
            int functions = checked((int)R32(table + 28));
            int names = checked((int)R32(table + 32));
            int ordinals = checked((int)R32(table + 36));
            var candidates = new List<int>();
            for (int i = 0; i < count; ++i)
            {
                if (Ascii(checked((int)R32(names + i * 4))) != name)
                    continue;
                int number = R16(ordinals + i * 2);
                Check(number < limit, "PE export ordinal exceeds function count.");
                int rva = checked((int)R32(functions + number * 4));
                Check(rva < table || rva >= table + DirectorySize(0), "Unexpected forwarded export " + name);
                Validate(rva, 1, true);
                candidates.Add(rva);
            }
            return Unique(candidates, name + " export");
        }

        internal int ImportOrdinal(string name, int ordinal)
        {
            return Import(name, value => value == (0x80000000U | (uint)ordinal), ordinal.ToString(CultureInfo.InvariantCulture));
        }

        internal int ImportName(string dll, string function, Action<string> captureProvider = null)
        {
            return Import(dll, value => (value & 0x80000000U) == 0
                && Ascii(checked((int)value + 2)) == function, function, captureProvider);
        }

        private int Import(string name, Func<uint, bool> matches, string key, Action<string> captureProvider = null)
        {
            var candidates = new List<int>();
            int first = Directory(1);
            int end = checked(first + DirectorySize(1));
            for (int at = first; at + 20 <= end && R32(at + 12) != 0; at += 20)
            {
                string provider = Ascii(checked((int)R32(at + 12)));
                if (name != null && !String.Equals(provider, name, StringComparison.OrdinalIgnoreCase))
                    continue;
                int lookup = checked((int)R32(at));
                int iat = checked((int)R32(at + 16));
                Check(lookup != 0 && iat != 0, "Missing original PE lookup for " + provider);
                for (int i = 0; R32(lookup + i * 4) != 0; ++i)
                    if (matches(R32(lookup + i * 4))) {
                        if (captureProvider != null) captureProvider(provider);
                        candidates.Add(checked(iat + i * 4));
                    }
            }
            return Unique(candidates, name + "!" + key);
        }

        internal void VerifyLoaded(IntPtr module, Site site)
        {
            Validate(site.Rva, site.Length, site.Code);
            IntPtr address = IntPtr.Add(module, site.Rva);
            Region region;
            UIntPtr result = VirtualQuery(address, out region, new UIntPtr((uint)Marshal.SizeOf(typeof(Region))));
            long from = unchecked((uint)address.ToInt32());
            long first = unchecked((uint)region.BaseAddress.ToInt32());
            Check(result != UIntPtr.Zero && region.AllocationBase == module && region.State == 0x1000
                && region.Type == 0x1000000 && (region.Protect & 0x101) == 0 && from >= first
                && from + site.Length <= first + (long)region.RegionSize.ToUInt64()
                && (!site.Code || (region.Protect & 0xf0) != 0),
                "Loaded S7Plus role is outside its expected access region.");
            if (site.Iat)
                return; // Check the loaded target against its exact name or ordinal on use.
            var actual = new byte[site.Length];
            Marshal.Copy(address, actual, 0, actual.Length);
            int at = Offset(site.Rva, site.Length);
            uint delta = unchecked((uint)module.ToInt32() - imageBase);
            for (int i = 0; i < actual.Length; ++i)
            {
                if (i + 4 <= actual.Length && relocations.Contains(site.Rva + i))
                {
                    Check(BitConverter.ToUInt32(actual, i) == unchecked(U32(at + i) + delta),
                        "Loaded S7Plus relocation differs at " + (site.Rva + i).ToString("x"));
                    i += 3;
                }
                else
                    Check(actual[i] == bytes[at + i], "Loaded S7Plus role bytes differ at " + (site.Rva + i).ToString("x"));
            }
        }
    }
}
