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
    static IntPtr MakeByteString(IntPtr addr, string value)
    {
        var nativeString=Zero(24);
        Marshal.WriteInt32(nativeString,20,15);
        byte[] bytes=System.Text.Encoding.GetEncoding(936).GetBytes(value);
        var raw=Zero(bytes.Length+1);
        Marshal.Copy(bytes,0,raw,bytes.Length);
        Fn<StringAssign>(addr)(nativeString,raw,bytes.Length);
        Marshal.FreeHGlobal(raw);
        return nativeString;
    }
    static string ReadByteString(IntPtr str)
    {
        int len=Marshal.ReadInt32(str,16), cap=Marshal.ReadInt32(str,20);
        Guard(cap>=15 && cap<4*1024*1024 && len>=0 && len<=cap,"bad native byte string");
        byte[] raw = new byte[len];
        Marshal.Copy(cap>=16?Ptr(str,0):str,raw,0,len);
        return System.Text.Encoding.GetEncoding(936).GetString(raw);
    }
    static void FreeByteString(IntPtr str,IntPtr del)
    {
        if(Marshal.ReadInt32(str,20)>=16) Fn<NativeDelete>(del)(Ptr(str,0));
        Marshal.FreeHGlobal(str);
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
    static int Main(string[] args)
    {
        Console.OutputEncoding=System.Text.Encoding.UTF8;
        Guard(args.Length >= 2, "usage: exe inner.bin tag...");
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        SetDllDirectory(folder);
        IntPtr module = LoadLibrary(Path.Combine(folder,"Siemens_S7plus_1200_1500_Tag.ui"));
        Guard(module != IntPtr.Zero, "load .ui " + Marshal.GetLastWin32Error());
        Func<int,IntPtr> at = rva => IntPtr.Add(module,rva);
        IntPtr ctrl = Fn<Factory>(GetProcAddress(module,"CreateDeviceCtrl"))();
        Guard(ctrl != IntPtr.Zero && Ptr(ctrl,0)==at(0xebd1c), "wrong wrapper");
        IntPtr dev = Ptr(ctrl,8);
        Guard(dev != IntPtr.Zero && Ptr(dev,0)==at(0xebb94), "wrong inner Siemens controller");
        IntPtr tagManager = Ptr(dev,0x50);
        Guard(tagManager!=IntPtr.Zero && Ptr(tagManager,0)!=IntPtr.Zero,"tag manager missing");
        Console.WriteLine("controller_and_tag_manager_ready");

        byte[] bytes = File.ReadAllBytes(args[0]);
        IntPtr raw = Zero(bytes.Length);
        IntPtr buffer = Zero(0x28);
        Fn<This0>(at(0x64ad0))(buffer);
        Marshal.Copy(bytes,0,raw,bytes.Length);
        Fn<This1Long>(at(0x64ca0))(buffer,raw,bytes.Length);
        int status=Fn<IntThis1>(at(0x679d0))(tagManager,buffer);
        Console.WriteLine("deserialize_result="+status);
        Guard(status==0,"driver rejected inner symbol TLV");

        IntPtr iface=Fn<This0>(at(0x679a0))(tagManager);
        Guard(iface!=IntPtr.Zero,"native symbol interface missing");
        Console.WriteLine("live_symbol_interface_rva="+(Ptr(iface,0).ToInt64()-module.ToInt64()).ToString("x"));
        IntPtr input=Zero(4);



        IntPtr mfcStringAssign=Ptr(at(0xe6620),0);
        IntPtr mfcStringEmpty=Ptr(at(0xe69c8),0);
        IntPtr mfcStringRelease=Ptr(at(0xe69cc),0);
        string[] tags = args.Length==2 && args[1].StartsWith("@")
            ? File.ReadAllLines(args[1].Substring(1),System.Text.Encoding.UTF8)
            : System.Linq.Enumerable.ToArray(System.Linq.Enumerable.Skip(args,1));
        bool metaEnabled = Environment.GetEnvironmentVariable("S7PLUS_PROBE_METADATA") == "1";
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
                int selected=Fn<IntThis1>(at(0x32390))(dev,input)&255;
                Console.WriteLine(query+"\tfound\t"+typeCode+"\t"+selected+"\t"+String.Join("\t",values.ToArray()));
                if (metaEnabled)
                {
                    IntPtr narrow=MakeByteString(at(0x4aa0),query);
                    IntPtr meta=Fn<This1>(Slot(ctrl,0x5c))(ctrl,narrow);
                    FreeByteString(narrow,at(0xd2020));
                    if(meta==IntPtr.Zero) Console.WriteLine("meta_missing\t"+Esc(query));
                    else
                    {
                        IntPtr baseMeta=Fn<This0>(Slot(meta,0))(meta);
                        Guard(baseMeta!=IntPtr.Zero,"driver metadata base missing");
                        var fields = new System.Collections.Generic.List<string>();
                        foreach(var off in new [] {4,12,16,24,28})
                        {
                            IntPtr str=Zero(24);
                            Fn<This1>(Slot(baseMeta,off))(baseMeta,str);
                            fields.Add(Esc(ReadByteString(str)));
                            FreeByteString(str,at(0xd2020));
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
        int n=Fn<ThreePtrs>(at(0x2c590))(callContext,requested,results);
        Guard(n==Marshal.ReadInt32(results,8),"native getter record count mismatch");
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
        Fn<SetSize>(at(0x2c060))(results,0,-1);
        Marshal.FreeHGlobal(results);
        Marshal.FreeHGlobal(requested);
        Marshal.FreeHGlobal(callContext);
        Marshal.FreeHGlobal(input);
        Fn<Destructor>(at(0x64c40))(buffer);
        Marshal.FreeHGlobal(buffer);
        Marshal.FreeHGlobal(raw);
        Fn<Destroy>(GetProcAddress(module,"DestroyDeviceCtrl"))(ctrl);
        return 0;
    }
}
