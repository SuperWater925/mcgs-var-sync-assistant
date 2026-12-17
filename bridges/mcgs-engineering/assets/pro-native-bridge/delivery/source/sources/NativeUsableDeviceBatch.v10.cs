// Engineering configuration only. No driver runtime, PLC connection, UI dialog or old trial Session.
// Pure borrowed field/buffer preimage, never native STORE before claim. Unknown extensions fail closed.
using System;using System.Collections;using System.Collections.Generic;using System.Diagnostics;
using System.Globalization;using System.IO;using System.Runtime.InteropServices;using System.Text;
using System.Web.Script.Serialization;using System.Security.Cryptography;
namespace McgsInternalBridge {
 internal static partial class NativeUsableDeviceBatch {
  internal const string AbiProfileSha="656cf9fc7c158ff8588dc106ffae2ec108e33e8d3e24b280b967e0f896705d76";
  const string RenameProfileSha="99ca0c2c5cd43baac791b86cebdfdf85367ea6a21cc9c6534dbf1ebeafa9ab08";
  internal static readonly string[] ImplementedKinds={"device-rename","device-delete","device-clone-template","device-flush","device-config-from-template"};
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr P0(IntPtr self);
  [UnmanagedFunctionPointer(CallingConvention.Cdecl)]delegate IntPtr Factory();
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr PP(IntPtr self,IntPtr value);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)][return:MarshalAs(UnmanagedType.I1)]delegate bool B0(IntPtr self);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)][return:MarshalAs(UnmanagedType.I1)]delegate bool BP(IntPtr self,IntPtr value);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr FindNode(IntPtr self,IntPtr value,IntPtr start);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr Dtor(IntPtr self,uint deleting);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)][return:MarshalAs(UnmanagedType.I1)]delegate bool RemoveModel(IntPtr model,IntPtr path,IntPtr decision);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr MemCtor(IntPtr self,uint growth);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr ArchiveCtor(IntPtr self,IntPtr file,uint mode,int buffer,IntPtr data);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate void V0(IntPtr self);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate void VP(IntPtr self,IntPtr value);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate void VI(IntPtr self,int value);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate int IP(IntPtr self,IntPtr value);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate int Refs(IntPtr self,IntPtr linker,IntPtr first);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)]delegate IntPtr PathCall(IntPtr self,IntPtr output);
  [UnmanagedFunctionPointer(CallingConvention.ThisCall)][return:MarshalAs(UnmanagedType.I1)]delegate bool Rename(IntPtr model,IntPtr target,IntPtr name,int confirm0,IntPtr error,int checkDuplicate1);
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode)]static extern IntPtr GetModuleHandleW(string module);
  [DllImport("kernel32.dll",EntryPoint="GetProcAddress")]static extern IntPtr GetProcAddressOrdinal(IntPtr module,IntPtr ordinal);
  static Dictionary<string,object> Map(object value){return (Dictionary<string,object>)value;}
  static string Json(object value){return NativePageControlPreparation.Json(value);}
  static string Hex(byte[] bytes){
    if(bytes.Length<65536)return BitConverter.ToString(bytes).Replace("-","").ToLowerInvariant();
    const string digits="0123456789abcdef";
    char[] result=new char[checked(bytes.Length*2)];
    for(int i=0;i<bytes.Length;i++){result[2*i]=digits[bytes[i]>>4];result[2*i+1]=digits[bytes[i]&15];}
    return new string(result);
   }
  static string Hash(byte[] bytes){using(var h=SHA256.Create())return Hex(h.ComputeHash(bytes));}

  // Api.Devices() describes one loaded CDocument. A status slot in another
  // WndDevice row still owns its global ObjData ID. Read the bound MCP itself,
  // never a caller-provided export, allow-list or list of protected IDs.
  internal sealed class SavedDeviceWindows {
   const int PageSize = 4096;
   static readonly Encoding Wide = new UnicodeEncoding(false,false,true);
   readonly Stream file;
   readonly Dictionary<int,List<int>> pages = new Dictionary<int,List<int>>();
   readonly Dictionary<int,byte[]> definitions = new Dictionary<int,byte[]>();

   static void Check(bool ok,string detail) {
    if (!ok) throw new InvalidDataException("Cannot verify saved Pro device status: " + detail);
   }
   static int U16(byte[] data,int offset) { return BitConverter.ToUInt16(data,offset); }
   static int I32(byte[] data,int offset) { return BitConverter.ToInt32(data,offset); }
   static byte[] Slice(byte[] data,int start,int size) {
    Check(start >= 0 && size >= 0 && start <= data.Length - size,"invalid field boundary");
    byte[] copy = new byte[size];
    Buffer.BlockCopy(data,start,copy,0,size);
    return copy;
   }
   static string Digest(Stream stream) {
    stream.Position=0;
    using (var sha=SHA256.Create()) return Hex(sha.ComputeHash(stream));
   }
   internal static int Read(string path,string expected,Action<string,int> protect) {
    using (var input=new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete)) {
     Check(Digest(input)==expected,"MCP preimage differs");
     var reader=new SavedDeviceWindows(input);
     int count=reader.ReadAll(protect);
     Check(Digest(input)==expected && NativeMemory.Hash(path)==expected,"MCP changed during inspection");
     return count;
    }
   }
   SavedDeviceWindows(Stream input) {
    file=input;
    Check(file.Length>=3*PageSize && file.Length%PageSize==0 && file.Length/PageSize<=0xffffff,"Jet 4 page count");
    byte[] header=Page(0);
    Check(Encoding.ASCII.GetString(header,4,16)=="Standard Jet DB\0" && I32(header,20)==1,"Jet 4 header");
    // Index only data-page owners. Never visit the payloads of unrelated tables.
    byte[] prefix=new byte[8];
    for (int i=1;i<file.Length/PageSize;i++) {
     file.Position=(long)i*PageSize;
     ReadFully(file,prefix);
     int owner=I32(prefix,4);
     if (prefix[0]!=1 || owner<2 || owner>=file.Length/PageSize) continue;
     List<int> list;
     if (!pages.TryGetValue(owner,out list)) pages.Add(owner,list=new List<int>());
     list.Add(i);
    }
   }
   static void ReadFully(Stream stream,byte[] data) {
    for (int pos=0;pos<data.Length;) {
     int n=stream.Read(data,pos,data.Length-pos);
     Check(n>0,"truncated record");
     pos+=n;
    }
   }
   byte[] Page(int index) {
    Check(index>=0 && index<file.Length/PageSize,"page outside MCP");
    file.Position=(long)index*PageSize;
    byte[] result=new byte[PageSize];
    ReadFully(file,result);
    return result;
   }
   static byte[] Slot(byte[] page,int slot,out int flags) {
    int count=U16(page,12), offset=14+2*slot;
    Check(slot>=0 && slot<count && 14+2*count<=PageSize,"Jet slot");
    int entry=U16(page,offset), start=entry&0x3fff;
    int end=slot==0 ? PageSize : U16(page,offset-2)&0x3fff;
    flags=entry&0xc000;
    Check(14+2*count<=start && start<=end && end<=PageSize &&
          (start<end || (flags&0x8000)!=0),"Jet slot boundary");
    return Slice(page,start,end-start);
   }
   IEnumerable<byte[]> Rows(int table) {
    int seen=0;
    List<int> list;
    Check(pages.TryGetValue(table,out list),"missing table data");
    foreach (int index in list) {
     byte[] page=Page(index);
     for (int slot=0;slot<U16(page,12);slot++) {
      int flags;
      byte[] row=Slot(page,slot,out flags);
      if ((flags&0x8000)!=0) continue;
      if ((flags&0x4000)!=0) {
       var visited=new HashSet<uint>();
       while ((flags&0x4000)!=0) {
        uint pointer=BitConverter.ToUInt32(row,0);
        Check(visited.Add(pointer),"forwarding cycle");
        byte[] target=Page((int)(pointer>>8));
        Check(target[0]==1 && I32(target,4)==table,"foreign forwarded row");
        row=Slot(target,(int)(pointer&255),out flags);
       }
      }
      ++seen;
      yield return row;
     }
    }
    Check(seen==I32(definitions[table],16),"incomplete Jet row inventory");
   }
   Dictionary<string,int> Columns(int table) {
    byte[] def=Page(table);
    definitions.Add(table,def);
    int n=U16(def,45), start=checked(63+12*I32(def,51)), pos=checked(start+25*n);
    Check(def[0]==2 && I32(def,4)==0 && start>=63 && n>0 && pos<=PageSize,"unsupported table definition");
    var result=new Dictionary<string,int>(StringComparer.OrdinalIgnoreCase);
    for (int i=0;i<n;i++) {
     int size=U16(def,pos);
     result.Add(Wide.GetString(def,pos+2,size),start+25*i);
     pos+=2+size;
    }
    return result;
   }
   static byte[] Field(byte[] def,int p,byte[] row) {
    int count=U16(row,0), mask=row.Length-(count+7)/8, id=U16(def,p+5);
    Check(id<count && mask>=2 && (row[mask+id/8]&(1<<(id%8)))!=0,"missing required Jet field");
    int start,end;
    if ((def[p+15]&1)!=0) {
     start=2+U16(def,p+21);
     end=start+U16(def,p+23);
    } else {
     int variable=U16(def,p+7), n=U16(row,mask-2), pos=mask-4-2*variable;
     Check(variable<n && pos>=4,"invalid Jet variable field");
     start=U16(row,pos);
     end=U16(row,pos-2);
     Check(end<=mask-4-2*n,"Jet variable boundary");
    }
    Check(start>=2 && end<=mask,"Jet field boundary");
    return Slice(row,start,end-start);
   }
   static int Number(byte[] def,int p,byte[] row) {
    byte[] value=Field(def,p,row);
    if (def[p]==3 && value.Length==2) return BitConverter.ToInt16(value,0);
    Check(def[p]==4 && value.Length==4,"invalid integer column");
    return I32(value,0);
   }
   static string TableName(byte[] raw) {
    if (raw.Length<2 || U16(raw,0)!=0xfeff) return Wide.GetString(raw);
    var result=new StringBuilder();
    bool wide=false;
    for (int i=2;i<raw.Length;) {
     int unit=wide ? U16(raw,i) : raw[i];
     i+=wide ? 2 : 1;
     if (unit==0) wide=!wide;
     else result.Append((char)unit);
    }
    return result.ToString();
   }
   byte[] Blob(byte[] descriptor) {
    Check(descriptor.Length>=12,"Jet long value header");
    uint word=BitConverter.ToUInt32(descriptor,0), mode=word>>30;
    int length=(int)(word&0x3fffffff);
    Check(length>0 && length<=file.Length && mode!=3,"Jet long value length");
    if (mode==2) {
     Check(descriptor.Length==12+length,"inline long value length");
     return Slice(descriptor,12,length);
    }
    uint next=BitConverter.ToUInt32(descriptor,4);
    var seen=new HashSet<uint>();
    using (var value=new MemoryStream()) {
     while (next!=0) {
      Check(seen.Add(next),"long value cycle");
      byte[] page=Page((int)(next>>8));
      Check(page[0]==1 && Encoding.ASCII.GetString(page,4,4)=="LVAL","foreign long value page");
      int flags;
      byte[] part=Slot(page,(int)(next&255),out flags);
      Check(flags==0,"unsupported long value slot");
      next=mode==1 ? 0 : BitConverter.ToUInt32(part,0);
      int skip=mode==1 ? 0 : 4;
      value.Write(part,skip,part.Length-skip);
      Check(value.Length<=length,"long value overflow");
     }
     Check(value.Length==length,"incomplete long value");
     return value.ToArray();
    }
   }
   int ReadAll(Action<string,int> protect) {
    var catalog=Columns(2);
    byte[] def=definitions[2];
    int table=0;
    Check(def[catalog["Name"]]==10,"catalogue name type");
    foreach (byte[] row in Rows(2)) {
     if (Number(def,catalog["Type"],row)!=1 ||
         !String.Equals(TableName(Field(def,catalog["Name"],row)),"WndDevice",StringComparison.OrdinalIgnoreCase)) continue;
     Check(table==0,"duplicate WndDevice table");
     table=Number(def,catalog["Id"],row);
     Check(table>2,"invalid WndDevice table");
    }
    Check(table!=0,"missing local WndDevice table");
    var columns=Columns(table);
    def=definitions[table];
    Check(def[columns["lbObjects"]]==11,"device archive type");
    var keys=new HashSet<int>();
    int leaves=0;
    foreach (byte[] row in Rows(table)) {
     int key=Number(def,columns["iWndDevID"],row);
     Check(key>=0 && keys.Add(key),"invalid or duplicate device window");
     byte[] archive=Blob(Field(def,columns["lbObjects"],row));
     leaves=checked(leaves+new Archive(archive).Read(protect));
    }
    Check(leaves>0,"no saved device leaves");
    return keys.Count;
   }

   // Decode only the MFC object graph needed to enumerate CDevDll status
   // records. Skip opaque driver payloads by their exact on-wire lengths.
   sealed class Archive {
    readonly BinaryReader reader;
    readonly Dictionary<int,string> classes=new Dictionary<int,string>();
    int slot=1, leaves;
    static byte[] Unwrap(byte[] raw) {
     if (raw.Length<8 || Encoding.ASCII.GetString(raw,0,8)!="MCGSZIPE") return raw;
     Check(raw.Length>22 && I32(raw,8)>0 && I32(raw,8)==I32(raw,12) &&
           (raw[16]&15)==8 && raw[16]>>4<=7 && (raw[17]&32)==0 &&
           ((raw[16]<<8)+raw[17])%31==0,"invalid MCGSZIPE header");
     int size=I32(raw,8);
     using (var input=new MemoryStream(raw,18,raw.Length-22,false))
     using (var inflate=new System.IO.Compression.DeflateStream(input,System.IO.Compression.CompressionMode.Decompress))
     using (var output=new MemoryStream()) {
      byte[] buffer=new byte[16384];
      uint a=1,b=0;
      int n;
      while ((n=inflate.Read(buffer,0,buffer.Length))>0) {
       Check(output.Length+n<=size,"MCGSZIPE overflow");
       output.Write(buffer,0,n);
       for (int i=0;i<n;i++) { a=(a+buffer[i])%65521; b=(b+a)%65521; }
      }
      int p=raw.Length-4;
      Check(output.Length==size && input.Position==input.Length &&
            (b>>8)==raw[p] && (b&255)==raw[p+1] && (a>>8)==raw[p+2] && (a&255)==raw[p+3],
            "incomplete MCGSZIPE archive or invalid Adler checksum");
      return output.ToArray();
     }
    }
    internal Archive(byte[] raw) { reader=new BinaryReader(new MemoryStream(Unwrap(raw),false)); }
    long Remaining { get { return reader.BaseStream.Length-reader.BaseStream.Position; } }
    void Skip(int n) {
     Check(n>=0 && n<=Remaining,"invalid MFC span");
     reader.BaseStream.Position+=n;
    }
    int Count() {
     int n=reader.ReadUInt16();
     if (n==65535) n=reader.ReadInt32();
     Check(n>=0 && n<=Remaining,"invalid MFC count");
     return n;
    }
    string Text(bool decode) {
     int n=reader.ReadByte();
     bool wide=false;
     if (n==255) {
      n=reader.ReadUInt16();
      if (n==65534) {
       wide=true;
       n=reader.ReadByte();
       if (n==255) n=reader.ReadUInt16();
      }
      if (n==65535) n=reader.ReadInt32();
     }
     int bytes=checked(n*(wide ? 2 : 1));
     Check(bytes>=0 && bytes<=Remaining,"invalid CString");
     if (!decode) { Skip(bytes); return null; }
     if (bytes==0) return "";
     Encoding codec=wide ? Wide : Encoding.GetEncoding(54936,EncoderFallback.ExceptionFallback,DecoderFallback.ExceptionFallback);
     string result=codec.GetString(reader.ReadBytes(bytes));
     Check(result.IndexOf('\0')<0,"embedded null in status name");
     return result;
    }
    string ClassName() {
     int token=reader.ReadUInt16();
     string name;
     if (token==65535) {
      reader.ReadUInt16();
      int size=reader.ReadUInt16();
      Check(size>0 && size<=Remaining,"invalid class definition");
      name=Encoding.ASCII.GetString(reader.ReadBytes(size));
      classes.Add(slot++,name);
     } else {
      Check(token>0x8000,"unsupported shared MFC object");
      name=classes[token&0x7fff];
     }
     ++slot;
     return name;
    }
    void Channel(Action<string,int> protect) {
     Text(false);
     string name=Text(protect!=null);
     Text(false); Text(false);
     int id=reader.ReadInt32();
     Skip(12);
     int flag=reader.ReadByte();
     Check(flag<=1,"invalid channel processing marker");
     if (flag==1) {
      for (int i=Count();i>0;i--) { ClassName(); Skip(32); }
      Skip(8);
      Text(false);
     }
     if (protect!=null) protect(name,id);
    }
    void Device(int depth,Action<string,int> protect) {
     Check(depth<256,"excessive device nesting");
     string kind=ClassName();
     Text(false); Text(false);
     Skip(12);
     for (int i=Count();i>0;i--) Text(false);
     Skip(checked(4*Count()));
     Skip(checked(4*Count()));
     int children=Count();
     if (kind=="CDevDll") {
      Check(children==0,"nested leaf");
      Text(false);
      Skip(9);
      Channel(protect);
      int count=reader.ReadInt32();
      Check(count>=0 && count<=Remaining/21,"invalid channel count");
      for (int i=0;i<count;i++) Channel(null);
      Skip(reader.ReadInt32());
      ++leaves;
      return;
     }
     Check(kind.StartsWith("CDevHal",StringComparison.Ordinal),"unknown device class");
     for (int i=0;i<children;i++) Device(depth+1,protect);
     if (kind.IndexOf("comm",StringComparison.OrdinalIgnoreCase)>=0 ||
         kind.IndexOf("serial",StringComparison.OrdinalIgnoreCase)>=0) {
      Skip(74); Text(false); Skip(4);
     } else { Skip(6); Text(false); Text(false); Skip(16); }
    }
    internal int Read(Action<string,int> protect) {
     using (reader) {
      Skip(5);
      Check(reader.ReadDouble()==12345.6 && Text(true).StartsWith("MCGS-SET DOCUMENT",StringComparison.Ordinal),
            "WndDevice header");
      for (int i=Count();i>0;i--) Device(0,protect);
      Check(Remaining==0,"unparsed device window tail");
      return leaves;
     }
    }
   }
  }

  static byte[] Unhex(object value){NativeMemory.Require(value is string&&((string)value).Length%2==0&&((string)value).Length<=32*1024*1024,"Bounded exact archive hex required.");string s=(string)value;byte[] b=new byte[s.Length/2];for(int i=0;i<b.Length;i++)b[i]=Byte.Parse(s.Substring(i*2,2),NumberStyles.HexNumber,CultureInfo.InvariantCulture);return b;}
  static Dictionary<string,object> Load(string path,string sha){NativeMemory.Require(File.Exists(path)&&NativeLazyFunctionProfile.SourceHash(path)==sha,"Device frozen profile differs.");return new JavaScriptSerializer{MaxJsonLength=Int32.MaxValue}.Deserialize<Dictionary<string,object>>(NativeLazyFunctionProfile.ReadText(path));}
  static int Num(object value){return value is string?Int32.Parse(((string)value).StartsWith("0x")?((string)value).Substring(2):(string)value,((string)value).StartsWith("0x")?NumberStyles.HexNumber:NumberStyles.Integer,CultureInfo.InvariantCulture):Convert.ToInt32(value);}
  static string Name(object value){NativeMemory.Require(value is string&&!String.IsNullOrEmpty((string)value)&&((string)value).IndexOf('\0')<0,"Exact bounded device name required.");new UnicodeEncoding(false,false,true).GetBytes((string)value);return (string)value;}
  static string CString(IntPtr storage,int maximum){IntPtr text=NativeMemory.Ptr(storage,0);int n=NativeMemory.I32(text,-12),capacity=NativeMemory.I32(text,-8);NativeMemory.Require(n>=0&&capacity>=n,"Device CString header differs.");byte[] b=NativeMemory.Bytes(text,checked(n*2+2));NativeMemory.Require(b[b.Length-2]==0&&b[b.Length-1]==0,"Device CString terminator differs.");return Encoding.Unicode.GetString(b,0,n*2);}
  sealed class Api {
   internal readonly NativeEngine Engine;internal readonly NativeContext Context;internal readonly NativeStrategyProfile.Api Shared;internal readonly IntPtr Root,Manager,Document;
   internal readonly IntPtr Mfc;readonly Dictionary<string,Dictionary<string,object>> guardRows=new Dictionary<string,Dictionary<string,object>>();readonly Dictionary<string,IntPtr> modules=new Dictionary<string,IntPtr>();readonly Dictionary<string,uint> preferred=new Dictionary<string,uint>();readonly Dictionary<string,IntPtr> functions=new Dictionary<string,IntPtr>();readonly Dictionary<string,Dictionary<string,object>> tables=new Dictionary<string,Dictionary<string,object>>();
   internal MemCtor MemoryConstruct{get{return Bind<MemCtor>("CMemFile_Ctor_ordinal566");}}   internal V0 MemoryDestroy{get{return Bind<V0>("CMemFile_Dtor_ordinal1187");}}   internal ArchiveCtor ArchiveConstruct{get{return Bind<ArchiveCtor>("Native_CArchive_Ctor");}}   internal V0 ArchiveDestroy{get{return Bind<V0>("Native_CArchive_Dtor");}}   internal VP Serialize{get{return Bind<VP>("DeviceSerialize");}}   internal Rename RenameWorker{get{return Bind<Rename>("ModelRenameWorker");}}   internal Refs ReferencePresence{get{return Bind<Refs>("ReferencePresence");}}   internal PathCall ObjectPath{get{return Bind<PathCall>("ObjectPath");}}   internal IP SaveDocument{get{return Bind<IP>("DeviceDocSaveData");}}   internal VI MarkDocument{get{return Bind<VI>("DeviceManagerSetModified");}}   internal FindNode ListFind{get{return Bind<FindNode>("DeviceListFind");}}   internal VP ListRemoveAt{get{return Bind<VP>("DeviceListRemoveAt");}}   internal Dtor DeleteDevice{get{return Bind<Dtor>("DeviceDeletingDtor");}}   internal RemoveModel ModelRemove{get{return Bind<RemoveModel>("ObjectModelRemove");}}   internal Factory CreateDevice{get{return Bind<Factory>("DeviceFactory");}}   internal VP CloneDevice{get{return Bind<VP>("DeviceClone");}}   internal VP SetParent{get{return Bind<VP>("DeviceParentSetter");}}   internal PP ListAddTail{get{return Bind<PP>("DeviceListAddTail");}}   internal B0 RegisterDevice{get{return Bind<B0>("DeviceRegisterReferences");}}   internal BP SetDeviceName{get{return Bind<BP>("DeviceNameSetter");}}   internal V0 ReleaseFrontend{get{return Bind<V0>("DeviceReleaseConfigurationFrontend");}}
   internal Api(NativeEngine engine,NativeContext context){Engine=engine;Context=context;Shared=new NativeStrategyProfile.Api(engine);Root=Shared.RootDoc();CurrentRoot();string directory=Path.Combine(NativeOperations.TaskRoot,"coverage-20261101","usable-edit-0001","data-recipe-device-prep","devices");var p=Load(Path.Combine(directory,"device-native-raw-preimage-profile.v8.json"),AbiProfileSha);
    foreach(object value in (IEnumerable)p["dependencies"]){var dep=Map(value);NativeMemory.Require(NativeLazyFunctionProfile.SourceHash(Path.Combine(NativeOperations.TaskRoot,Convert.ToString(dep["file"])))==Convert.ToString(dep["sha256"]),"Device reused profile differs.");}
    foreach(object value in (IEnumerable)p["modules"]){var row=Map(value);string name=Convert.ToString(row["name"]);IntPtr handle=GetModuleHandleW(name);NativeMemory.Require(handle!=IntPtr.Zero,"Device ABI module is not already loaded.");string path=null;foreach(ProcessModule m in Process.GetCurrentProcess().Modules)if(m.BaseAddress==handle){path=m.FileName;break;}NativeMemory.Require(path!=null&&NativeBinaryIdentity.Observe(Convert.ToString(row["sha256"]),NativeMemory.Hash(path),"NativeUsableDeviceBatch.v10:45:module"),"Actual device ABI module differs.");modules.Add(name,handle);preferred.Add(name,Convert.ToUInt32(row["preferred_base"]));}
    Mfc=modules["mfc110u.dll"];foreach(object value in (IEnumerable)p["code_guards"]){var row=Map(value);guardRows.Add(Convert.ToString(row["name"]),row);}foreach(object value in (IEnumerable)p["tables"]){var row=Map(value);tables.Add(Convert.ToString(row["name"]),row);}
    var rp=Load(Path.Combine(NativeOperations.TaskRoot,"coverage-20261101","usable-edit-0001","page-control-prep","reference-graph-and-rename-abi-profile.json"),RenameProfileSha);foreach(object value in (IEnumerable)rp["functions"]){var row=Map(value);string name=Convert.ToString(row["name"]);if(name!="ModelRenameWorker"&&name!="ObjectPath"&&name!="ReferencePresence")continue;row["module"]="McgsSetPro.exe";guardRows.Add(name,row);}
    Engine.RequireTable(context.ObjectModel,"ObjectModel");Manager=Engine.Call<NativeEngine.CdeclModule>("GetModuleObject")(1);Table(Manager,"DeviceManagerIObject");NativeMemory.Require(Marshal.ReadByte(Manager,0x48)==1,"Device module is not already loaded; cold preload is not allowed before a claim.");Document=NativeMemory.Ptr(Manager,0x44);NativeMemory.Require(Document!=IntPtr.Zero,"Already-loaded Device module has no owned document.");Table(Document,"DeviceDocument");Table(NativeMemory.Add(Manager,4),"DeviceManagerPreloadable");IntPtr service=NativeMemory.Add(Manager,0x34);Table(service,"DeviceService");NativeMemory.Require(Engine.Virtual(service,4)==Engine.Address(0x2A356),"Formal device document getter entry differs.");IntPtr formal=engine.Bind<P0>(Engine.Virtual(service,4))(service);NativeMemory.Require(formal==Document&&Marshal.ReadByte(Manager,0x48)==1&&NativeMemory.Ptr(Manager,0x44)==Document,"Formal native device document is not ready.");Table(Document,"DeviceDocument");Table(NativeMemory.Add(Manager,0x38),"DeviceManagerModifiable");
NativeMemory.Require(Engine.Virtual(context.ObjectModel,5)==Engine.Address(0x53864),"Device no-dialog model removal virtual slot differs.");
    // No original iterator or cold-load repair before claim; parent/doc must already be exact.
    Current();
   }
   void Guard(Dictionary<string,object> row,Dictionary<string,IntPtr> modules,Dictionary<string,uint> preferred){NativeLazyFunctionProfile.CheckRow(row,"device method");string module=Convert.ToString(row["module"]),name=Convert.ToString(row["name"]);byte[] b=Unhex(row["bytes"]);NativeCodeRelocation.RebaseDeltaInPlace(b,(IEnumerable)row["reloc_offsets"],unchecked((uint)(NativeMemory.U(modules[module])-preferred[module])));IntPtr at=NativeMemory.Add(modules[module],Num(row["rva"]));NativeMemory.Require(Hex(NativeMemory.Bytes(at,b.Length))==Hex(b),"Device exact native method differs: "+name);if(row.ContainsKey("ordinal"))NativeMemory.Require(GetProcAddressOrdinal(modules[module],new IntPtr(Num(row["ordinal"])))==at,"Device MFC ordinal differs.");functions[name]=at;}
   internal T Bind<T>(string name)where T:class{Dictionary<string,object> row;if(!guardRows.TryGetValue(name,out row))throw new NativeAbiUnavailableException("Requested device function is absent.","device",name);Guard(row,modules,preferred);return Marshal.GetDelegateForFunctionPointer(functions[name],typeof(T))as T;}
   void CheckTable(IntPtr table,Dictionary<string,object> row){NativeLazyFunctionProfile.CheckIdentity(row,"rva","col_rva");NativeMemory.Require(NativeMemory.Ptr(table,-4)==Engine.Address(Num(row["col_rva"])),"Device RTTI COL differs.");IntPtr col=NativeMemory.Ptr(table,-4),type=NativeMemory.Ptr(col,12);NativeMemory.Require(NativeMemory.I32(col,4)==Num(row["offset"])&&NativeMemory.Ascii(NativeMemory.Add(type,8),256)==Convert.ToString(row["rtti"]),"Device RTTI type/base offset differs.");}
   internal void Table(IntPtr instance,string name){var row=tables[name];CheckTable(Engine.Address(Num(row["rva"])),row);NativeMemory.Require(instance!=IntPtr.Zero&&NativeMemory.Ptr(instance,0)==Engine.Address(Num(tables[name]["rva"])),"Device native instance table differs: "+name);}
   internal void CurrentRoot(){NativeMemory.Require(IntPtr.Size==4&&EngineEntry.ExpectedUiThreadId>0&&NativeMemory.GetCurrentThreadId()==EngineEntry.ExpectedUiThreadId&&Shared.RootDoc()==Root&&NativeMemory.Ptr(Root,NativeLayout.Offset("root.object_model"))==Context.ObjectModel,"Device current root/model/UI differs.");NativeMemory.Require(String.Equals(Path.GetFullPath(NativeStrategyProfile.ReadBorrowedCString(NativeMemory.Add(Root,0x24),2048)),NativeEngineeringProjectScope.ExpectedProjectPath,StringComparison.OrdinalIgnoreCase),"Device operation requires the owned engineering fixture.");}
   internal void Current(){CurrentRoot();NativeMemory.Require(Marshal.ReadByte(Manager,0x48)==1&&NativeMemory.Ptr(Manager,0x44)==Document,"Device loaded document owner changed.");Table(Manager,"DeviceManagerIObject");Table(Document,"DeviceDocument");}
   internal List<IntPtr> Devices(){Current();IntPtr list=NativeMemory.Add(Document,0x164);int count=NativeMemory.I32(list,0xC);NativeMemory.Require(count>=0,"Device owning list bound differs.");IntPtr node=NativeMemory.Ptr(list,4),previous=IntPtr.Zero,tail=NativeMemory.Ptr(list,8);var result=new List<IntPtr>();var seen=new HashSet<uint>();for(int i=0;i<count;i++){NativeMemory.Require(node!=IntPtr.Zero&&seen.Add(NativeMemory.U(node))&&NativeMemory.Ptr(node,4)==previous,"Device owning list symmetry/cycle differs.");IntPtr complete=NativeMemory.Ptr(node,8);Table(complete,"DeviceComplete");Table(NativeMemory.Add(complete,4),"DeviceIObject");Table(NativeMemory.Add(complete,8),"DeviceModifiable");NativeMemory.Require(NativeMemory.Ptr(complete,0x9C)==Document&&NativeMemory.Ptr(complete,0xC)==Manager,"Device native document/parent ownership must already be exact; no preclaim parent repair.");result.Add(complete);previous=node;node=NativeMemory.Ptr(node,0);}NativeMemory.Require(node==IntPtr.Zero&&previous==tail,"Device owning list tail/count differs.");return result;}
   internal Dictionary<string,object> RawFields(IntPtr complete,bool requireCanonical=false){return RawFieldsCore(complete,requireCanonical,false);}
   internal Dictionary<string,object> RawFieldsShallow(IntPtr complete){return RawFieldsCore(complete,false,true);}
   Dictionary<string,object> RawFieldsCore(IntPtr complete,bool requireCanonical,bool allowChildren){Current();Table(complete,"DeviceComplete");uint flags=unchecked((uint)NativeMemory.I32(complete,0x18));byte authoritative=Marshal.ReadByte(complete,0x114);NativeMemory.Require(!requireCanonical||(authoritative!=0?flags|0x01000000U:flags&0xF0FFFFFFU)==flags,"Original SaveData would normalize raw flags; bind explicit flag changes before any operation.");var fields=new Dictionary<string,object>{{"name",CString(NativeMemory.Add(complete,0x28),Int32.MaxValue/2-1)},{"driver_model",CString(NativeMemory.Add(complete,0x2C),65536)},{"uid",CString(NativeMemory.Add(complete,0x118),65536)},{"flags_uint32",flags},{"field38_uint32",unchecked((uint)NativeMemory.I32(complete,0x38))},{"field3c_uint32",unchecked((uint)NativeMemory.I32(complete,0x3C))},{"field40_uint32",unchecked((uint)NativeMemory.I32(complete,0x40))},{"field48_uint32",unchecked((uint)NativeMemory.I32(complete,0x48))},{"field114_byte",authoritative},{"field134_uint32",unchecked((uint)NativeMemory.I32(complete,0x134))}};IntPtr children=ArrayData(complete,0x4C,Engine.Address(0xCF3F0C),4,allowChildren?65536:128);NativeMemory.Require(allowChildren||NativeMemory.I32(complete,0x54)==0,"Nonempty CDevObj child array requires the recursively guarded device-node entry.");var names=new List<object>();IntPtr data=ArrayData(complete,0x60,NativeMemory.Add(Mfc,0x36448),4,65536);int n=NativeMemory.I32(complete,0x68);for(int i=0;i<n;i++)names.Add(CString(NativeMemory.Add(data,checked(i*4)),65536));fields.Add("binding_name_strings",names);foreach(int offset in new int[]{0x74,0x88}){data=ArrayData(complete,offset,Engine.Address(0xCEAFA8),4,65536);n=NativeMemory.I32(complete,offset+8);fields.Add("array_"+offset.ToString("x")+"_uint32_bytes",n==0?"":Hex(NativeMemory.Bytes(data,checked(n*4))));}fields.Add("embedded_record",Record(NativeMemory.Add(complete,0xD8)));IntPtr vector=NativeMemory.Add(complete,0xCC),begin=NativeMemory.Ptr(vector,0),end=NativeMemory.Ptr(vector,4),limit=NativeMemory.Ptr(vector,8);uint bu=NativeMemory.U(begin),eu=NativeMemory.U(end),lu=NativeMemory.U(limit);NativeMemory.Require(bu<=eu&&eu<=lu&&(eu-bu)%0x24==0&&(lu-bu)%0x24==0&&(lu-bu)<=0x24*(ProS7Driver.IsTagDriver((string)fields["uid"])?1000000:4096),"Native DeviceReg vector ownership/stride bound differs.");var records=new List<object>();for(uint i=0;i<(eu-bu)/0x24;i++)records.Add(Record(NativeMemory.Add(begin,checked((int)i*0x24))));fields.Add("records",records);data=ArrayData(complete,0x100,NativeMemory.Add(Mfc,0x362B8),1,16*1024*1024);n=NativeMemory.I32(complete,0x108);fields.Add("driver_configuration_blob_hex",n==0?"":Hex(NativeMemory.Bytes(data,n)));return fields;}
   IntPtr ArrayData(IntPtr complete,int offset,IntPtr table,int width,int maximum){IntPtr array=NativeMemory.Add(complete,offset);NativeMemory.Require(NativeMemory.Ptr(array,0)==table,"Native device member array class differs.");int n=NativeMemory.I32(array,8),capacity=NativeMemory.I32(array,12);IntPtr data=NativeMemory.Ptr(array,4);NativeMemory.Require(n>=0&&capacity>=n&&(n==0||data!=IntPtr.Zero),"Native device member array ownership/count differs.");if(n!=0)NativeMemory.Readable(data,checked(checked(n*width)));return data;}
   Dictionary<string,object> Record(IntPtr record){NativeMemory.Require(NativeMemory.Ptr(record,0x20)==IntPtr.Zero,"Uncovered nonnull DeviceReg extension; no virtual getter/Serialize/claim is allowed.");var strings=new List<object>();for(int n=0;n<4;n++)strings.Add(CString(NativeMemory.Add(record,checked(n*4)),65536));return new Dictionary<string,object>{{"strings",strings},{"scalar_uint32_bytes",Hex(NativeMemory.Bytes(NativeMemory.Add(record,0x10),16))},{"extension_null",true}};}
  }

  sealed class Snapshot {internal IntPtr Complete;internal string Name,Raw;internal Dictionary<string,object> Fields;internal string State{get{return Json(Fields);}}internal Dictionary<string,object> Report(){return new Dictionary<string,object>{{"complete",NativeMemory.Hex(Complete)},{"iobject",NativeMemory.Hex(NativeMemory.Add(Complete,4))},{"name",Name},{"native_fields",Fields},{"native_fields_sha256",Hash(Encoding.UTF8.GetBytes(State))},{"native_complete_raw_hex",Raw},{"complete_native_serialization_claimed",false}};}}
  static Dictionary<string,Snapshot> Capture(Api api,bool canonical=false){var result=new Dictionary<string,Snapshot>(StringComparer.Ordinal);foreach(IntPtr p in api.Devices()){byte[] raw=NativeMemory.Bytes(p,0x140);var fields=api.RawFields(p,canonical);string name=Convert.ToString(fields["name"]);NativeMemory.Require(Hex(raw)==Hex(NativeMemory.Bytes(p,0x140))&&!result.ContainsKey(name),"Device pure raw read changed/duplicate identity.");result.Add(name,new Snapshot{Complete=p,Name=name,Fields=fields,Raw=Hex(raw)});}return result;}
  static string Catalog(Dictionary<string,Snapshot> values){var names=new List<string>(values.Keys);names.Sort(StringComparer.Ordinal);var list=new List<object>();foreach(string n in names)list.Add(values[n].Report());return Json(list);}
  static string RenamedFields(Snapshot old,string name){var copy=new JavaScriptSerializer{MaxJsonLength=Int32.MaxValue}.Deserialize<Dictionary<string,object>>(old.State);copy["name"]=name;return Json(copy);}
  static string ExceptNamePointer(string raw){byte[] bytes=Unhex(raw);for(int i=0x28;i<0x2C;i++)bytes[i]=0;return Hex(bytes);}
  static string Configuration(Dictionary<string,object> fields){var copy=new Dictionary<string,object>(fields);copy.Remove("flags_uint32");return Json(copy);}
  static string OriginalStoreProjectedFields(Snapshot value){var copy=new Dictionary<string,object>(value.Fields);uint raw=Convert.ToUInt32(copy["flags_uint32"]);copy["flags_uint32"]=Convert.ToByte(copy["field114_byte"])!=0?raw|0x01000000U:raw&0xF0FFFFFFU;return Json(copy);}
  static uint StoreFlags(IntPtr p){uint raw=unchecked((uint)NativeMemory.I32(p,0x18));return Marshal.ReadByte(p,0x114)!=0?raw|0x01000000U:raw&0xF0FFFFFFU;}
  sealed class NativeLinker:IDisposable {readonly Api api;internal readonly IntPtr Storage;bool constructed;internal NativeLinker(Api value,IntPtr target){api=value;Storage=Marshal.AllocHGlobal(4);Marshal.WriteInt32(Storage,0);try{NativeMemory.Require(api.ObjectPath(target,Storage)==Storage,"Device formal ObjectPath sret differs.");constructed=true;}catch{Dispose();throw;}}public void Dispose(){try{if(constructed){constructed=false;api.Shared.Bind<V0>("CStringDtor")(Storage);}}finally{Marshal.FreeHGlobal(Storage);}}}
  internal static Dictionary<string,object> Inspect(NativeEngine engine,NativeContext context){var api=new Api(engine,context);if(DriverProperties.DeviceTree.HasChildren(api))return DriverProperties.DeviceTree.InspectCatalog(api);var all=Capture(api,false);string moduleCatalog=Catalog(all);var values=new List<object>();foreach(var s in all.Values){using(var linker=new NativeLinker(api,NativeMemory.Add(s.Complete,4)))using(var output=new NativeStrategyProfile.CString(api.Shared,"")){var row=s.Report();row["native_archive_format_byte"]=Marshal.ReadByte(engine.Address(0xF8DD55));row["next_native_serial_counter"]=NativeMemory.I32(engine.Address(0xFB3FF0),0);row["native_module_catalog"]=moduleCatalog;row["native_device_document_dirty_int32"]=NativeMemory.I32(api.Document,NativeLayout.Offset("document.modified"));row["native_save_projection_ready"]=StoreFlags(s.Complete)==unchecked((uint)NativeMemory.I32(s.Complete,0x18));row["reference_presence_raw"]=api.ReferencePresence(context.ObjectModel,linker.Storage,output.Storage);values.Add(row);}}return new Dictionary<string,object>{{"ok",true},{"module_id",1},{"abi_profile_sha256",AbiProfileSha},{"devices",values},{"native_module_catalog",moduleCatalog},{"native_device_document_dirty_int32",NativeMemory.I32(api.Document,NativeLayout.Offset("document.modified"))},{"next_native_serial_counter",NativeMemory.I32(engine.Address(0xFB3FF0),0)},{"write_attempted",false},{"native_store_serializer_called",false},{"native_preimage_scope","raw complete plus parsed borrowed persistent fields/buffers; uncovered extensions reject"},{"no_raw_flag_normalization",true},{"whole_process_memory_unchanged_claimed",false},{"driver_runtime_PLC_calls",false},{"clone_project_registration_source_candidate_ready",true},{"clone_actual_verified",false},{"driver_address_setter_ready",false}};}
  internal static Prepared Prepare(NativeEngine engine,NativeContext context,NativeUsableEditPermit.Plan plan){return new Prepared(engine,context,plan.Actions);}
  internal sealed class Prepared:IDisposable {
   readonly Api api;readonly string initialDisk;string expectedDisk;readonly Dictionary<string,Snapshot> before;readonly List<Item> items=new List<Item>();readonly List<Dictionary<string,object>> results=new List<Dictionary<string,object>>();bool failed,disposed;
   sealed class Item {internal Dictionary<string,object> Action;internal Snapshot Before,Template;internal string Kind,AfterName,AfterFields;internal IntPtr Decision,NewComplete;internal bool CloneFactoryReturned,CloneReturned,AdoptionEntered,AdoptionReturned;internal int ExpectedSerial;internal NativeStrategyProfile.CString NameText,Error,First;internal NativeLinker Linker;internal bool Applied,Flushed;}
   internal Prepared(NativeEngine engine,NativeContext context,IEnumerable<Dictionary<string,object>> actions){api=new Api(engine,context);initialDisk=expectedDisk=NativeMemory.Hash(NativeUsableEditPermit.Fixture);before=Capture(api,false);try{var reserved=new HashSet<string>(before.Keys,StringComparer.OrdinalIgnoreCase);var seen=new HashSet<string>();foreach(var action in actions){string kind=Convert.ToString(action["kind"]);if(kind!="device-rename"&&kind!="device-delete"&&kind!="device-clone-template"&&kind!="device-flush"&&kind!="device-config-from-template")continue;NativeMemory.Require(Convert.ToString(action["abi_profile_sha256"])==AbiProfileSha,"Device action ABI differs.");var target=Map(action["target"]);var post=Map(action["after"]);NativeMemory.Require((kind=="device-config-from-template"&&post.Count==4&&Object.Equals(post["configuration_from_template"],true)&&Object.Equals(post["allow_original_native_save_projection"],true)&&Object.Equals(post["allow_original_driver_frontend_initialization"],true)&&Object.Equals(post["allow_original_driver_frontend_release"],true))||(kind=="device-flush"&&post.Count==2&&Object.Equals(post["configuration_unchanged"],true)&&Object.Equals(post["allow_original_native_save_projection"],true))||(kind=="device-delete"&&post.Count==2&&post.ContainsKey("absent")&&Object.Equals(post["allow_original_native_save_projection"],true))||(kind=="device-rename"&&post.Count==2&&post.ContainsKey("name")&&Object.Equals(post["allow_original_native_save_projection"],true))||(kind=="device-clone-template"&&post.Count==4&&Object.Equals(post["allow_original_native_save_projection"],true)&&post.ContainsKey("name")&&Object.Equals(post["allow_original_driver_frontend_initialization"],true)&&Object.Equals(post["allow_original_factory_visual_state"],true)),"Device after must declare exactly implemented operation/effects.");NativeMemory.Require(target["module_id"] is int&&(int)target["module_id"]==1,"Device action must bind engineering module1.");var moduleBefore=Map(action["before"]);NativeMemory.Require(moduleBefore.ContainsKey("native_module_catalog")&&Convert.ToString(moduleBefore["native_module_catalog"])==Catalog(before)&&moduleBefore.ContainsKey("native_device_document_dirty_int32")&&Num(moduleBefore["native_device_document_dirty_int32"])==NativeMemory.I32(api.Document,NativeLayout.Offset("document.modified")),"Full native device module catalog/dirty preimage differs.");if(kind=="device-flush"){NativeMemory.Require(PlanCount(actions)==1,"device-flush must be its own single module persistence action.");items.Add(new Item{Action=action,Kind=kind});continue;}string name=Name(target["name"]),newName=kind=="device-config-from-template"?name:kind!="device-delete"?Name(Map(action["after"])["name"]):null;NativeMemory.Require(before.ContainsKey(name)&&seen.Add(name)&&(kind=="device-delete"||kind=="device-config-from-template"||reserved.Add(newName)),"Device old/new name is absent/duplicate.");if(kind=="device-delete"){NativeMemory.Require(PlanCount(actions)==1&&Map(action["after"]).ContainsKey("absent")&&Object.Equals(Map(action["after"])["absent"],true),"Device delete requires its own single structural permit and absent=true.");}var s=before[name];var pre=Map(action["before"]);NativeMemory.Require(pre.ContainsKey("native_fields")&&Json(pre["native_fields"])==s.State&&pre["native_complete_raw_hex"] is string&&Convert.ToString(pre["native_complete_raw_hex"])==s.Raw,"Native parsed field/borrowed buffer and complete raw preimage differs.");var item=new Item{Action=action,Kind=kind,Before=s,AfterName=newName,AfterFields=kind!="device-delete"?RenamedFields(s,newName):null};items.Add(item);if(kind=="device-clone-template"||kind=="device-config-from-template"){NativeMemory.Require(Marshal.ReadByte(api.Engine.Address(0xF8DD55))==1,"Native device archive current-format byte1 is required; no global format write/restore is allowed.");NativeMemory.Require(PlanCount(actions)==1&&target.ContainsKey("expected_next_native_serial")&&(kind=="device-config-from-template"||Object.Equals(Map(action["after"])["allow_original_factory_visual_state"],true)),"Template clone requires one structural permit, exact native serial and explicit factory visual-state contract.");item.ExpectedSerial=Num(target["expected_next_native_serial"]);NativeMemory.Require(item.ExpectedSerial>=0&&item.ExpectedSerial<Int32.MaxValue&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==item.ExpectedSerial,"Next native device serial differs.");}if(kind=="device-config-from-template"){string template=Name(target["template_name"]);NativeMemory.Require(before.ContainsKey(template)&&template!=name,"Device configuration requires a distinct existing template.");item.Template=before[template];item.AfterFields=RenamedFields(item.Template,name);var wanted=new JavaScriptSerializer{MaxJsonLength=Int32.MaxValue}.Deserialize<Dictionary<string,object>>(item.AfterFields);NativeMemory.Require(Configuration(wanted)!=Configuration(s.Fields),"Template configuration is unchanged; avoid unnecessary native reset/save.");}if(kind!="device-delete")item.NameText=new NativeStrategyProfile.CString(api.Shared,newName);if(kind=="device-delete"||kind=="device-config-from-template"){item.Decision=Marshal.AllocHGlobal(3);for(int n=0;n<3;n++)Marshal.WriteByte(item.Decision,n,0);}item.Error=new NativeStrategyProfile.CString(api.Shared,"");item.First=new NativeStrategyProfile.CString(api.Shared,"");item.Linker=new NativeLinker(api,NativeMemory.Add(s.Complete,4));NativeMemory.Require(api.ReferencePresence(context.ObjectModel,item.Linker.Storage,item.First.Storage)==0,"Device has references; this entry requires a separately explicit consumer rewrite contract.");}ValidateBefore();}catch{failed=true;Dispose();throw;}}
   static int PlanCount(IEnumerable<Dictionary<string,object>> values){int n=0;foreach(var unused in values)n++;return n;}
   void Current(){NativeMemory.Require(!failed&&!disposed,"Device batch failed/disposed; no replay.");api.Current();NativeMemory.Require(NativeMemory.Hash(NativeUsableEditPermit.Fixture)==expectedDisk,"Device storage changed outside successful native save boundary.");}
   internal void ValidateBefore(){Current();foreach(var item in items)if(item.Kind=="device-clone-template"||item.Kind=="device-config-from-template")NativeMemory.Require(Marshal.ReadByte(api.Engine.Address(0xF8DD55))==1&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==item.ExpectedSerial,"Next native serial changed before Claim.");NativeMemory.Require(Catalog(Capture(api,false))==Catalog(before),"Complete device configuration/binding preimage changed after prepare.");}
   internal void Apply(NativeUsableEditPermit.Lease lease){try{foreach(var item in items){Current();lease.RequireCurrent();if(item.Kind=="device-flush"){NativeMemory.Require(Catalog(Capture(api,false))==Catalog(before),"Deferred device module changed after flush preparation.");lease.BeginApply(item.Action);item.Applied=true;lease.CompleteApply(item.Action);results.Add(new Dictionary<string,object>{{"action_id",item.Action["action_id"]},{"kind",item.Kind},{"edit_replayed",false},{"apply_project_mutator_calls",0}});continue;}var current=Capture(api,false);NativeMemory.Require(current.ContainsKey(item.Before.Name)&&current[item.Before.Name].Complete==item.Before.Complete&&current[item.Before.Name].State==item.Before.State&&current[item.Before.Name].Raw==item.Before.Raw,"Exact device target changed before native model rename.");NativeMemory.Require(api.ReferencePresence(api.Context.ObjectModel,item.Linker.Storage,item.First.Storage)==0,"Device acquired a native reference before rename.");lease.BeginApply(item.Action);NativeStrategyProfile.MarkRootDirty(api.Shared);lease.RequireApplying(item.Action);if(item.Kind=="device-clone-template"){NativeMemory.Require(Marshal.ReadByte(api.Engine.Address(0xF8DD55))==1&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==item.ExpectedSerial,"Native device serial changed before clone.");api.MarkDocument(NativeMemory.Add(api.Manager,0x38),1);lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-original-owned-factory");item.NewComplete=api.CreateDevice();item.CloneFactoryReturned=true;api.Table(item.NewComplete,"DeviceComplete");NativeOperationTrace.BeforeMutation("usable-device-original-archive-deep-clone");api.CloneDevice(item.NewComplete,item.Before.Complete);item.CloneReturned=true;NativeMemory.Require(NativeMemory.Ptr(item.NewComplete,0x9C)==api.Document&&NativeMemory.I32(item.NewComplete,0x14)==item.ExpectedSerial&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==checked(item.ExpectedSerial+1),"Native clone document/serial/counter differs.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-native-name-owned-clone");NativeMemory.Require(api.SetDeviceName(NativeMemory.Add(item.NewComplete,4),item.NameText.Storage),"Original clone name setter refused.");api.SetParent(NativeMemory.Add(item.NewComplete,4),api.Manager);NativeMemory.Require(NativeMemory.Ptr(item.NewComplete,0xC)==api.Manager,"Original clone parent setter did not bind exact manager.");var wanted=new JavaScriptSerializer{MaxJsonLength=Int32.MaxValue}.Deserialize<Dictionary<string,object>>(item.AfterFields);NativeMemory.Require(Configuration(api.RawFields(item.NewComplete,false))==Configuration(wanted),"Original private clone persistent fields/bindings differ from full template configuration.");NativeMemory.Require(Json(api.RawFields(item.Before.Complete))==OriginalStoreProjectedFields(item.Before),"Native clone changed template parsed configuration/bindings beyond exact granted original STORE visual projection.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-original-owning-list-adoption");item.AdoptionEntered=true;IntPtr position=api.ListAddTail(NativeMemory.Add(api.Document,0x164),item.NewComplete);item.AdoptionReturned=true;NativeMemory.Require(position!=IntPtr.Zero&&NativeMemory.Ptr(position,8)==item.NewComplete,"Native device list adoption did not return exact owner node.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-original-reference-registration");NativeMemory.Require(api.RegisterDevice(NativeMemory.Add(item.NewComplete,4)),"Original device reference registration/generate refused.");var cloned=Capture(api,false);NativeMemory.Require(cloned.Count==current.Count+1&&cloned.ContainsKey(item.AfterName)&&cloned[item.AfterName].Complete==item.NewComplete&&Configuration(cloned[item.AfterName].Fields)==Configuration(wanted),"Native adopted clone complete configuration/name/count differs.");foreach(var retained in current)NativeMemory.Require(cloned.ContainsKey(retained.Key)&&cloned[retained.Key].Complete==retained.Value.Complete&&cloned[retained.Key].State==(retained.Key==item.Before.Name?OriginalStoreProjectedFields(retained.Value):retained.Value.State),"Native clone changed retained parsed configuration/bindings beyond exact source STORE projection.");results.Add(new Dictionary<string,object>{{"action_id",item.Action["action_id"]},{"factory_returned",item.CloneFactoryReturned},{"clone_returned",item.CloneReturned},{"adoption_entered",item.AdoptionEntered},{"adoption_returned",item.AdoptionReturned},{"new_complete",NativeMemory.Hex(item.NewComplete)},{"new_visual_field18_raw_uint32",unchecked((uint)NativeMemory.I32(item.NewComplete,0x18))},{"template_complete_raw_before_own_clone",item.Before.Raw},{"template_complete_raw_after_own_clone",Hex(NativeMemory.Bytes(item.Before.Complete,0x140))},{"source_field18_before_uint32",item.Before.Fields["flags_uint32"]},{"source_field18_after_uint32",unchecked((uint)NativeMemory.I32(item.Before.Complete,0x18))},{"original_factory_visual_state_not_claimed_template_equal",true}});}else if(item.Kind=="device-config-from-template"){NativeMemory.Require(Marshal.ReadByte(api.Engine.Address(0xF8DD55))==1&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==item.ExpectedSerial,"Native device format/serial changed before configuration copy.");NativeOperationTrace.BeforeMutation("usable-device-config-model-remove-old-path");NativeMemory.Require(api.ModelRemove(api.Context.ObjectModel,item.Linker.Storage,item.Decision),"Original device configuration model removal refused.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-release-owned-configuration-frontend");api.ReleaseFrontend(item.Before.Complete);NativeMemory.Require(NativeMemory.Ptr(item.Before.Complete,0xFC)==IntPtr.Zero,"Original device frontend release did not clear its owner link.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-config-original-template-copy");api.CloneDevice(item.Before.Complete,item.Template.Complete);item.CloneReturned=true;NativeMemory.Require(NativeMemory.Ptr(item.Before.Complete,0x9C)==api.Document&&NativeMemory.I32(item.Before.Complete,0x14)==item.ExpectedSerial&&NativeMemory.I32(api.Engine.Address(0xFB3FF0),0)==item.ExpectedSerial+1,"Native configuration copy document/serial differs.");NativeMemory.Require(api.SetDeviceName(NativeMemory.Add(item.Before.Complete,4),item.NameText.Storage),"Original device configuration target-name restore refused.");api.SetParent(NativeMemory.Add(item.Before.Complete,4),api.Manager);var wanted=new JavaScriptSerializer{MaxJsonLength=Int32.MaxValue}.Deserialize<Dictionary<string,object>>(item.AfterFields);NativeMemory.Require(Configuration(api.RawFields(item.Before.Complete,false))==Configuration(wanted),"Existing target did not receive complete parsed template configuration/bindings.");lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-config-original-reference-refresh");NativeMemory.Require(api.RegisterDevice(NativeMemory.Add(item.Before.Complete,4)),"Original configured device reference registration/generate refused.");var configured=Capture(api,false);NativeMemory.Require(configured.Count==current.Count&&configured.ContainsKey(item.Before.Name)&&configured[item.Before.Name].Complete==item.Before.Complete&&Configuration(configured[item.Before.Name].Fields)==Configuration(wanted),"Configured device identity/count/full parsed configuration differs.");foreach(var retained in current)if(retained.Key!=item.Before.Name)NativeMemory.Require(configured.ContainsKey(retained.Key)&&configured[retained.Key].Complete==retained.Value.Complete&&configured[retained.Key].State==(retained.Key==item.Template.Name?OriginalStoreProjectedFields(retained.Value):retained.Value.State),"Configuration copy changed a retained device beyond exact template STORE projection.");results.Add(new Dictionary<string,object>{{"action_id",item.Action["action_id"]},{"kind",item.Kind},{"target_complete_before_and_after",NativeMemory.Hex(item.Before.Complete)},{"target_complete_raw_before",item.Before.Raw},{"target_complete_raw_after",Hex(NativeMemory.Bytes(item.Before.Complete,0x140))},{"template_complete_raw_before",item.Template.Raw},{"template_complete_raw_after",Hex(NativeMemory.Bytes(item.Template.Complete,0x140))},{"target_destructor_called",false},{"arbitrary_configuration_blob_written",false},{"incoming_reference_contract","zero"}});}else if(item.Kind=="device-delete"){NativeOperationTrace.BeforeMutation("usable-device-object-model-remove-no-dialog");NativeMemory.Require(api.ModelRemove(api.Context.ObjectModel,item.Linker.Storage,item.Decision),"Original no-dialog device model removal refused.");lease.RequireApplying(item.Action);IntPtr list=NativeMemory.Add(api.Document,0x164);IntPtr position=api.ListFind(list,item.Before.Complete,IntPtr.Zero);NativeMemory.Require(position!=IntPtr.Zero&&NativeMemory.Ptr(position,8)==item.Before.Complete,"Original device owning list Find did not return exact target.");NativeOperationTrace.BeforeMutation("usable-device-owning-list-remove");api.ListRemoveAt(list,position);lease.RequireApplying(item.Action);NativeOperationTrace.BeforeMutation("usable-device-scalar-deleting-dtor");api.DeleteDevice(item.Before.Complete,1);var retained=Capture(api);NativeMemory.Require(!retained.ContainsKey(item.Before.Name)&&retained.Count==current.Count-1,"Deleted native device still belongs to owning list or count differs.");foreach(var entry in current)if(entry.Key!=item.Before.Name)NativeMemory.Require(retained.ContainsKey(entry.Key)&&retained[entry.Key].Complete==entry.Value.Complete&&retained[entry.Key].Raw==entry.Value.Raw&&retained[entry.Key].State==entry.Value.State,"Device deletion changed retained configuration/bindings/raw complete.");}else{NativeOperationTrace.BeforeMutation("usable-device-model-rename-no-dialog");NativeMemory.Require(api.RenameWorker(api.Context.ObjectModel,NativeMemory.Add(item.Before.Complete,4),item.NameText.Storage,0,item.Error.Storage,1),"Original model device rename refused: "+CString(item.Error.Storage,4096));NativeMemory.Require(CString(NativeMemory.Add(item.Before.Complete,0x28),Int32.MaxValue/2-1)==item.AfterName&&Json(api.RawFields(item.Before.Complete))==item.AfterFields,"Device parsed configuration/bindings after native name change differ.");NativeMemory.Require(ExceptNamePointer(item.Before.Raw)==ExceptNamePointer(Hex(NativeMemory.Bytes(item.Before.Complete,0x140))),"Native rename changed a complete field other than the exact name pointer.");foreach(var entry in current)if(entry.Key!=item.Before.Name)NativeMemory.Require(Json(api.RawFields(entry.Value.Complete))==entry.Value.State&&Hex(NativeMemory.Bytes(entry.Value.Complete,0x140))==entry.Value.Raw,"Another device parsed configuration/binding/raw object changed.");}item.Applied=true;lease.CompleteApply(item.Action);results.Add(new Dictionary<string,object>{{"action_id",item.Action["action_id"]},{"kind",item.Kind},{"native_model_operation_completed",true},{"deleted_objects_not_dereferenced",item.Kind=="device-delete"},{"parsed_configuration_changed_only_exact_name",item.Kind=="device-rename"},{"raw_complete_changed_only_name_pointer",item.Kind=="device-rename"},{"complete_native_serialization_preimage_claimed",false}});}}catch{failed=true;throw;}}
   internal void Flush(NativeUsableEditPermit.Lease lease){try{Current();var actions=new List<Dictionary<string,object>>();foreach(var item in items){NativeMemory.Require(item.Applied&&!item.Flushed,"Device Apply did not finish or Flush already entered.");actions.Add(item.Action);}if(actions.Count==0)return;var beforeSave=Capture(api,false);lease.BeginFlushGroup(actions);foreach(var item in items)lease.RequireModulePersistence(item.Action,1);lease.RequireFlushingGroup(actions);NativeStrategyProfile.MarkRootDirty(api.Shared);api.MarkDocument(NativeMemory.Add(api.Manager,0x38),1);string prior=expectedDisk;var flagsBeforeSave=new Dictionary<uint,uint>();foreach(IntPtr p in api.Devices())flagsBeforeSave.Add(NativeMemory.U(p),StoreFlags(p));NativeOperationTrace.BeforeMutation("usable-device-document-native-save-data");int result=api.SaveDocument(api.Document,IntPtr.Zero);NativeMemory.Require(result==0,"Original C0DocDev saveData returned its failure/catch code.");var saved=Capture(api,false);NativeMemory.Require(saved.Count==beforeSave.Count,"Native device save changed owning-list count.");var projections=new List<object>();foreach(var entry in beforeSave){NativeMemory.Require(saved.ContainsKey(entry.Key)&&saved[entry.Key].Complete==entry.Value.Complete,"Native device save changed identity/name/order.");var wanted=new Dictionary<string,object>(entry.Value.Fields);uint expectedFlags=flagsBeforeSave[NativeMemory.U(entry.Value.Complete)];wanted["flags_uint32"]=expectedFlags;NativeMemory.Require(saved[entry.Key].State==Json(wanted),"Native device save changed parsed configuration/bindings beyond exact original visual-field projection.");projections.Add(new Dictionary<string,object>{{"name",entry.Key},{"complete",NativeMemory.Hex(entry.Value.Complete)},{"before_field18_raw_uint32",entry.Value.Fields["flags_uint32"]},{"expected_after_field18_raw_uint32",expectedFlags},{"actual_after_field18_raw_uint32",saved[entry.Key].Fields["flags_uint32"]},{"before_complete_raw_hex",entry.Value.Raw},{"after_complete_raw_hex",saved[entry.Key].Raw}});}api.MarkDocument(NativeMemory.Add(api.Manager,0x38),0);expectedDisk=NativeMemory.Hash(NativeUsableEditPermit.Fixture);results.Add(new Dictionary<string,object>{{"native_boundary","C0DocDev.SaveData"},{"before_expected_storage_sha256",prior},{"after_expected_storage_sha256",expectedDisk},{"normal_return_and_parsed_configuration_postimage_verified",true},{"field18_full_raw_observations_and_exact_projection",projections},{"complete_native_serialization_preimage_claimed",false},{"original_store_driver_cache_side_effects_may_occur_after_claim",true},{"arbitrary_storage_rebase",false},{"edit_replayed",false}});foreach(var item in items)item.Flushed=true;lease.CompleteFlushGroup(actions);}catch{failed=true;throw;}}
   internal Dictionary<string,object> Status(){var ownership=new List<object>();foreach(var item in items)if(item.Kind=="device-clone-template"||item.Kind=="device-config-from-template")ownership.Add(new Dictionary<string,object>{{"action_id",item.Action["action_id"]},{"native_owned_complete",NativeMemory.Hex(item.NewComplete)},{"factory_returned",item.CloneFactoryReturned},{"clone_returned",item.CloneReturned},{"adoption_entered",item.AdoptionEntered},{"adoption_returned",item.AdoptionReturned},{"unknown_failure_cleanup_or_retry_performed",false}});return new Dictionary<string,object>{{"kind","device-config-batch"},{"action_count",items.Count},{"clone_ownership",ownership},{"failed",failed},{"initial_storage_sha256",initialDisk},{"expected_storage_sha256",expectedDisk},{"results",results},{"root_save_check_reopen_verified",false},{"no_explicit_driver_runtime_PLC_connection_calls",true},{"native_save_driver_frontend_indirect_side_effects_not_fully_closed",true}};}
   public void Dispose(){if(disposed)return;disposed=true;Exception first=null;bool hadFailure=failed;for(int i=items.Count-1;i>=0;i--){var p=items[i];if(p.Decision!=IntPtr.Zero){Marshal.FreeHGlobal(p.Decision);p.Decision=IntPtr.Zero;}foreach(IDisposable x in new IDisposable[]{p.Linker,p.First,p.Error,p.NameText})if(x!=null)try{x.Dispose();}catch(Exception e){if(first==null)first=e;}}if(first!=null){failed=true;if(!hadFailure)throw first;}}
  }
 }
}
