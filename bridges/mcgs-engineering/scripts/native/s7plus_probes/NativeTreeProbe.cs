using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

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

    private static int Main(string[] args)
    {
        Console.OutputEncoding=Encoding.UTF8;
        Require(IntPtr.Size==4 && args.Length==4, "usage: x86 exe vendor-dir cache output mode");
        string folder=Path.GetFullPath(args[0]);
        string source=Path.GetFullPath(args[1]);
        string output=Path.GetFullPath(args[2]);
        int mode=Int32.Parse(args[3]);
        Require((mode==0 || mode==1) && File.Exists(source) && !File.Exists(output), "invalid input or output exists");
        string driver=Path.Combine(folder, "Siemens_S7plus_1200_1500_Tag.ui");
        string library=Path.Combine(folder, "AGLink40.dll");
        using (var sha=SHA256.Create())
            Require(BitConverter.ToString(sha.ComputeHash(File.ReadAllBytes(driver))).Replace("-","").Equals(
                "3DD2A66A7C3FAC73AD6789FD5B2486574ADC78D23C21050CE179240B7489BEA0"),
                "probe RVAs require the inspected G2 image");
        Require(SetDllDirectory(folder), "SetDllDirectory");
        IntPtr module=LoadLibrary(driver);
        Require(module!=IntPtr.Zero, "load UI: "+Marshal.GetLastWin32Error());
        Func<int,IntPtr> at = rva => IntPtr.Add(module,rva);
        IntPtr libraryPath=Marshal.StringToHGlobalUni(library);
        IntPtr sourcePath=Marshal.StringToHGlobalAnsi(source);
        IntPtr api=Zero(0x3a0);
        Native<IntThis1>(at(0x19b0))(api,libraryPath);
        Marshal.FreeHGlobal(libraryPath);
        IntPtr ag=Get(api,0), load=Get(api,0x22c), free=Get(api,0x230);
        Require(ag!=IntPtr.Zero && load==GetProcAddress(ag,"AGL_Symbolic_LoadAGLinkSymbolsFromFile")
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
        Native<Factory>(at(0x5b030))(parserShared);
        IntPtr parser=Get(parserShared,0);
        Require(parser!=IntPtr.Zero && Get(parser,0)==at(0xed078), "parser vtable mismatch");
        Native<This1>(at(0x5a700))(parser,apiShared);
        int parseStatus=Native<IntThis1>(at(0x5a100))(parser,root);
        Console.WriteLine("parse_status="+parseStatus);
        IntPtr records=Native<This0>(at(0x59750))(parser);
        int count=checked((int)(Get(records,4).ToInt64()-Get(records,0).ToInt64()))/120;
        Console.WriteLine("native_parser_records="+count);
        Require(parseStatus==0 && count>0, "native parser did not produce records");
        IntPtr controller=Native<CreateController>(GetProcAddress(module,"CreateDeviceCtrl"))();
        Require(controller!=IntPtr.Zero && Get(controller,0)==at(0xebd1c), "wrong controller wrapper");
        IntPtr device=Get(controller,8);
        Require(device!=IntPtr.Zero && Get(device,0)==at(0xebb94), "wrong Siemens device");
        IntPtr tagManager=Get(device,0x50);
        Require(tagManager!=IntPtr.Zero && Get(tagManager,0)!=IntPtr.Zero,"tag manager missing");
        int importStatus=Native<ImportParser>(at(0x768a0))(Get(tagManager,0),parser,Get(parserShared,4),mode);
        Console.WriteLine("import_status="+importStatus);
        Require(importStatus==0,"native import refused parser output");
        IntPtr buffer=Zero(0x28);
        Native<This0>(at(0x64ad0))(buffer);
        int serializeStatus=Native<IntThis1>(at(0x679c0))(tagManager,buffer);
        Console.WriteLine("serialize_status="+serializeStatus);
        Require(serializeStatus==0,"native TLV serialization failed");
        long length=Native<ReadSize>(Slot(buffer,0))(buffer);
        Console.WriteLine("native_inner_bytes="+length);
        Require(length>16 && length <= 128*1024*1024,"invalid native TLV length");
        byte[] inner=new byte[(int)length];
        Marshal.Copy(Native<This0>(Slot(buffer,0x20))(buffer),inner,0,inner.Length);
        using(var file=new FileStream(output,FileMode.CreateNew,FileAccess.Write))
            file.Write(inner,0,inner.Length);
        Native<NativeDestroy>(at(0x64c40))(buffer);
        Marshal.FreeHGlobal(buffer);
        Native<ReleaseController>(GetProcAddress(module,"DestroyDeviceCtrl"))(controller);
        uint freeStatus=Native<FreeCache>(free)(Get(root,0));
        Console.WriteLine("cache_free=0x"+freeStatus.ToString("X8"));
        Require(freeStatus==0,"cache handle release failed");
        Marshal.FreeHGlobal(root);
        Marshal.FreeHGlobal(parserShared);
        Marshal.FreeHGlobal(apiShared);
        Marshal.FreeHGlobal(control);
        Marshal.FreeHGlobal(api);
        return 0;
    }
}
