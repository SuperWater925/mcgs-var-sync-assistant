using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;

namespace McgsInternalBridge {
    public static class EngineEntry {
        [ThreadStatic]internal static int ExpectedUiThreadId;
        public static Dictionary<string,object> PrepareRequest(Dictionary<string,object> request){return NativeRequestPipeline.Prepare(request);}
        public static Dictionary<string,object> FinalizeResponse(Dictionary<string,object> request,Dictionary<string,object> response){return NativeRequestPipeline.Finish(request,response);}
        public static Dictionary<string,object> Dispatch(Dictionary<string,object> request,object datObj,int uiThreadId) {
            NativeMemory.Require(uiThreadId>0 && NativeMemory.GetCurrentThreadId()==uiThreadId,"Engine entry is outside captured host UI thread.");
            NativeMemory.Require(ExpectedUiThreadId==0,"Nested engine entry is refused before changing the active request scope or trace.");ExpectedUiThreadId=uiThreadId;
            NativeOperationTrace.MutationAttempted=false;NativeOperationTrace.Phase="preconditions";NativeBinaryIdentity.Begin(request);
            NativeAbiTargetProfiles.BeginRequest(request);
            NativeRequestPipeline.NativeStarted(request);
            try {
                NativeEngineeringProjectScope.Enter(request); NativeOperationTrace.Begin(request);
                var result=NativeOperations.Dispatch(request,datObj);
                result["write_attempted"]=NativeOperationTrace.MutationAttempted;result["operation_phase"]=NativeOperationTrace.Phase;result["vendor_binary_identity"]=NativeBinaryIdentity.Snapshot();return NativeRequestPipeline.IsPrepared(request)?result:NativeEngineeringLargeReceipt.Pack(request,result);
            } catch(Exception e) {
                return new Dictionary<string,object>{{"ok",false},{"error",e.Message},{"error_type",e.GetType().Name},{"hresult","0x"+e.HResult.ToString("X8")},
                    {"write_attempted",NativeOperationTrace.MutationAttempted},{"operation_phase",NativeOperationTrace.Phase},{"managed_stack",e.StackTrace},{"comparison_evidence",NativeEngineeringComparisonEvidence.Metadata(e)},{"vendor_binary_identity",NativeBinaryIdentity.Snapshot()},
                    {"project_writes_quarantined",true},{"writer_ready",false},{"project_write_gate_policy",NativeProjectWriteGate.Policy}};
            } finally{try{NativeEngineeringProjectScope.Exit();}finally{try{NativeOperationTrace.End(request);}finally{NativeAbiTargetProfiles.EndRequest();NativeBinaryIdentity.End();ExpectedUiThreadId=0;}}}
        }
    }
    internal static class NativeOperationTrace {
        [ThreadStatic]internal static bool MutationAttempted;
        [ThreadStatic]internal static string Phase;
        [ThreadStatic]static string operation;
        [ThreadStatic]static NativeRequestPipeline.TraceWriter writer;
        internal static void Begin(Dictionary<string,object> request) {
            NativeOpaqueDrawState.ResetRequestImages();
            object value;operation=request!=null && request.TryGetValue("op",out value)?Convert.ToString(value,CultureInfo.InvariantCulture):"";
            writer=new NativeRequestPipeline.TraceWriter(Path.Combine(NativeOperations.TaskRoot,"extensions","native-operation-trace.jsonl"));
            Record();
        }
        internal static void End(Dictionary<string,object> request){NativeOpaqueDrawState.ResetRequestImages();var current=writer;writer=null;NativeRequestPipeline.NativeFinished(request,current);if(current!=null&&!NativeRequestPipeline.IsPrepared(request))current.Drain();}
        internal static void BeforeMutation(string phase){MutationAttempted=true;Phase=phase;Record();}
        internal static void SetPhase(string phase){Phase=phase;Record();}
        static void Record() {
            // Capture the phase on the UI thread; the background writer publishes it.
            // The durable queue claim remains authoritative on timeout or process exit.
            var row=new Dictionary<string,object>{{"utc",DateTime.UtcNow.ToString("o",CultureInfo.InvariantCulture)},
                {"process_id",Process.GetCurrentProcess().Id},{"native_thread_id",NativeMemory.GetCurrentThreadId()},
                {"engine",typeof(NativeOperationTrace).Assembly.ManifestModule.Name},{"op",operation},{"phase",Phase},{"write_attempted",MutationAttempted}};
            if(writer!=null)writer.Add(row);
        }
    }
    internal static partial class NativeOperations {
        internal const string TaskRoot=@"D:\unbound-task-root";
        internal static Dictionary<string,object> Dispatch(Dictionary<string,object> request,object datObj) {
            NativeMemory.Require(EngineEntry.ExpectedUiThreadId>0 && NativeMemory.GetCurrentThreadId()==EngineEntry.ExpectedUiThreadId,"Native operation is outside host UI thread.");
            NativeMemory.Require(IntPtr.Size==4,"Expected x86 editor process.");
            NativeMemory.Require(request!=null,"Expected request object.");
            string op=Text(request,"op");
            if(op=="ping")return new Dictionary<string,object>{{"ok",true},{"op",op},{"host_bits",32},{"ui_thread_id",EngineEntry.ExpectedUiThreadId},{"native_business_method_called",false},{"project_writes_quarantined",true},{"writer_ready",false},{"project_write_gate_policy",NativeProjectWriteGate.Policy}};
            string expected=Path.GetFullPath(Text(request,"expected_project"));
            string allowed=Path.GetFullPath(TaskRoot).TrimEnd('\\')+"\\";
            bool currentEngineering=op=="engineering-edit-inspect"||op=="engineering-edit-batch"||op=="engineering-project-lifecycle-read"||op=="engineering-project-close-reopen-original";
            if(!currentEngineering)NativeMemory.Require(expected.StartsWith(allowed,StringComparison.OrdinalIgnoreCase),"Legacy trial operation requires its original workspace.");
            NativeMemory.Require(File.Exists(expected),"Expected isolated project is absent.");
            string policyRefusal = NativeProjectWriteGate.RejectionReason(op);
            if (policyRefusal != null) {
                NativeOperationTrace.SetPhase("project-write-preimage-gate-refused");
                throw new InvalidOperationException(policyRefusal);
            }
            if(op=="page-owner-inspect" || op=="native-save" || op=="native-save-root-only" || op=="page-copy-test")RequirePageFixture(expected);
            if(op=="page-copy-test")RequirePageSourceId(request);
            var engine=new NativeEngine();
            NativeOperationTrace.SetPhase("native-project-identity");
            // datObj remains in the stable loader signature only; identity and business calls use native state.
            string actual=NativePageDuplicateProfile.CurrentProjectPath(engine);
            NativeMemory.Require(!String.IsNullOrEmpty(actual),"Current native project identity is unavailable.");
            if(!NativeEngineeringProjectScope.SameFile(actual,expected)){
                NativeMemory.Require(op=="engineering-edit-inspect" && Path.IsPathRooted(actual) && File.Exists(actual),
                    "Current native project identity does not match isolated trial.");
                // No target selectors or editor actions against a different project.
                return new Dictionary<string,object>{{"ok",true},{"op",op},{"other_project",true},
                    {"write_attempted",false},{"actual_project",Path.GetFullPath(actual)},
                    {"process_id",Process.GetCurrentProcess().Id},{"creation_filetime",Process.GetCurrentProcess().StartTime.ToFileTimeUtc()},
                    {"native_thread_id",NativeMemory.GetCurrentThreadId()},{"editor_image_sha256",engine.ImageSha256}};
            }
            NativeEngineeringProjectScope.BindNativeIdentity(actual);var context=engine.Attach();
            NativeOperationTrace.SetPhase("attached");
            Dictionary<string,object> result=null;
            if(op=="native-read-tree") {
                result=new Dictionary<string,object>{{"ok",true},{"op",op},{"write_attempted",false},{"native_business_method_called",true},
                    {"engine_image_base",NativeMemory.Hex(engine.ImageBase)},{"engine_image_sha256",engine.ImageSha256},
                    {"user_window_service",NativeMemory.Hex(context.WindowService)},{"window_manager",NativeMemory.Hex(context.WindowManager)},
                    {"root",NativeMemory.Hex(context.Root)},{"nodes",engine.ReadTree(context.Root)}};
            } else DispatchAdditional(request,datObj,engine,context,ref result);
            NativeMemory.Require(result!=null,"Unsupported internal engineering operation: "+op);
            if(!result.ContainsKey("ok"))result["ok"]=true;
            result["legacy_project_writes_quarantined"]=true;result["project_writes_quarantined"]=op!="engineering-edit-batch"&&op!="engineering-project-close-reopen-original";result["writer_ready"]=(op=="engineering-edit-batch"||op=="engineering-project-close-reopen-original") && Convert.ToBoolean(result["ok"]);result["project_write_gate_policy"]=NativeProjectWriteGate.Policy;
            if(op=="engineering-edit-inspect" && result.ContainsKey("catalog_only") && Object.Equals(result["catalog_only"],true)){
                NativeMemory.Require(NativeEngineeringProjectScope.SameFile(actual,expected),"Pro catalog project identity changed.");
                result["catalog_requested_project"]=expected;
                result["catalog_same_file"]=true;
            }
            result["actual_project"]=actual;result["identity_source"]="native C0DocManage/CDocument path";result["internal_engineering_api"]=true;
            return result;
        }
        static partial void DispatchAdditional(Dictionary<string,object> request,object datObj,NativeEngine engine,NativeContext context,ref Dictionary<string,object> result);
        internal static string Text(Dictionary<string,object> request,string key) {
            object value;NativeMemory.Require(request.TryGetValue(key,out value),"Missing request field: "+key);
            return Convert.ToString(value,CultureInfo.InvariantCulture);
        }
        internal static void RequirePageFixture(string expected) {
            string fixture=NativeEngineeringProjectScope.ExpectedProjectPath;
            NativeMemory.Require(Path.GetFullPath(expected).Equals(fixture,StringComparison.OrdinalIgnoreCase),"Page operations require the exact owned fixtures/initial.MCP target.");
        }
        internal static void RequirePageSourceId(Dictionary<string,object> request) {
            object source;
            if(request.TryGetValue("source_archive_id",out source))NativeMemory.Require(Convert.ToInt32(source,CultureInfo.InvariantCulture)==2,"Page copy permits only source archive ID2.");
        }
    }

