using System;
using System.IO;
using System.Runtime.InteropServices;

internal static class NativeChannelProbe
{
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern IntPtr LoadLibrary(string path);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool SetDllDirectory(string path);
    [DllImport("kernel32.dll", CharSet=CharSet.Ansi, SetLastError=true)] static extern IntPtr GetProcAddress(IntPtr mod, string name);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate IntPtr Factory();
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int Destroy(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr This0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int IntThis0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr This1(IntPtr self, IntPtr value);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int IntThis1(IntPtr self, IntPtr value);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int This1Long(IntPtr self, IntPtr data, long count);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate void Destructor(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr StringCtor(IntPtr self, [MarshalAs(UnmanagedType.LPWStr)] string value);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr WideGet(IntPtr self, IntPtr result, IntPtr row);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate int ThreePtrs(IntPtr self, IntPtr requested, IntPtr output);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate void SetSize(IntPtr self, int size, int grow);
    static string Text(IntPtr row,int offset) { return Marshal.PtrToStringUni(Ptr(row,offset)) ?? ""; }
    static string Esc(string value) { return value.Replace("\\","\\\\").Replace("\t","\\t").Replace("\r","\\r").Replace("\n","\\n"); }
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr StringAssign(IntPtr self, IntPtr text, int length);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate void NativeDelete(IntPtr ptr);
    static void AssignByteString(IntPtr addr,IntPtr nativeString,string value)
    {
        byte[] bytes=System.Text.Encoding.Default.GetBytes(value);
        var raw=Zero(checked(bytes.Length+1));
        try
        {
            Marshal.Copy(bytes,0,raw,bytes.Length);
            Fn<StringAssign>(addr)(nativeString,raw,bytes.Length);
        }
        finally { Marshal.FreeHGlobal(raw); }
    }
    static string ReadByteString(IntPtr str)
    {
        int len=Marshal.ReadInt32(str,16), cap=Marshal.ReadInt32(str,20);
        Guard(cap>=15 && cap<4*1024*1024 && len>=0 && len<=cap,"bad native byte string");
        byte[] raw = new byte[len];
        Marshal.Copy(cap>=16?Ptr(str,0):str,raw,0,len);
        return System.Text.Encoding.Default.GetString(raw);
    }
    // The bridge owns the string header. Only an out-of-line payload belongs
    // to the driver's allocator, including when metadata decoding throws.
    internal static T WithByteString<T>(Action<IntPtr> release,Func<IntPtr,T> use)
    {
        Guard(release!=null,"native string release unavailable");
        IntPtr str=Zero(24);
        try
        {
            Marshal.WriteInt32(str,20,15);
            return use(str);
        }
        finally
        {
            try
            {
                int length=Marshal.ReadInt32(str,16), capacity=Marshal.ReadInt32(str,20);
                Guard(capacity>=15 && length>=0 && length<=capacity,"invalid native byte string extent");
                if(capacity>=16)
                {
                    IntPtr payload=Ptr(str,0);
                    uint distance=unchecked((uint)(payload.ToInt32()-str.ToInt32()));
                    Guard(payload!=IntPtr.Zero && distance>=24,"invalid external string buffer");
                    release(payload);
                }
            }
            finally { Marshal.FreeHGlobal(str); }
        }
    }
    static T Fn<T>(IntPtr ptr) where T : class { return Marshal.GetDelegateForFunctionPointer(ptr, typeof(T)) as T; }
    static void Guard(bool value, string label) { if (!value) throw new InvalidDataException(label); }
    static IntPtr Ptr(IntPtr ptr, int offset) { return Marshal.ReadIntPtr(ptr, offset); }
    static IntPtr Slot(IntPtr ptr, int offset) { return Ptr(Ptr(ptr,0),offset); }
    static IntPtr Zero(int count)
    {
        IntPtr p = Marshal.AllocHGlobal(count);
        Marshal.Copy(new byte[count], 0, p, count);
        return p;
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

    static int Main(string[] args)
    {
        Console.OutputEncoding=System.Text.Encoding.UTF8;
        Guard(IntPtr.Size == 4 && args.Length >= 2, "usage: exe inner.bin tag...");
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        SetDllDirectory(folder);
        string driver = SelectUi(folder);
        IntPtr module = LoadLibrary(driver);
        Guard(module != IntPtr.Zero, "load .ui " + Marshal.GetLastWin32Error());
        var roles = StuS7PlusRoleBinding.Resolve(module, driver);
        bool metaEnabled = Environment.GetEnvironmentVariable("S7PLUS_PROBE_METADATA") == "1";
        Action<IntPtr> releaseString = null;
        if (metaEnabled) releaseString = Fn<NativeDelete>(roles.NativeDelete).Invoke;
        IntPtr ctrl = Fn<Factory>(GetProcAddress(module,"CreateDeviceCtrl"))();
        Guard(ctrl != IntPtr.Zero && Ptr(ctrl,0)==roles.ControllerVtable, "wrong wrapper");
        IntPtr dev = Ptr(ctrl,roles.ControllerDeviceOffset);
        Guard(dev != IntPtr.Zero && Ptr(dev,0)==roles.DeviceVtable, "wrong inner Siemens controller");
        IntPtr tagManager = Ptr(dev,roles.DeviceTagManagerOffset);
        Guard(tagManager!=IntPtr.Zero && Ptr(tagManager,0)!=IntPtr.Zero,"tag manager missing");
        Console.WriteLine("controller_and_tag_manager_ready");

        byte[] bytes = File.ReadAllBytes(args[0]);
        IntPtr raw = Zero(bytes.Length);
        IntPtr buffer = Zero(roles.MemoryBufferBytes);
        Fn<This0>(roles.BufferCreate)(buffer);
        Guard(Ptr(buffer,0)==roles.BufferVtable,"wrong native buffer type");
        Marshal.Copy(bytes,0,raw,bytes.Length);
        Fn<This1Long>(roles.BufferAttach)(buffer,raw,bytes.Length);
        int status=Fn<IntThis1>(roles.ManagerDeserialize)(tagManager,buffer);
        Console.WriteLine("deserialize_result="+status);
        Guard(status==0,"driver rejected inner symbol TLV");

        IntPtr iface=Fn<This0>(roles.ManagerGetTree)(tagManager);
        Guard(iface!=IntPtr.Zero,"native symbol interface missing");
        Console.WriteLine("live_symbol_interface_rva="+(Ptr(iface,0).ToInt64()-module.ToInt64()).ToString("x"));
        IntPtr input=Zero(4);
        IntPtr mfcStringAssign=roles.MfcCStringAssign;
        IntPtr mfcStringEmpty=roles.MfcCStringConstruct;
        IntPtr mfcStringRelease=roles.MfcCStringDestroy;
        string[] tags = args.Length==2 && args[1].StartsWith("@")
            ? File.ReadAllLines(args[1].Substring(1),System.Text.Encoding.UTF8)
            : System.Linq.Enumerable.ToArray(System.Linq.Enumerable.Skip(args,1));
        foreach (string query in tags)
        {

            Fn<This0>(mfcStringEmpty)(input);
            Fn<StringCtor>(mfcStringAssign)(input,query);
            IntPtr row=Fn<This1>(Slot(iface,0x10))(iface,input);
            if (row == IntPtr.Zero) Console.WriteLine(query+"\tmissing");
            else
            {
                IntPtr typ=Fn<This0>(Slot(row,0))(row);
                var typeCode=Fn<IntThis0>(Slot(typ,8))(typ);
                var values=new System.Collections.Generic.List<string>();
                foreach (var off in new [] {4,12,16,24})
                {
                    IntPtr str=Zero(4);
                    Fn<This1>(Slot(typ,off))(typ,str);
                    values.Add((Marshal.PtrToStringUni(Ptr(str,0)) ?? "").Replace("\t","\\t").Replace("\r","\\r").Replace("\n","\\n"));
                    Fn<Destructor>(mfcStringRelease)(str);
                    Marshal.FreeHGlobal(str);
                }
                int selected=Fn<IntThis1>(roles.AddSelectedPath)(dev,input)&255;
                Console.WriteLine(query+"\tfound\t"+typeCode+"\t"+selected+"\t"+String.Join("\t",values.ToArray()));
                if (metaEnabled && System.Text.Encoding.Default.GetString(System.Text.Encoding.Default.GetBytes(query))!=query)
                    Console.WriteLine("meta_unrepresentable\t"+Esc(query));
                else if (metaEnabled)
                {
                    IntPtr meta=WithByteString(releaseString, narrow => {
                        AssignByteString(roles.NarrowStringAssign,narrow,query);
                        return Fn<This1>(Slot(ctrl,0x5c))(ctrl,narrow);
                    });
                    if(meta==IntPtr.Zero) Console.WriteLine("meta_missing\t"+Esc(query));
                    else
                    {
                        IntPtr baseMeta=Fn<This0>(Slot(meta,0))(meta);
                        Guard(baseMeta!=IntPtr.Zero,"driver metadata base missing");
                        var fields = new System.Collections.Generic.List<string>();
                        foreach(var off in new [] {4,12,16,24,28})
                        {
                            fields.Add(WithByteString(releaseString, str => {
                                Fn<This1>(Slot(baseMeta,off))(baseMeta,str);
                                return Esc(ReadByteString(str));
                            }));
                        }
                        int extra=Fn<IntThis0>(Slot(baseMeta,0x14))(baseMeta)&255;
                        int id=Fn<IntThis0>(Slot(baseMeta,8))(baseMeta);
                        Console.WriteLine("meta\t"+Esc(query)+"\t"+(Ptr(baseMeta,0).ToInt64()-module.ToInt64()).ToString("x")+"\t"+id+"\t"+extra+"\t"+String.Join("\t",fields.ToArray()));
                    }
                }
            }
            Fn<Destructor>(mfcStringRelease)(input);
        }
        IntPtr callContext=Zero(0x24);
        IntPtr requested=Zero(0x20);
        IntPtr results=Zero(0x20);
        Marshal.WriteIntPtr(callContext,0x10,ctrl);
        int n=Fn<ThreePtrs>(roles.GetSelectedChannelInfos)(callContext,requested,results);
        Guard(n>=0 && n<=int.MaxValue/0x58 && n==Marshal.ReadInt32(results,8),"native getter record count mismatch");
        Console.WriteLine("selected_channel_count="+n);
        IntPtr rowStart=Ptr(results,4);
        for (int i=0;i<n;i++)
        {
            var row=IntPtr.Add(rowStart,i*0x58);
            Console.WriteLine("record\t"+Marshal.ReadInt32(row,4)+"\t"+Esc(Text(row,0x14))+"\t"+
                Esc(Text(row,0x24))+"\t"+Esc(Text(row,0x28))+"\t"+Esc(Text(row,0x2c))+
                "\t"+Marshal.ReadInt32(row,8)+"\t"+Marshal.ReadInt32(row,0xc)+"\t"+Marshal.ReadInt32(row,0x10)+
                "\t"+Marshal.ReadInt32(row,0x18)+"\t"+Marshal.ReadInt32(row,0x1c)+"\t"+Marshal.ReadInt32(row,0x20));
        }
        Fn<SetSize>(roles.FreeSelectedChannelInfos)(results,0,-1);
        Marshal.FreeHGlobal(results);
        Marshal.FreeHGlobal(requested);
        Marshal.FreeHGlobal(callContext);
        Marshal.FreeHGlobal(input);
        Fn<Destructor>(roles.BufferDestroy)(buffer);
        Marshal.FreeHGlobal(buffer);
        Marshal.FreeHGlobal(raw);
        Fn<Destroy>(GetProcAddress(module,"DestroyDeviceCtrl"))(ctrl);
        return 0;
    }
}
