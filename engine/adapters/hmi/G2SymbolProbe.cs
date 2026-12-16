// Isolated, noninteractive x86 worker. Only the verified driver is shared between jobs.
// G2Pins.Files is emitted by s7_cache.py at build time, never supplied by an IPC client.
using System;
using System.Collections.Generic;
using System.IO;
using System.Web.Script.Serialization;
using Report = System.Collections.Generic.Dictionary<string, object>;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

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
    static int activation;
    static LoadProject load;
    static SaveCache save;
    static ChildCount children;
    static FreeHandle free;

    static void Start(string directory)
    {
        Check(SetDllDirectory(directory), "driver_directory");
        string dll = Path.Combine(directory, "AGLink40.dll");
        ui = Module(Path.Combine(directory, "Siemens_S7plus_1200_1500_Tag.ui"));
        aglink = Module(dll);
        api = Marshal.AllocHGlobal(0x3a0);
        IntPtr path = Marshal.StringToHGlobalUni(dll);
        try
        {
            Marshal.Copy(new byte[0x3a0], 0, api, 0x3a0);
            var initialize = (Initialize)Marshal.GetDelegateForFunctionPointer(
                IntPtr.Add(ui, 0x19b0), typeof(Initialize));
            activation = initialize(api, path);
            Check(activation >= 0 && Marshal.ReadIntPtr(api) == aglink,
                  "companion_init_0x" + unchecked((uint)activation).ToString("X8"));
            Check(GetProcAddress(aglink, "AGL_Activate") != IntPtr.Zero &&
                  Marshal.ReadIntPtr(api, 0x230) == GetProcAddress(aglink, "AGL_Symbolic_FreeHandle"),
                  "companion_api");
            load = Export<LoadProject>(aglink, "AGL_Symbolic_LoadTIAProjectSymbols");
            save = Export<SaveCache>(aglink, "AGL_Symbolic_SaveAGLinkSymbolsToFile");
            children = Export<ChildCount>(aglink, "AGL_Symbolic_GetChildCount");
            free = Export<FreeHandle>(aglink, "AGL_Symbolic_FreeHandle");
        }
        finally { Marshal.FreeHGlobal(path); }
    }

    // Pinned G2 image only. Same detached parser, controller and native TLV as
    // NativeTreeProbe, using StuS7PlusNative's shared-owner release contract.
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

    static T At<T>(int offset) where T : class
    {
        return (T)(object)Marshal.GetDelegateForFunctionPointer(IntPtr.Add(ui,offset), typeof(T));
    }
    static T Slot<T>(IntPtr obj, int offset) where T : class
    {
        return (T)(object)Marshal.GetDelegateForFunctionPointer(
            Marshal.ReadIntPtr(Marshal.ReadIntPtr(obj),offset), typeof(T));
    }

    static byte[] Tree(IntPtr root)
    {
        // One zeroed arena. The artificial strong owner lives through parser release.
        IntPtr slot = Marshal.AllocHGlobal(72);
        Marshal.Copy(new byte[72],0,slot,72);
        IntPtr shared = IntPtr.Add(slot,4), control = IntPtr.Add(slot,12);
        IntPtr pair = IntPtr.Add(slot,24), buffer = IntPtr.Add(slot,32);
        Marshal.WriteIntPtr(slot,root);
        Marshal.WriteIntPtr(shared,api);
        Marshal.WriteIntPtr(shared,4,control);
        Marshal.WriteInt32(control,4,1);
        Marshal.WriteInt32(control,8,1);
        try
        {
            At<Factory>(0x5b030)(pair);
            IntPtr parser = Marshal.ReadIntPtr(pair), owner = Marshal.ReadIntPtr(pair,4);
            Check(parser != IntPtr.Zero && owner != IntPtr.Zero &&
                  Marshal.ReadIntPtr(parser) == IntPtr.Add(ui,0xed078), "parser_identity");
            At<Ptr1>(0x5a700)(parser,shared);
            Check(At<Initialize>(0x5a100)(parser,slot) == 0, "parse_failed");
            IntPtr records = At<Ptr0>(0x59750)(parser);
            Check(records != IntPtr.Zero, "missing_records");
            long bytes = Marshal.ReadIntPtr(records,4).ToInt64() - Marshal.ReadIntPtr(records).ToInt64();
            Check(bytes > 0 && bytes % 120 == 0 && bytes <= 65536*120, "record_bounds");
            IntPtr controller = Export<CreateController>(ui,"CreateDeviceCtrl")();
            Check(controller != IntPtr.Zero && Marshal.ReadIntPtr(controller) == IntPtr.Add(ui,0xebd1c),
                  "controller_identity");
            try
            {
                IntPtr device = Marshal.ReadIntPtr(controller,8);
                Check(device != IntPtr.Zero && Marshal.ReadIntPtr(device) == IntPtr.Add(ui,0xebb94),
                      "device_identity");
                IntPtr manager = Marshal.ReadIntPtr(device,0x50);
                Check(manager != IntPtr.Zero && Marshal.ReadIntPtr(manager) != IntPtr.Zero, "manager");
                Check(At<Import>(0x768a0)(Marshal.ReadIntPtr(manager), parser, owner, 0) == 0, "import");
                At<Ptr0>(0x64ad0)(buffer);
                try
                {
                    Check(At<Initialize>(0x679c0)(manager,buffer) == 0, "serialize");
                    long size = Slot<ReadSize>(buffer,0)(buffer);
                    Check(size > 16 && size <= 128*1024*1024,"tree_size");
                    byte[] result = new byte[(int)size];
                    Marshal.Copy(Slot<Ptr0>(buffer,0x20)(buffer),result,0,result.Length);
                    return result;
                }
                finally { At<Release>(0x64c40)(buffer); }
            }
            finally { Export<ReleaseController>(ui,"DestroyDeviceCtrl")(controller); }
        }
        finally
        {
            if (Marshal.ReadIntPtr(pair,4) != IntPtr.Zero) At<Release>(0x15800)(pair);
            Check(Marshal.ReadInt32(control,4) == 1 && Marshal.ReadInt32(control,8) == 1, "parser_retained_api");
            Marshal.FreeHGlobal(slot);
        }
    }

    static Report Evidence()
    {
        return new Report {{"module_verified",true}, {"activation",activation}};
    }

    internal static bool IsTiaProject(string path)
    {
        switch (Path.GetExtension(path).ToLowerInvariant())
        {
            case ".ap14": case ".ap15": case ".ap15_1": case ".ap16": case ".ap17":
            case ".ap18": case ".ap19": case ".ap20": case ".ap21":
                return true;
            default:
                return false;
        }
    }

    static Report Generate(string input, string output, bool tree)
    {
        input = Path.GetFullPath(input);
        output = Path.GetFullPath(output);
        Check(File.Exists(input) && !File.Exists(output) &&
              IsTiaProject(input) && output.EndsWith(".aglink"),
              "input_or_output");
        foreach (var value in new[] {input, output})
            Check(Encoding.Default.GetString(Encoding.Default.GetBytes(value)) == value, "ansi_path");
        var report = Evidence();
        IntPtr root = IntPtr.Zero;
        try
        {
            var watch = System.Diagnostics.Stopwatch.StartNew();
            uint status = load(input,out root,0);
            report["load"] = "0x" + status.ToString("X8");
            if (status == 0xFFFA0075 && root == IntPtr.Zero && input.EndsWith(".ap21", StringComparison.OrdinalIgnoreCase))
                return report;
            Check(status == 0 && root != IntPtr.Zero, "project_load_0x" + status.ToString("X8"));
            uint count;
            Check(children(root,out count) == 0 && count > 0, "empty_symbols");
            report["children"] = count;
            uint saved = save(root,output);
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

    static int Main(string[] args)
    {
        SetErrorMode(0x8003);
        var files = new List<FileStream>();
        try
        {
            Check(IntPtr.Size == 4 && args.Length == 3, "x86_arguments");
            // This worker must never present a licensing dialog on the user's desktop.
            IntPtr station = CreateWindowStation("G2_" + Guid.NewGuid().ToString("N"), 0, 0x02000000, IntPtr.Zero);
            Check(station != IntPtr.Zero && SetProcessWindowStation(station), "noninteractive_station");
            string directory = Path.GetFullPath(args[0]);
            using (var sha = SHA256.Create())
            {
                Check(G2Pins.Files.Count == 5, "driver_components");
                foreach (var pair in G2Pins.Files)
                {
                    string component = Path.Combine(directory, pair.Key);
                    Check((File.GetAttributes(component) & FileAttributes.ReparsePoint) == 0, "driver_link");
                    var stream = new FileStream(component, FileMode.Open, FileAccess.Read, FileShare.Read);
                    files.Add(stream);
                    string digest = BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "");
                    Check(digest.Equals(pair.Value, StringComparison.OrdinalIgnoreCase), "driver_hash");
                }
            }
            Console.InputEncoding = Console.OutputEncoding = new UTF8Encoding(false);
            Start(directory);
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
        finally { Marshal.FreeHGlobal(api); foreach (var file in files) file.Dispose(); }
    }
}