    internal sealed class NativeContext {
        readonly NativeEngine engine;IntPtr service,manager,root,model;
        internal NativeContext(NativeEngine value){engine=value;}
        void Model(){if(model!=IntPtr.Zero)return;IntPtr current=engine.Call<NativeEngine.CdeclPointer>("GetCurrentObjectModel")();engine.RequireTable(current,"ObjectModel");IntPtr value=engine.Call<NativeEngine.ThisPointer>("ObjectModel_getRoot")(current);engine.RequireTable(value,"ObjectRoot.IObject");NativeMemory.Require(engine.Bind<NativeEngine.ThisInt>(engine.Virtual(value,20))(value)==12&&engine.Bind<NativeEngine.ThisPointer>(engine.Virtual(value,15))(value)==IntPtr.Zero,"Unexpected project-root identity.");model=current;root=value;}
        void Windows(){if(service!=IntPtr.Zero)return;IntPtr value=engine.Call<NativeEngine.CdeclPointer>("GetUserWindowService")();NativeMemory.Require(value!=IntPtr.Zero,"No current user-window service.");engine.RequireTable(value,"UserWindowObjectManager.IUserWindowService");int offset=NativeMemory.I32(NativeMemory.Ptr(NativeMemory.Ptr(value,0),-4),4);IntPtr owner=NativeMemory.Add(value,-offset);engine.RequireTable(owner,"UserWindowObjectManager.IObject");NativeMemory.Require(engine.Call<NativeEngine.CdeclModule>("GetModuleObject")(0)==owner&&engine.Bind<NativeEngine.ThisInt>(engine.Virtual(owner,20))(owner)==0&&engine.Bind<NativeEngine.ThisPointer>(engine.Virtual(owner,15))(owner)==Root,"Window service module/root identity differs.");manager=owner;service=value;}
        internal IntPtr WindowService{get{Windows();return service;}}
        internal IntPtr WindowManager{get{Windows();return manager;}}
        internal IntPtr Root{get{Model();return root;}}
        internal IntPtr ObjectModel{get{Model();return model;}}
    }

