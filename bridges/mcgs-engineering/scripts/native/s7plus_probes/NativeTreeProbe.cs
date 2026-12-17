using System;
using System.IO;
using System.Runtime.InteropServices;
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

internal static class NativeTreeProbe
{
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern IntPtr LoadLibrary(string path);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    private static extern bool SetDllDirectory(string path);
    [DllImport("kernel32.dll", CharSet=CharSet.Ansi, ExactSpelling=true)]
    private static extern IntPtr GetProcAddress(IntPtr module, string symbol);

    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate IntPtr This1(IntPtr self, IntPtr arg);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate IntPtr This0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate int IntThis1(IntPtr self, IntPtr arg);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate IntPtr Factory(IntPtr output);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate uint LoadCache(IntPtr path, IntPtr result);
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate uint FreeCache(IntPtr root);

    private static T Native<T>(IntPtr entry) where T : class
    {
        return Marshal.GetDelegateForFunctionPointer(entry, typeof(T)) as T;
    }
    private static void Require(bool ok, string detail)
    {
        if (!ok) throw new InvalidDataException(detail);
    }
    private static IntPtr Zero(int size)
    {
        IntPtr value = Marshal.AllocHGlobal(size);
        Marshal.Copy(new byte[size], 0, value, size);
        return value;
    }
    private static IntPtr Get(IntPtr pointer, int offset)
    {
        return Marshal.ReadIntPtr(pointer, offset);
    }
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate IntPtr CreateController();
    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    private delegate int ReleaseController(IntPtr controller);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate void NativeDestroy(IntPtr nativeObject);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate int ImportParser(IntPtr tagManagerImpl, IntPtr parser, IntPtr parserRef, int mode);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
    private delegate long ReadSize(IntPtr buffer);
    private static IntPtr Slot(IntPtr self,int offset)
    {
        return Get(Get(self,0),offset);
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

    static string SelectUi(string folder)
    {
        string[] candidates = Directory.GetFiles(folder, "*.ui");
        if (candidates.Length == 1) return candidates[0];
        string selected = null;
        foreach (var path in candidates)
        {
            string name = System.Text.RegularExpressions.Regex.Replace(
                Path.GetFileNameWithoutExtension(path).ToLowerInvariant().Replace("+","plus"), @"[\W_]", "");
            if (!name.Contains("s7plus")) continue;
            if (selected != null)
            {
                // Staging may provide an alternate filename for the very same module.
                using (var hash = System.Security.Cryptography.SHA256.Create())
                using (var first = File.OpenRead(selected))
                using (var second = File.OpenRead(path))
                    if (BitConverter.ToString(hash.ComputeHash(first)) != BitConverter.ToString(hash.ComputeHash(second)))
                        throw new InvalidDataException("More than one S7Plus UI in staging directory.");
                continue;
            }
            selected = path;
        }
        if (selected == null) throw new InvalidDataException("Missing S7Plus driver UI.");
        return selected;
    }

    private static int Main(string[] args)
    {
        Console.OutputEncoding=Encoding.UTF8;
        Require(IntPtr.Size==4 && args.Length==4, "usage: x86 exe vendor-dir cache output mode");
        string folder=Path.GetFullPath(args[0]);
        string source=Path.GetFullPath(args[1]);
        string output=Path.GetFullPath(args[2]);
        int mode=Int32.Parse(args[3]);
        Require((mode==0 || mode==1) && File.Exists(source) && !File.Exists(output), "invalid input or output exists");
        string driver=SelectUi(folder);
        string library=Path.Combine(folder, "AGLink40.dll");
        Require(SetDllDirectory(folder), "SetDllDirectory");
        IntPtr module=LoadLibrary(driver);
        Require(module!=IntPtr.Zero, "load UI: "+Marshal.GetLastWin32Error());
        var roles = StuS7PlusRoleBinding.Resolve(module, driver);
        Environment.CurrentDirectory = Path.GetDirectoryName(source);
        IntPtr libraryPath=Marshal.StringToHGlobalUni(library);
        IntPtr sourcePath=Marshal.StringToHGlobalAnsi(AnsiPath(source));
        IntPtr api=Zero(0x3a0);
        Require(Native<IntThis1>(roles.CompanionInitializer())(api,libraryPath) >= 0, "AGLink companion initialization failed");
        Marshal.FreeHGlobal(libraryPath);
        IntPtr ag=Get(api,0), load=Get(api,roles.AgLinkApiSlot("AGL_Symbolic_LoadAGLinkSymbolsFromFile")),
            free=Get(api,roles.AgLinkApiSlot("AGL_Symbolic_FreeHandle"));
        Require(ag!=IntPtr.Zero && load!=IntPtr.Zero && free!=IntPtr.Zero && load==GetProcAddress(ag,"AGL_Symbolic_LoadAGLinkSymbolsFromFile")
            && free==GetProcAddress(ag,"AGL_Symbolic_FreeHandle"), "AGL API binding disagreement");
        Console.WriteLine("aglink_offline_exports_verified=true");
        IntPtr root=Zero(4);
        uint loadStatus=Native<LoadCache>(load)(sourcePath,root);
        Marshal.FreeHGlobal(sourcePath);
        Console.WriteLine("cache_load=0x"+loadStatus.ToString("X8"));
        Require(loadStatus==0 && Get(root,0)!=IntPtr.Zero, "AGL rejected symbol cache");
        IntPtr parserShared=Zero(8);
        IntPtr apiShared=Zero(8);
        IntPtr control=Zero(12);
        Marshal.WriteIntPtr(apiShared,0,api);
        Marshal.WriteIntPtr(apiShared,4,control);
        // The temporary owner survives all parser operations. No release reaches zero.
        Marshal.WriteInt32(control,4,1);
        Marshal.WriteInt32(control,8,1);
        Native<Factory>(roles.ParserFactory)(parserShared);
        IntPtr parser=Get(parserShared,0);
        Require(parser!=IntPtr.Zero && Get(parser,0)==roles.ParserVtable, "parser vtable mismatch");
        Native<This1>(roles.ParserAttachApi)(parser,apiShared);
        int parseStatus=Native<IntThis1>(roles.ParserParse)(parser,root);
        Console.WriteLine("parse_status="+parseStatus);
        Require(parseStatus==0, "native parser rejected symbols");
        IntPtr records=Native<This0>(roles.ParserRecords)(parser);
        Require(records!=IntPtr.Zero, "missing native parser records");
        int bytes=checked((int)(Get(records,4).ToInt64()-Get(records,0).ToInt64()));
        Require(bytes>0 && bytes%roles.ParserRecordBytes==0, "invalid native parser records");
        int count=bytes/roles.ParserRecordBytes;
        Console.WriteLine("native_parser_records="+count);
        Require(count>0, "native parser did not produce records");
        IntPtr controller=Native<CreateController>(GetProcAddress(module,"CreateDeviceCtrl"))();
        Require(controller!=IntPtr.Zero && Get(controller,0)==roles.ControllerVtable, "wrong controller wrapper");
        IntPtr device=Get(controller,roles.ControllerDeviceOffset);
        Require(device!=IntPtr.Zero && Get(device,0)==roles.DeviceVtable, "wrong Siemens device");
        IntPtr tagManager=Get(device,roles.DeviceTagManagerOffset);
        Require(tagManager!=IntPtr.Zero && Get(tagManager,0)!=IntPtr.Zero,"tag manager missing");
        int importStatus=Native<ImportParser>(roles.ManagerImportParser)(Get(tagManager,0),parser,Get(parserShared,4),mode);
        Console.WriteLine("import_status="+importStatus);
        Require(importStatus==0,"native import refused parser output");
        IntPtr buffer=Zero(roles.MemoryBufferBytes);
        Native<This0>(roles.BufferCreate)(buffer);
        Require(Get(buffer,0)==roles.BufferVtable, "wrong native buffer type");
        int serializeStatus=Native<IntThis1>(roles.ManagerSerialize)(tagManager,buffer);
        Console.WriteLine("serialize_status="+serializeStatus);
        Require(serializeStatus==0,"native TLV serialization failed");
        long length=Native<ReadSize>(Slot(buffer,0))(buffer);
        Console.WriteLine("native_inner_bytes="+length);
        Require(length>16 && length <= int.MaxValue,"invalid native TLV length");
        byte[] inner=new byte[(int)length];
        Marshal.Copy(Native<This0>(Slot(buffer,0x20))(buffer),inner,0,inner.Length);
        using(var file=new FileStream(output,FileMode.CreateNew,FileAccess.Write))
            file.Write(inner,0,inner.Length);
        Native<NativeDestroy>(roles.BufferDestroy)(buffer);
        Marshal.FreeHGlobal(buffer);
        Native<ReleaseController>(GetProcAddress(module,"DestroyDeviceCtrl"))(controller);
        Native<NativeDestroy>(roles.ReleaseParserOwner)(parserShared);
        uint freeStatus=Native<FreeCache>(free)(Get(root,0));
        Console.WriteLine("cache_free=0x"+freeStatus.ToString("X8"));
        Require(freeStatus==0,"cache handle release failed");
        Marshal.FreeHGlobal(root);
        Marshal.FreeHGlobal(parserShared);
        Marshal.FreeHGlobal(apiShared);
        Marshal.FreeHGlobal(control);
        Native<NativeDestroy>(roles.CompanionReleaseEntry)(api);
        Marshal.FreeHGlobal(api);
        return 0;
    }
}
