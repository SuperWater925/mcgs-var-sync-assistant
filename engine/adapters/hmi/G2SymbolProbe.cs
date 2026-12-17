// Isolated, noninteractive x86 worker. Only the verified driver is shared between jobs.
// G2Pins.Files is emitted by s7_cache.py at build time, never supplied by an IPC client.
using System;
using System.Collections.Generic;
using System.IO;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using Report = System.Collections.Generic.Dictionary<string, object>;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;


// The existing bridge resolves and verifies these roles against each loaded
// image. Neither the helper nor its caller supplies private code addresses.
internal sealed partial class StuS7PlusRoleBinding
{
    internal IntPtr CompanionInitializer()
    {
        LocateCompanionRoles();
        return Bound("CompanionInitialize");
    }

    internal IntPtr CompanionReleaseEntry { get { return Bound("CompanionRelease"); } }
}

internal static class G2SymbolProbe
{
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr LoadLibraryEx(string file, IntPtr reserved, uint flags);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)]
    static extern uint GetModuleFileName(IntPtr module, StringBuilder path, int size);
    [DllImport("kernel32.dll", ExactSpelling=true, CharSet=CharSet.Ansi)]
    static extern IntPtr GetProcAddress(IntPtr module, string name);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode)]
    static extern bool SetDllDirectory(string path);
    [DllImport("kernel32.dll")]
    static extern uint SetErrorMode(uint mode);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    static extern IntPtr CreateWindowStation(string name, uint flags, uint access, IntPtr attrs);
    [DllImport("user32.dll")]
    static extern bool SetProcessWindowStation(IntPtr station);

    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate int Initialize(IntPtr owner, IntPtr apiPath);
    [UnmanagedFunctionPointer(CallingConvention.StdCall, CharSet=CharSet.Ansi)]
    delegate uint LoadProject(string path, out IntPtr root, uint options);
    [UnmanagedFunctionPointer(CallingConvention.StdCall, CharSet=CharSet.Ansi)]
    delegate uint SaveCache(IntPtr root, string path);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate uint ChildCount(IntPtr root, out uint count);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate uint FreeHandle(IntPtr root);

    static void Check(bool valid, string reason)
    {
        if (!valid) throw new InvalidDataException(reason);
    }

    static IntPtr Module(string path)
    {
        // Only the DLL's own directory and System32 participate in dependency resolution.
        IntPtr module = LoadLibraryEx(path, IntPtr.Zero, 0x100 | 0x800);
        Check(module != IntPtr.Zero, "module_load_" + Marshal.GetLastWin32Error());
        var actual = new StringBuilder(32768);
        uint count = GetModuleFileName(module, actual, actual.Capacity);
        Check(count > 0 && count < actual.Capacity &&
              String.Equals(path, actual.ToString(), StringComparison.OrdinalIgnoreCase), "module_path");
        return module;
    }

    static T Export<T>(IntPtr module, string name) where T : class
    {
        IntPtr ptr = GetProcAddress(module, name);
        Check(ptr != IntPtr.Zero, "missing_" + name);
        return (T)(object)Marshal.GetDelegateForFunctionPointer(ptr, typeof(T));
    }

    static IntPtr ui, aglink, api;
    static StuS7PlusRoleBinding roles;
    static readonly List<string> warnings = new List<string>();
    static int activation = -1;
    static LoadProject load;
    static SaveCache save;
    static ChildCount children;
    static FreeHandle free;

    static void Start(string directory, string driver)
    {
        Check(SetDllDirectory(directory), "driver_directory");
        string dll = Path.Combine(directory, "AGLink40.dll");
        ui = Module(driver);
        aglink = Module(dll);
        roles = StuS7PlusRoleBinding.Resolve(ui, driver, aglink, dll);
        api = Marshal.AllocHGlobal(0x3a0);
        IntPtr path = Marshal.StringToHGlobalUni(dll);
        try
        {
            Marshal.Copy(new byte[0x3a0], 0, api, 0x3a0);
            var initialize = (Initialize)Marshal.GetDelegateForFunctionPointer(
                roles.CompanionInitializer(), typeof(Initialize));
            activation = initialize(api, path);
            Check(activation >= 0 && Marshal.ReadIntPtr(api) == aglink,
                  "companion_init_0x" + unchecked((uint)activation).ToString("X8"));
            Check(GetProcAddress(aglink, "AGL_Activate") != IntPtr.Zero &&
                  Marshal.ReadIntPtr(api, roles.AgLinkApiSlot("AGL_Symbolic_FreeHandle")) == GetProcAddress(aglink, "AGL_Symbolic_FreeHandle"),
                  "companion_api");
            load = Export<LoadProject>(aglink, "AGL_Symbolic_LoadTIAProjectSymbols");
            save = Export<SaveCache>(aglink, "AGL_Symbolic_SaveAGLinkSymbolsToFile");
            children = Export<ChildCount>(aglink, "AGL_Symbolic_GetChildCount");
            free = Export<FreeHandle>(aglink, "AGL_Symbolic_FreeHandle");
        }
        finally { Marshal.FreeHGlobal(path); }
    }

    // Import the detached tree through verified driver roles.
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    delegate IntPtr Factory(IntPtr output);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    delegate IntPtr CreateController();
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int ReleaseController(IntPtr controller);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate IntPtr Ptr0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate IntPtr Ptr1(IntPtr self, IntPtr arg);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate void Release(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate long ReadSize(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    delegate int Import(IntPtr manager, IntPtr parser, IntPtr owner, int mode);

    static T Bind<T>(IntPtr address) where T : class
    {
        return (T)(object)Marshal.GetDelegateForFunctionPointer(address, typeof(T));
    }
    static T Slot<T>(IntPtr obj, int offset) where T : class
    {
        return (T)(object)Marshal.GetDelegateForFunctionPointer(
            Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj),offset), typeof(T));
    }

    static byte[] Tree(IntPtr root)
    {
        // One zeroed arena. The artificial strong owner lives through parser release.
        int capacity = checked(32 + roles.MemoryBufferBytes);
        IntPtr slot = Marshal.AllocHGlobal(capacity);
        Marshal.Copy(new byte[capacity],0,slot,capacity);
        IntPtr shared = IntPtr.Add(slot,4), control = IntPtr.Add(slot,12);
        IntPtr pair = IntPtr.Add(slot,24), buffer = IntPtr.Add(slot,32);
        Marshal.WriteIntPtr(slot,root);
        Marshal.WriteIntPtr(shared,api);
        Marshal.WriteIntPtr(shared,4,control);
        Marshal.WriteInt32(control,4,1);
        Marshal.WriteInt32(control,8,1);
        try
        {
            Bind<Factory>(roles.ParserFactory)(pair);
            IntPtr parser = Marshal.ReadIntPtr(pair), owner = Marshal.ReadIntPtr(pair,4);
            Check(parser != IntPtr.Zero && owner != IntPtr.Zero &&
                  Marshal.ReadIntPtr(parser) == roles.ParserVtable, "parser_identity");
            Bind<Ptr1>(roles.ParserAttachApi)(parser,shared);
            Check(Bind<Initialize>(roles.ParserParse)(parser,slot) == 0, "parse_failed");
            IntPtr records = Bind<Ptr0>(roles.ParserRecords)(parser);
            Check(records != IntPtr.Zero, "missing_records");
            long bytes = Marshal.ReadIntPtr(records,4).ToInt64() - Marshal.ReadIntPtr(records).ToInt64();
            Check(bytes > 0 && bytes % roles.ParserRecordBytes == 0 && bytes <= int.MaxValue, "record_bounds");
            IntPtr controller = Export<CreateController>(ui,"CreateDeviceCtrl")();
            Check(controller != IntPtr.Zero && Marshal.ReadIntPtr(controller) == roles.ControllerVtable,
                  "controller_identity");
            try
            {
                IntPtr device = Marshal.ReadIntPtr(controller,roles.ControllerDeviceOffset);
                Check(device != IntPtr.Zero && Marshal.ReadIntPtr(device) == roles.DeviceVtable,
                      "device_identity");
                IntPtr manager = Marshal.ReadIntPtr(device,roles.DeviceTagManagerOffset);
                Check(manager != IntPtr.Zero && Marshal.ReadIntPtr(manager) != IntPtr.Zero, "manager");
                Check(Bind<Import>(roles.ManagerImportParser)(Marshal.ReadIntPtr(manager), parser, owner, 0) == 0, "import");
                Bind<Ptr0>(roles.BufferCreate)(buffer);
                Check(Marshal.ReadIntPtr(buffer)==roles.BufferVtable, "buffer_identity");
                try
                {
                    Check(Bind<Initialize>(roles.ManagerSerialize)(manager,buffer) == 0, "serialize");
                    long size = Slot<ReadSize>(buffer,0)(buffer);
                    Check(size > 16 && size <= int.MaxValue,"tree_size");
                    byte[] result = new byte[(int)size];
                    Marshal.Copy(Slot<Ptr0>(buffer,0x20)(buffer),result,0,result.Length);
                    return result;
                }
                finally { Bind<Release>(roles.BufferDestroy)(buffer); }
            }
            finally { Export<ReleaseController>(ui,"DestroyDeviceCtrl")(controller); }
        }
        finally
        {
            if (Marshal.ReadIntPtr(pair,4) != IntPtr.Zero) Bind<Release>(roles.ReleaseParserOwner)(pair);
            Check(Marshal.ReadInt32(control,4) == 1 && Marshal.ReadInt32(control,8) == 1, "parser_retained_api");
            Marshal.FreeHGlobal(slot);
        }
    }

    static Report Evidence()
    {
        return new Report {{"module_verified",true}, {"activation",activation}, {"warnings",warnings},
            {"capabilities",new[] {"project_symbols", "native_tree"}}};
    }

    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern uint GetShortPathName(string path, StringBuilder result, int capacity);

    // The vendor uses ANSI filenames. Keep all filesystem work in Unicode,
    // then pass an 8.3 path or a path relative to the private job folder.
    static string AnsiPath(string file)
    {
        string parent = Path.GetDirectoryName(file), leaf = Path.GetFileName(file);
        var shortName = new StringBuilder(32768);
        uint size = GetShortPathName(parent, shortName, shortName.Capacity);
        string candidate = size > 0 && size < shortName.Capacity ? Path.Combine(shortName.ToString(), leaf) : file;
        if (Encoding.Default.GetString(Encoding.Default.GetBytes(candidate)) == candidate) return candidate;
        string current = Environment.CurrentDirectory.TrimEnd('\\') + "\\";
        if (file.StartsWith(current, StringComparison.OrdinalIgnoreCase))
        {
            string relative = file.Substring(current.Length);
            if (Encoding.Default.GetString(Encoding.Default.GetBytes(relative)) == relative) return relative;
        }
        throw new IOException("AGLink requires an ANSI-compatible working directory.");
    }

    static readonly Regex ProjectSuffix = new Regex(
        @"^\.(?:ap|als|ams|zap)([0-9]+)(?:_[0-9]+)?\z", RegexOptions.CultureInvariant | RegexOptions.IgnoreCase);

    internal static bool IsTiaProject(string path)
    {
        return ProjectSuffix.IsMatch(Path.GetExtension(path));
    }

    internal static bool CanRetryAlias(string path)
    {
        int major;
        return Int32.TryParse(ProjectSuffix.Match(Path.GetExtension(path)).Groups[1].Value, out major) && major >= 21;
    }

    static Report Generate(string input, string output, bool tree)
    {
        input = Path.GetFullPath(input);
        output = Path.GetFullPath(output);
        Check(File.Exists(input) && !File.Exists(output) && !Directory.Exists(output) &&
              IsTiaProject(input) && output.EndsWith(".aglink", StringComparison.OrdinalIgnoreCase),
              "input_or_output");
        string previous = Environment.CurrentDirectory;
        var report = Evidence();
        IntPtr root = IntPtr.Zero;
        try
        {
            var watch = System.Diagnostics.Stopwatch.StartNew();
            Environment.CurrentDirectory = Path.GetDirectoryName(output);
            uint status = load(AnsiPath(input),out root,0);
            report["load"] = "0x" + status.ToString("X8");
            report["root_nonnull"] = root != IntPtr.Zero;
            Check(!File.Exists(output) && !Directory.Exists(output) &&
                  (!tree || (!File.Exists(output + ".tree") && !Directory.Exists(output + ".tree"))),
                  "unexpected_load_output");
            if (status == 0xFFFA0075 && root == IntPtr.Zero && CanRetryAlias(input))
                return report;
            Check(status == 0 && root != IntPtr.Zero, "project_load_0x" + status.ToString("X8"));
            uint count;
            Check(children(root,out count) == 0 && count > 0, "empty_symbols");
            report["children"] = count;
            Check(!File.Exists(output) && !Directory.Exists(output), "unexpected_save_output");
            uint saved = save(root,AnsiPath(output));
            Check(saved == 0 && File.Exists(output), "save_0x" + saved.ToString("X8"));
            report["save"] = saved;
            report["symbols_ms"] = watch.Elapsed.TotalMilliseconds;
            if (tree)
            {
                watch.Restart();
                byte[] data = Tree(root);
                using (var file = new FileStream(output+".tree",FileMode.CreateNew,FileAccess.Write))
                    file.Write(data,0,data.Length);
                report["tree_ms"] = watch.Elapsed.TotalMilliseconds;
                using (var sha = SHA256.Create())
                {
                    report["tree_sha256"] = BitConverter.ToString(sha.ComputeHash(data)).Replace("-","").ToLowerInvariant();
                    using (var file = File.OpenRead(output))
                        report["cache_sha256"] = BitConverter.ToString(sha.ComputeHash(file)).Replace("-","").ToLowerInvariant();
                }
            }
            return report;
        }
        finally
        {
            Environment.CurrentDirectory = previous;
            if (root != IntPtr.Zero)
            {
                Check(free(root) == 0,"free_handle");
                report["free"] = 0;
            }
        }
    }

    static int Serve(JavaScriptSerializer serializer)
    {
        string line;
        while ((line = Console.ReadLine()) != null)
        {
            var request = serializer.Deserialize<Dictionary<string,string>>(line);
            string op = request["op"];
            Report response;
            try
            {
                Check(op == "ping" || op == "shutdown" || op == "generate", "operation");
                response = op == "generate" ? Generate(request["input"],request["output"],true) : Evidence();
            }
            catch (Exception ex)
            {
                // Never reuse native state after a failed native operation.
                Console.WriteLine(serializer.Serialize(new Report {{"id",request["id"]},{"error",ex.Message}}));
                return 1;
            }
            response["id"] = request["id"];
            Console.WriteLine(serializer.Serialize(response));
            if (op == "shutdown") break;
        }
        return 0;
    }

    [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern IntPtr CreateDesktop(string name, IntPtr device, IntPtr mode, uint flags, uint access, IntPtr attrs);
    [DllImport("user32.dll", SetLastError=true)]
    static extern bool SetThreadDesktop(IntPtr desktop);

    static int Main(string[] args)
    {
        SetErrorMode(0x8003);
        var files = new List<FileStream>();
        try
        {
            Check(IntPtr.Size == 4 && args.Length == 3, "x86_arguments");
            // This worker must never present a licensing dialog on the user's desktop.
            IntPtr station = CreateWindowStation("G2_" + Guid.NewGuid().ToString("N"), 0, 0x02000000, IntPtr.Zero);
            if (station == IntPtr.Zero || !SetProcessWindowStation(station))
            {
                IntPtr desktop = CreateDesktop("G2_" + Guid.NewGuid().ToString("N"), IntPtr.Zero, IntPtr.Zero, 0, 0x02000000, IntPtr.Zero);
                Check(desktop != IntPtr.Zero && SetThreadDesktop(desktop), "noninteractive_desktop_unavailable");
                warnings.Add("Private window station unavailable. Using an isolated desktop.");
            }
            string directory = Path.GetFullPath(args[0]), driver = null;
            using (var sha = SHA256.Create())
            {
                foreach (var pair in G2Pins.Files)
                {
                    string component = Path.Combine(directory, pair.Key);
                    if (Path.GetExtension(component).Equals(".ui", StringComparison.OrdinalIgnoreCase))
                    {
                        Check(driver == null, "ambiguous_ui");
                        driver = component;
                    }
                    var stream = new FileStream(component, FileMode.Open, FileAccess.Read, FileShare.Read);
                    files.Add(stream);
                    string digest = BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "");
                    Check(digest.Equals(pair.Value, StringComparison.OrdinalIgnoreCase), "driver_hash");
                }
            }
            Console.InputEncoding = Console.OutputEncoding = new UTF8Encoding(false);
            Check(driver != null && G2Pins.Files.ContainsKey("AGLink40.dll"), "driver_components");
            Start(directory, driver);
            var serializer = new JavaScriptSerializer();
            if (args[1] == "daemon" && args[2] == "--stdio") return Serve(serializer);
            Console.WriteLine(serializer.Serialize(Generate(args[1],args[2],false)));
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("G2: " + ex.Message);
            return 1;
        }
        finally
        {
            if (activation >= 0 && api != IntPtr.Zero && Marshal.ReadIntPtr(api) == aglink)
                Bind<Release>(roles.CompanionReleaseEntry)(api);
            Marshal.FreeHGlobal(api);
            foreach (var file in files) file.Dispose();
        }
    }
}