    internal static class NativeMemory {
        [DllImport("kernel32.dll")]internal static extern int GetCurrentThreadId();
        [StructLayout(LayoutKind.Sequential)]struct MemoryInfo {
            public IntPtr BaseAddress,AllocationBase;public uint AllocationProtect;public UIntPtr RegionSize;public uint State,Protect,Type;
        }
        [DllImport("kernel32.dll",SetLastError=true)]static extern UIntPtr VirtualQuery(IntPtr address,out MemoryInfo info,UIntPtr length);
        internal static void Require(bool valid,string message){if(!valid)throw new InvalidOperationException(message);}
        internal static uint U(IntPtr value){return unchecked((uint)value.ToInt32());}
        internal static IntPtr Add(IntPtr pointer,int bytes) {
            long address=(long)U(pointer)+bytes;Require(address>=0 && address<=UInt32.MaxValue,"Native pointer arithmetic overflow.");return new IntPtr(unchecked((int)(uint)address));
        }
        internal static string Hex(IntPtr value){return "0x"+U(value).ToString("X8");}
        internal static void Readable(IntPtr pointer,int length) {
            Require(pointer!=IntPtr.Zero && length>=0,"Invalid native read range.");
            ulong cursor=U(pointer),end=cursor+(uint)length;Require(end<=UInt32.MaxValue,"Native read overflow.");
            while(cursor<end) {
                MemoryInfo info;UIntPtr size=VirtualQuery(new IntPtr(unchecked((int)(uint)cursor)),out info,new UIntPtr((uint)Marshal.SizeOf(typeof(MemoryInfo))));
                Require(size!=UIntPtr.Zero && info.State==0x1000 && (info.Protect&0x100)==0 && (info.Protect&0xFF)!=1 && info.Protect!=0,"Native range is not committed/readable.");
                ulong next=(ulong)U(info.BaseAddress)+info.RegionSize.ToUInt64();Require(next>cursor,"Native memory query did not advance.");cursor=Math.Min(next,end);
            }
        }
        internal static int I32(IntPtr value,int offset){IntPtr p=Add(value,offset);Readable(p,4);return Marshal.ReadInt32(p);}
        internal static IntPtr Ptr(IntPtr value,int offset){return new IntPtr(I32(value,offset));}
        internal static byte[] Bytes(IntPtr value,int length){Readable(value,length);var bytes=new byte[length];Marshal.Copy(value,bytes,0,length);return bytes;}
        internal static string Ascii(IntPtr value,int maximum) {
            var bytes=new List<byte>();
            for(int i=0;i<maximum;i++){Readable(Add(value,i),1);byte b=Marshal.ReadByte(value,i);if(b==0)return Encoding.ASCII.GetString(bytes.ToArray());Require(b>=32 && b<=126,"Invalid RTTI type string.");bytes.Add(b);}
            throw new InvalidOperationException("RTTI string exceeds bound.");
        }
        internal static string Hash(string path){string requestHash;if(NativeEngineeringFileHashes.TryHash(path,out requestHash))return requestHash;using(var sha=SHA256.Create())using(var file=File.Open(path,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))return BitConverter.ToString(sha.ComputeHash(file)).Replace("-","").ToLowerInvariant();}
    }

