// SPDX-License-Identifier: AGPL-3.0-only
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

internal static class NativeChannelProbe
{
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern IntPtr LoadLibrary(string path);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern bool SetDllDirectory(string path);
    [DllImport("kernel32.dll")] static extern uint SetErrorMode(uint mode);
    [DllImport("kernel32.dll")] static extern uint GetACP();
    static readonly Encoding Ansi = Encoding.GetEncoding(checked((int)GetACP()),
        EncoderFallback.ExceptionFallback, DecoderFallback.ExceptionFallback);

    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate IntPtr Factory();
    [UnmanagedFunctionPointer(CallingConvention.StdCall)] delegate int Destroy(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr This0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int IntThis0(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr This1(IntPtr self, IntPtr value);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int IntThis1(IntPtr self, IntPtr value);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate int This1Long(IntPtr self, IntPtr data, long count);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate void Destructor(IntPtr self);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr StringCtor(IntPtr self, [MarshalAs(UnmanagedType.LPWStr)] string value);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate int ThreePtrs(IntPtr self, IntPtr requested, IntPtr output);
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate void SetSize(IntPtr self, int size, int grow);
    static string Text(IntPtr row,int offset)
    {
        IntPtr data=Ptr(row,offset);
        Guard(data!=IntPtr.Zero,"missing native CString");
        int length=Marshal.ReadInt32(data,-12);
        Guard(length>=0 && length<=Marshal.ReadInt32(data,-8),"invalid native CString length");
        return Marshal.PtrToStringUni(data,length);
    }
    static string Esc(string value) { return value.Replace("\\","\\\\").Replace("\t","\\t").Replace("\r","\\r").Replace("\n","\\n"); }
    [UnmanagedFunctionPointer(CallingConvention.ThisCall)] delegate IntPtr StringAssign(IntPtr self, IntPtr text, int length);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)] delegate void NativeDelete(IntPtr ptr);
    static void AssignByteString(StringAssign assign,IntPtr nativeString,string value)
    {
        byte[] bytes=Ansi.GetBytes(value);
        Guard(Ansi.GetString(bytes)==value,"metadata path lost in local code page");
        var raw=Zero(checked(bytes.Length+1));
        try
        {
            Marshal.Copy(bytes,0,raw,bytes.Length);
            Guard(assign(nativeString,raw,bytes.Length)==nativeString,"native path assignment failed");
        }
        finally { Marshal.FreeHGlobal(raw); }
    }
    static string ReadByteString(IntPtr str)
    {
        int len=Marshal.ReadInt32(str,16), cap=Marshal.ReadInt32(str,20);
        Guard(cap>=15 && cap<4*1024*1024 && len>=0 && len<=cap,"bad native byte string");
        byte[] raw = new byte[len];
        IntPtr data=cap>=16?Ptr(str,0):str;
        Guard(data!=IntPtr.Zero,"null native byte string");
        Marshal.Copy(data,raw,0,len);
        return Ansi.GetString(raw);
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
    static T Fn<T>(IntPtr ptr) where T : class
    {
        Guard(ptr!=IntPtr.Zero,"missing native function");
        return (T)(object)Marshal.GetDelegateForFunctionPointer(ptr, typeof(T));
    }
    static void Guard(bool value, string label) { if (!value) throw new InvalidDataException(label); }
    static IntPtr Ptr(IntPtr ptr, int offset) { return Marshal.ReadIntPtr(ptr, offset); }
    static IntPtr Slot(StuS7PlusRoleBinding roles,IntPtr ptr, int offset)
    {
        Guard(ptr!=IntPtr.Zero,"missing native interface");
        long start=roles.UiBase.ToInt64();
        int slot=checked((int)(Ptr(ptr,0).ToInt64()-start)+offset);
        IntPtr function=Ptr(roles.UiRva(slot,false),0);
        return roles.UiRva(checked((int)(function.ToInt64()-start)),true);
    }
    sealed class NativeMemory : IDisposable
    {
        internal readonly IntPtr Address;
        internal NativeMemory(int size) { Address=Zero(size); }
        public void Dispose() { Marshal.FreeHGlobal(Address); }
    }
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

    // The manager's tree is not a channel row lookup interface. In particular
    // its slot 0x10 is not a verified CString -> tag call. Let the device
    // perform selection and read back its independent metadata and DTOs.
    internal static void SelectPaths(string[] tags, IntPtr device, Func<IntPtr,IntPtr> construct,
        Func<IntPtr,string,IntPtr> assign, Action<IntPtr> destroy, Func<IntPtr,IntPtr,int> select,
        Action<string> metadata)
    {
        using(var input=new NativeMemory(IntPtr.Size))
        {
            construct(input.Address);
            try
            {
                foreach(string query in tags)
                {
                    Guard(!String.IsNullOrEmpty(query) && query.IndexOf('\0')<0,"invalid S7Plus path");
                    assign(input.Address,query);
                    Guard(Text(input.Address,0)==query,"native CString assignment mismatch");
                    Guard((select(device,input.Address)&255)==1,"S7Plus selection rejected: "+Esc(query));
                    if(metadata!=null) metadata(query);
                }
            }
            finally { destroy(input.Address); }
        }
    }

    static Action<string> MetadataReader(StuS7PlusRoleBinding roles,IntPtr ctrl)
    {
        var assign=Fn<StringAssign>(roles.NarrowStringAssign);
        Action<IntPtr> release=Fn<NativeDelete>(roles.NativeDelete).Invoke;
        var describe=Fn<This1>(Slot(roles,ctrl,0x5c));
        return query => WithByteString(release, narrow => {
            AssignByteString(assign,narrow,query);
            IntPtr info=describe(ctrl,narrow);
            Guard(info!=IntPtr.Zero,"driver metadata missing: "+Esc(query));
            IntPtr meta=Fn<This0>(Slot(roles,info,0))(info);
            Guard(meta!=IntPtr.Zero,"driver metadata base missing");
            int extra=Fn<IntThis0>(Slot(roles,meta,0x14))(meta)&255;
            int id=Fn<IntThis0>(Slot(roles,meta,8))(meta);
            var fields=new System.Collections.Generic.List<string>();
            foreach(int off in new [] {4,12,16,24,28})
            {
                fields.Add(WithByteString(release,str => {
                    Fn<This1>(Slot(roles,meta,off))(meta,str);
                    return Esc(ReadByteString(str));
                }));
            }
            Console.WriteLine("meta\t"+Esc(query)+"\t"+(Ptr(meta,0).ToInt64()-roles.UiBase.ToInt64()).ToString("x")+
                "\t"+id+"\t"+extra+"\t"+String.Join("\t",fields.ToArray()));
            return true;
        });
    }

    static void ReadChannels(StuS7PlusRoleBinding roles,IntPtr ctrl,int expected)
    {
        using(var context=new NativeMemory(0x24))
        using(var requested=new NativeMemory(0x20))
        using(var results=new NativeMemory(0x20))
        {
            Marshal.WriteIntPtr(context.Address,0x10,ctrl);
            var release=Fn<SetSize>(roles.FreeSelectedChannelInfos);
            try
            {
                int n=Fn<ThreePtrs>(roles.GetSelectedChannelInfos)(context.Address,requested.Address,results.Address);
                Guard(n==expected && n<=int.MaxValue/0x58 && n==Marshal.ReadInt32(results.Address,8),
                      "native getter record count mismatch: "+n+" / "+expected);
                Console.WriteLine("selected_channel_count="+n);
                IntPtr rowStart=Ptr(results.Address,4);
                Guard(n==0 || rowStart!=IntPtr.Zero,"missing selected channel records");
                for(int i=0;i<n;i++)
                {
                    var row=IntPtr.Add(rowStart,i*0x58);
                    Console.WriteLine("record\t"+Marshal.ReadInt32(row,4)+"\t"+Esc(Text(row,0x14))+"\t"+
                        Esc(Text(row,0x24))+"\t"+Esc(Text(row,0x28))+"\t"+Esc(Text(row,0x2c))+
                        "\t"+Marshal.ReadInt32(row,8)+"\t"+Marshal.ReadInt32(row,0xc)+"\t"+Marshal.ReadInt32(row,0x10)+
                        "\t"+Marshal.ReadInt32(row,0x18)+"\t"+Marshal.ReadInt32(row,0x1c)+"\t"+Marshal.ReadInt32(row,0x20));
                }
            }
            finally { release(results.Address,0,-1); }
        }
    }

    static void Probe(StuS7PlusRoleBinding roles, IntPtr ctrl, IntPtr raw, int size, string[] tags)
    {
        Guard(Ptr(ctrl,0)==roles.ControllerVtable,"wrong wrapper");
        IntPtr dev=Ptr(ctrl,roles.ControllerDeviceOffset);
        Guard(dev!=IntPtr.Zero && Ptr(dev,0)==roles.DeviceVtable,"wrong inner Siemens controller");
        IntPtr tagManager=Ptr(dev,roles.DeviceTagManagerOffset);
        Guard(tagManager!=IntPtr.Zero && Ptr(tagManager,0)!=IntPtr.Zero,"tag manager missing");
        Console.WriteLine("controller_and_tag_manager_ready");

        using(var buffer=new NativeMemory(roles.MemoryBufferBytes))
        {
            var release=Fn<Destructor>(roles.BufferDestroy);
            Fn<This0>(roles.BufferCreate)(buffer.Address);
            try
            {
                Guard(Ptr(buffer.Address,0)==roles.BufferVtable,"wrong native buffer type");
                Fn<This1Long>(roles.BufferAttach)(buffer.Address,raw,size);
                int status=Fn<IntThis1>(roles.ManagerDeserialize)(tagManager,buffer.Address);
                Console.WriteLine("deserialize_result="+status);
                Guard(status==0,"driver rejected inner symbol TLV");
            }
            finally { release(buffer.Address); }
        }
        IntPtr tree=Fn<This0>(roles.ManagerGetTree)(tagManager);
        Guard(tree!=IntPtr.Zero,"native symbol interface missing");

        bool metaEnabled=Environment.GetEnvironmentVariable("S7PLUS_PROBE_METADATA")=="1";
        SelectPaths(tags,dev,Fn<This0>(roles.MfcCStringConstruct).Invoke,Fn<StringCtor>(roles.MfcCStringAssign).Invoke,
            Fn<Destructor>(roles.MfcCStringDestroy).Invoke,Fn<IntThis1>(roles.AddSelectedPath).Invoke,
            metaEnabled ? MetadataReader(roles,ctrl) : null);
        ReadChannels(roles,ctrl,tags.Length);
    }

    static int Main(string[] args)
    {
        SetErrorMode(0x0001|0x0002|0x8000); // no interactive error boxes in an isolated worker
        Console.OutputEncoding=new UTF8Encoding(false,true);
        try
        {
            Guard(IntPtr.Size==4 && args.Length>=2,"usage: exe inner.bin tag...");
            string[] tags=args.Length==2 && args[1].StartsWith("@")
                ? File.ReadAllLines(args[1].Substring(1),new UTF8Encoding(false,true))
                : System.Linq.Enumerable.ToArray(System.Linq.Enumerable.Skip(args,1));
            byte[] bytes=File.ReadAllBytes(args[0]);
            Guard(bytes.Length>=20,"truncated inner symbol TLV");
            string folder=AppDomain.CurrentDomain.BaseDirectory;
            Guard(SetDllDirectory(folder),"cannot set isolated driver folder");
            string driver=SelectUi(folder);
            IntPtr module=LoadLibrary(driver);
            Guard(module!=IntPtr.Zero,"load .ui "+Marshal.GetLastWin32Error());
            var roles=StuS7PlusRoleBinding.Resolve(module,driver);
            var destroy=Fn<Destroy>(roles.UiExport("DestroyDeviceCtrl"));
            // The detached controller may borrow the attached bytes until destruction.
            using(var raw=new NativeMemory(bytes.Length))
            {
                Marshal.Copy(bytes,0,raw.Address,bytes.Length);
                IntPtr ctrl=Fn<Factory>(roles.UiExport("CreateDeviceCtrl"))();
                Guard(ctrl!=IntPtr.Zero,"missing detached controller");
                try { Probe(roles,ctrl,raw.Address,bytes.Length,tags); }
                finally { destroy(ctrl); }
            }
            return 0;
        }
        catch(Exception error)
        {
            Console.Error.WriteLine("NativeChannelProbe: "+error.Message);
            return 1;
        }
    }
}