    internal sealed class NativeEngine {
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]internal delegate IntPtr CdeclPointer();
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]internal delegate IntPtr CdeclModule(int id);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]internal delegate IntPtr ThisPointer(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]internal delegate IntPtr ThisPointerPointer(IntPtr self,IntPtr value);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]internal delegate int ThisInt(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]internal delegate void ThisVoid(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)] [return:MarshalAs(UnmanagedType.I1)]internal delegate bool ThisBoolPointer(IntPtr self,IntPtr value);
        internal readonly IntPtr ImageBase;internal readonly string ImageSha256;
        readonly int imageSize,preferredBase;
        readonly Dictionary<string,Dictionary<string,object>> functions=new Dictionary<string,Dictionary<string,object>>();
        readonly Dictionary<string,Dictionary<string,object>> tables=new Dictionary<string,Dictionary<string,object>>();
        readonly HashSet<string> abiFunctionsVerified=new HashSet<string>();
        readonly HashSet<string> abiTablesVerified=new HashSet<string>();
        readonly NativeOpaqueDrawState.LoadedImageRanges loadedImages=new NativeOpaqueDrawState.LoadedImageRanges();
        internal NativeEngine() {
            string executable=Process.GetCurrentProcess().MainModule.FileName;
            ImageBase=Process.GetCurrentProcess().MainModule.BaseAddress;
            var json=new JavaScriptSerializer();
            var profile=json.Deserialize<Dictionary<string,object>>(File.ReadAllText(Path.Combine(NativeOperations.TaskRoot,"static","read-tree-guard-profile.json"),Encoding.UTF8));
            var binary=(Dictionary<string,object>)profile["binary"];
            preferredBase=Number(binary["image_base"]);ImageSha256=NativeMemory.Hash(executable);
            NativeMemory.Require(NativeBinaryIdentity.Observe(Convert.ToString(binary["sha256"]),ImageSha256,"NativeOperations.functional:165:editor"),"Loaded editor differs from the locally derived internal ABI profile; extract its actual structure first.");
            int pe=NativeMemory.I32(ImageBase,0x3C);NativeMemory.Require(NativeMemory.I32(ImageBase,pe)==0x4550,"Invalid editor PE image.");
            imageSize=NativeMemory.I32(ImageBase,pe+24+56);NativeMemory.Require(imageSize>0 && imageSize==Process.GetCurrentProcess().MainModule.ModuleMemorySize,"Invalid editor image size.");
            foreach(object entry in (IEnumerable)profile["functions"]) {
                var item=(Dictionary<string,object>)entry;functions.Add(Convert.ToString(item["name"]),item);
            }
            foreach(object entry in (IEnumerable)profile["vtable_guards"]) {
                var item=(Dictionary<string,object>)entry;tables.Add(Convert.ToString(item["name"]),item);
            }
        }
        internal static int Number(object value) {
            string text=Convert.ToString(value,CultureInfo.InvariantCulture);return text.StartsWith("0x",StringComparison.OrdinalIgnoreCase)?unchecked((int)UInt32.Parse(text.Substring(2),NumberStyles.HexNumber,CultureInfo.InvariantCulture)):Convert.ToInt32(value,CultureInfo.InvariantCulture);
        }
        internal IntPtr Address(int rva){NativeMemory.Require(rva>=0 && rva<imageSize,"RVA is outside editor image.");return NativeMemory.Add(ImageBase,rva);}
        internal int Rva(IntPtr pointer){long value=(long)NativeMemory.U(pointer)-NativeMemory.U(ImageBase);NativeMemory.Require(value>=0 && value<imageSize,"Pointer is outside editor image.");return (int)value;}
        internal IntPtr Function(string name){Dictionary<string,object> item;if(!functions.TryGetValue(name,out item))throw new NativeAbiUnavailableException("Root profile has no requested function: "+name,"static/read-tree-guard-profile.json",name);if(!abiFunctionsVerified.Contains(name)){VerifyFunction(item);abiFunctionsVerified.Add(name);}return Address(Number(item["rva"]));}
        internal T Bind<T>(IntPtr function)where T:class{loadedImages.Check(function,1);return Marshal.GetDelegateForFunctionPointer(function,typeof(T))as T;}
        internal T Call<T>(string name)where T:class{return Bind<T>(Function(name));}
        static byte[] ParseHex(string text){var result=new byte[text.Length/2];for(int i=0;i<result.Length;i++)result[i]=Byte.Parse(text.Substring(i*2,2),NumberStyles.HexNumber);return result;}
        void VerifyFunction(Dictionary<string,object> item) {
            NativeAbiTargetProfiles.CheckFields(item,"function","static/read-tree-guard-profile.json","rva","expected_first_32_bytes","relocatable_dword_offsets_in_first32");
            var expected=ParseHex(Convert.ToString(item["expected_first_32_bytes"]));
            NativeCodeRelocation.RebaseDeltaInPlace(expected,(IEnumerable)item["relocatable_dword_offsets_in_first32"],unchecked((uint)(NativeMemory.U(ImageBase)-(uint)preferredBase)));
            byte[] actual=NativeMemory.Bytes(Address(Number(item["rva"])),expected.Length);
            NativeAbiTargetProfiles.RequireIdentity(BitConverter.ToString(actual)==BitConverter.ToString(expected),"Current bound function bytes changed: "+item["name"],"static/read-tree-guard-profile.json",Convert.ToString(item["name"],CultureInfo.InvariantCulture));
        }
        void VerifyTable(Dictionary<string,object> item) {
            NativeAbiTargetProfiles.CheckEntry(item,"vtable");
            IntPtr table=Address(Number(item["rva"]));
            NativeMemory.Require(NativeMemory.Ptr(table,-4)==Address(Number(item["col_rva"])),"RTTI COL differs: "+item["name"]);
            int i=0;foreach(object slot in (IEnumerable)item["slot_entry_rvas"]){VerifyVirtual(table,i,Address(Number(slot)),"static/read-tree-guard-profile.json",item["name"]+"/"+i);i++;}
        }
        void VerifyTableIdentity(Dictionary<string,object> item) {
            const string profile="static/read-tree-guard-profile.json";string name=Convert.ToString(item["name"],CultureInfo.InvariantCulture);
            NativeAbiTargetProfiles.CheckFields(item,"root vtable identity",profile,"rva","col_rva","offset_to_complete");
            IntPtr table=Address(Number(item["rva"])),col=Address(Number(item["col_rva"]));
            NativeAbiTargetProfiles.RequireLayout(NativeMemory.Ptr(table,-4)==col,"Current root vtable COL differs: "+name,profile,name+"/col_rva");
            NativeAbiTargetProfiles.RequireLayout(NativeMemory.I32(col,0)==0&&NativeMemory.I32(col,4)==Number(item["offset_to_complete"])&&NativeMemory.I32(col,8)==0,"Current root interface this-adjustment differs: "+name,profile,name+"/offset_to_complete");
        }
        internal void RequireTable(IntPtr instance,string name) {
            Dictionary<string,object> item;if(!tables.TryGetValue(name,out item))throw new NativeAbiUnavailableException("Root profile has no requested table: "+name,"static/read-tree-guard-profile.json",name);
            if(!abiTablesVerified.Contains(name)){VerifyTableIdentity(item);abiTablesVerified.Add(name);}
            NativeMemory.Readable(instance,4);NativeAbiTargetProfiles.RequireLayout(NativeMemory.Ptr(instance,0)==Address(Number(tables[name]["rva"])),"Unexpected native object type: "+name,"static/read-tree-guard-profile.json",name);
        }
        internal IntPtr Virtual(IntPtr instance,int slot) {
            NativeMemory.Require(slot>=0,"Invalid IObject virtual slot.");
            IntPtr table=NativeMemory.Ptr(instance,0);loadedImages.Check(table,4);long relative=(long)NativeMemory.U(table)-NativeMemory.U(ImageBase);int tableRva=relative>=0&&relative<imageSize?(int)relative:-1;
            // Core context tables are shared by every feature. Validate only the
            // slot about to be used; an unrelated unresolved tail is not needed.
            const string profile="static/read-tree-guard-profile.json";
            Dictionary<string,object> selected=null;
            foreach(var candidate in tables.Values){
                // A retained reference value is not a candidate current RVA.
                if(!NativeAbiTargetProfiles.ArePathsResolved(candidate,profile,"/rva")||Number(candidate["rva"])!=tableRva)continue;
                if(selected==null)selected=candidate;
                if(abiTablesVerified.Contains(Convert.ToString(candidate["name"],CultureInfo.InvariantCulture))){selected=candidate;break;}
            }
            if(selected!=null){var item=selected;
                string path="/slot_entry_rvas/"+slot.ToString(CultureInfo.InvariantCulture),name=Convert.ToString(item["name"],CultureInfo.InvariantCulture);
                if(!abiTablesVerified.Contains(name)){VerifyTableIdentity(item);abiTablesVerified.Add(name);}
                var slots=item["slot_entry_rvas"] as IList;if(slots==null||slot>=slots.Count)throw new NativeAbiUnavailableException("Current core table has no bound contract for the requested slot: "+name+"/"+slot,profile,name+path);
                NativeAbiTargetProfiles.CheckPaths(item,"root virtual slot",profile,path);
                return VerifyVirtual(table,slot,Address(Number(slots[slot])),profile,name+path);
            }
            return NativeAbiTargetProfiles.ProvenVirtualSlot(table,slot,"native virtual interface");
        }
        internal IntPtr VerifyVirtual(IntPtr table,int referenceSlot,IntPtr method,string profile,string entry){
            loadedImages.Check(method,1);
            return NativeAbiTargetProfiles.RequireVirtualSlot("editor",ImageBase,table,referenceSlot,method,profile,entry);
        }
        internal NativeContext Attach() {return new NativeContext(this);}
        internal Dictionary<string,object> Describe(IntPtr instance) {
            return NativeObjectTraversal.Describe(instance,loadedImages.Relative,delegate(IntPtr value,int slot){return Bind<ThisInt>(Virtual(value,slot))(value);});
        }
        internal List<IntPtr> Children(IntPtr owner) {
            return NativeObjectTraversal.Children(owner,Describe,
                delegate(IntPtr iter,IntPtr value){Call<ThisPointerPointer>("IObjectIter_ctor")(iter,value);},
                delegate(IntPtr value,IntPtr iter){return Bind<ThisBoolPointer>(Virtual(value,17))(value,iter);},
                delegate(IntPtr value,IntPtr iter){return Bind<ThisBoolPointer>(Virtual(value,18))(value,iter);},
                delegate(IntPtr iter){Call<ThisVoid>("IObjectIter_dtor")(iter);},false);
        }
        internal List<object> ReadTree(IntPtr root) {
            var output=new List<object>();var visited=new HashSet<uint>();ReadTreeNode(root,0,"",output,visited);return output;
        }
        void ReadTreeNode(IntPtr node,int depth,string parent,List<object> output,HashSet<uint> visited) {
            NativeMemory.Require(depth<=16 && output.Count<4096,"Native tree exceeds bounded fixture size.");
            if(!visited.Add(NativeMemory.U(node))){output.Add(new Dictionary<string,object>{{"address",NativeMemory.Hex(node)},{"reference",true},{"parent",parent}});return;}
            var description=Describe(node);description["depth"]=depth;description["parent"]=parent;output.Add(description);
            foreach(IntPtr child in Children(node))ReadTreeNode(child,depth+1,NativeMemory.Hex(node),output,visited);
        }
    }
    // BEGIN_NATIVE_PROJECT_WRITE_GATE_0044
    internal static class NativeProjectWriteGate {
        internal const string Policy = "explicit-permit-candidate-legacy-writers-quarantined";
        internal const string InventorySha256 = "08df3a1bd6e3eaeab299d4c34e90de3bd0daccf0f096fd183b64eb8a6973669c";
        static readonly HashSet<string> ReadOnly = new HashSet<string>(StringComparer.Ordinal) {
            "coverage-button-references-inspect",
            "coverage-control-geometry-inspect",
            "coverage-headless-reference-rename-inspect",
            "coverage-label-base-scalars-preflight",
            "coverage-label-base-scalars-read",
            "coverage-fixed-three-metadata-preflight",
            "coverage-fixed-three-metadata-read",
            "coverage-label-base-scalars-cached-preflight",
            "coverage-label-base-scalars-cached-read",
            "coverage-label-property-metadata-preflight",
            "coverage-label-property-metadata-read",
            "coverage-live-label-inspect",
            "coverage-live-page31-flush-inspect",
            "coverage-mainctrl-persistence-inspect",
            "coverage-reference-rename-inspect",
            "coverage-references-view-inspect",
            "coverage-references-view-v2",
            "ext-control-inspect",
            "ext-page-delete-inspect",
            "ext-page-inspect",
            "ext-page-size-inspect",
            "ext-standard-controls-inspect",
            "ext-strategy-creation-inspect",
            "ext-strategy-delete-inspect",
            "ext-strategy-lifecycle-inspect",
            "ext-strategy-registration-inspect",
            "ext-strategy-source-read",
            "ext-trigger-cursor-inspect",
            "native-read-tree",
            "native-read-tree-named",
            "page-owner-inspect",
            "ping",
            "strategy-inspect",
            "strategy-source-diagnose"
        };
        static readonly HashSet<string> ProjectWriters = new HashSet<string>(StringComparer.Ordinal) {
            "coverage-headless-reference-rename-trial",
            "coverage-live-label-trial",
            "coverage-live-page31-flush",
            "coverage-mainctrl-restore",
            "coverage-reference-rename-trial",
            "ext-control-trial",
            "ext-page-create-trial",
            "ext-page-delete-trial",
            "ext-page-size-trial",
            "ext-standard-controls-trial",
            "ext-strategy-create-trial",
            "ext-strategy-delete-trial",
            "ext-strategy-registration-trial",
            "label-set-test",
            "native-save",
            "native-save-root-only",
            "page-copy-test",
            "strategy-flush-test",
            "strategy-replace-test"
        };
        internal static string RejectionReason(string operation) {
            if (operation == "engineering-edit-inspect" || operation == "engineering-edit-batch" || operation == "engineering-project-lifecycle-read" || operation == "engineering-project-close-reopen-original") return null;
            if (operation != null && ReadOnly.Contains(operation)) return null;
            if (operation != null && ProjectWriters.Contains(operation))
                return "Project write/save operation is quarantined pending a complete native preimage permit; no project mutation was entered.";
            if (operation == "coverage-property-key-cache-warmup")
                return "Cache-initialization entry is quarantined; recorded attempts must be audited before any new initialization is planned.";
            if (operation == "label-inspect")
                return "Legacy label-inspect may implicitly enter a native cache getter; use the explicit metadata preflight instead.";
            return "Operation is not in the frozen read-only allowlist; project writes remain quarantined pending a native preimage permit.";
        }
    }
    // END_NATIVE_PROJECT_WRITE_GATE_0044

}
