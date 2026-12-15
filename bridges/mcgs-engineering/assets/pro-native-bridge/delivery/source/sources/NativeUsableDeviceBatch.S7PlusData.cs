using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        internal const string S7PlusPlanKind = "device-s7plus-plan";
        internal const string S7PlusImportKind = "device-s7plus-import";

        internal sealed class S7PlusVariable {
            internal readonly string Name;
            internal readonly int Kind, Id;
            internal readonly IntPtr Pointer;

            internal S7PlusVariable(string name, int kind, int id) {
                Name = name;
                Kind = kind;
                Id = id;
            }

            internal S7PlusVariable(IntPtr pointer)
                : this(NativeUsableEditPermit.ReadCurrentCString(NativeMemory.Add(pointer, 8), 256),
                    NativeMemory.I32(pointer, 0x14), NativeMemory.I32(pointer, 0xA4)) {
                Pointer = pointer;
            }
        }

        // The enclosing action owns the permit. Do not claim, flush or save independently.
        internal sealed class S7PlusData {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            delegate IntPtr CreateScalar(IntPtr service, IntPtr name, int kind);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            delegate void UpdateViews(IntPtr document, IntPtr sender, IntPtr hint, IntPtr data);

            readonly NativeDataEngineering.Api data;
            readonly Api devices;
            readonly List<S7PlusVariable> ordered = new List<S7PlusVariable>();
            internal readonly Dictionary<string, S7PlusVariable> Variables =
                new Dictionary<string, S7PlusVariable>(StringComparer.OrdinalIgnoreCase);
            internal int NextId { get; private set; }
            readonly int initialDeviceDirty;
            readonly byte initialDataDirty;
            int planned, created;
            bool ready, started, finished;
            CreateScalar create;
            V0 refresh;
            VI markData, markDevice;
            UpdateViews updateDeviceViews;

            internal S7PlusData(NativeEngine e, NativeContext c, string project) {
                data = new NativeDataEngineering.Api(e, c, project);
                devices = new Api(e, c);
                NativeMemory.Require(data.Root == devices.Root, "Data and device project roots differ.");
                NextId = NativeMemory.I32(data.DataManager, 0x38);
                initialDeviceDirty = NativeMemory.I32(devices.Document, NativeLayout.Offset("document.modified"));
                initialDataDirty = Marshal.ReadByte(data.DataManager, 0x94);
                NativeMemory.Require(NextId >= 0 && initialDataDirty <= 1, "Invalid native data allocator or dirty state.");
                foreach (IntPtr item in data.DataObjects()) {
                    var row = new S7PlusVariable(item);
                    Variables.Add(row.Name, row);
                    ordered.Add(row);
                }
            }

            // Use the existing CDocument role only. No drawing control or renderer is required.
            UpdateViews BindDeviceViews() {
                string profile = Path.Combine(NativeUsableEditPermit.DirectoryRoot,
                    "page-control-prep", "slider-fill-visual-abi-profile.v4.json");
                var mfc = Map(Load(profile, NativeCurrentTemplateControlOperations.SliderFillVisualProfileSha)["mfc"]);
                NativeLazyFunctionProfile.CheckIdentity(mfc, "body_rva", "iat_rva", "ordinal");
                IntPtr body = NativeMemory.Add(devices.Mfc, Num(mfc["body_rva"]));
                NativeMemory.Require(body != IntPtr.Zero &&
                    GetProcAddressOrdinal(devices.Mfc, new IntPtr(Num(mfc["ordinal"]))) == body &&
                    NativeMemory.Ptr(devices.Engine.Address(Num(mfc["iat_rva"])), 0) == body,
                    "CDocument::UpdateAllViews import, export and module disagree.");
                int matches = 0;
                foreach (object item in (IEnumerable)mfc["functions"]) {
                    var function = Map(item);
                    if (!Object.Equals(function["name"], "CDocumentUpdateAllViews")) continue;
                    NativeLazyFunctionProfile.CheckRow(function, "CDocument::UpdateAllViews");
                    byte[] bytes = Unhex(function["bytes"]);
                    NativeCodeRelocation.RebaseDeltaInPlace(bytes, (IEnumerable)function["reloc_offsets"],
                        unchecked(NativeMemory.U(devices.Mfc) - (uint)Num(mfc["preferred_base"])));
                    NativeMemory.Require(NativeMemory.Add(devices.Mfc, Num(function["rva"])) == body &&
                        Hex(NativeMemory.Bytes(body, bytes.Length)) == Hex(bytes), "CDocument update role differs.");
                    matches++;
                }
                NativeMemory.Require(matches == 1, "CDocument::UpdateAllViews is absent or ambiguous.");
                return (UpdateViews)Marshal.GetDelegateForFunctionPointer(body, typeof(UpdateViews));
            }

            internal void PrepareWrite(int count) {
                RequireClean();
                NativeMemory.Require(!ready && !started && count >= 0 && NextId <= Int32.MaxValue - count,
                    "S7Plus scalar creation count or allocator range differs.");
                foreach (var row in ordered)
                    NativeMemory.Require(row.Id < NextId || row.Id >= NextId + count,
                        "Native data allocator would reuse a retained ID.");
                planned = count;
                markDevice = devices.MarkDocument;
                updateDeviceViews = BindDeviceViews();
                if (count != 0) {
                    data.GuardDataList();
                    create = data.Bind<CreateScalar>("DataCreate");
                    refresh = data.Bind<V0>("DataRefresh");
                    markData = data.Bind<VI>("DataSetDirty");
                    using (var probe = new NativeStrategyProfile.CString(data.Shared, "S7Plus"))
                        NativeMemory.Require(probe.Read() == "S7Plus", "Native CString round trip failed.");
                }
                data.Freeze();
                ready = true;
            }

            void VerifyCatalog() {
                devices.Current();
                var rows = data.DataObjects();
                NativeMemory.Require(rows.Count == ordered.Count && Variables.Count == ordered.Count &&
                    NativeMemory.I32(data.DataManager, 0x38) == NextId, "S7Plus variable count or allocator changed.");
                for (int index = 0; index < rows.Count; index++) {
                    var row = new S7PlusVariable(rows[index]);
                    var expected = ordered[index];
                    NativeMemory.Require(row.Pointer == expected.Pointer && row.Name == expected.Name &&
                        row.Id == expected.Id && row.Kind == expected.Kind,
                        "Native scalar identity, order or type changed at index " + index);
                }
            }

            internal static bool Clean(int root,int device,int data) { return root==0 && device==0 && data==0; }
            void RequireClean() {
                NativeMemory.Require(Clean(NativeMemory.I32(devices.Root,NativeLayout.Offset("document.modified")),
                    NativeMemory.I32(devices.Document,NativeLayout.Offset("document.modified")),
                    Marshal.ReadByte(data.DataManager,0x94)),
                    "Unsaved project, device or data settings prevent S7Plus publication.");
            }

            internal void ValidateBefore() {
                NativeMemory.Require(!started, "S7Plus data operation has already started.");
                if (ready) RequireClean();
                VerifyCatalog();
                NativeMemory.Require(initialDeviceDirty == NativeMemory.I32(devices.Document, NativeLayout.Offset("document.modified")) &&
                    initialDataDirty == Marshal.ReadByte(data.DataManager, 0x94), "Module dirty state changed before import.");
                if (planned != 0) data.GuardDataList();
            }

            internal void BeginWrite() {
                NativeMemory.Require(ready, "S7Plus data write was not prepared.");
                ValidateBefore();
                started = true;
                NativeStrategyProfile.MarkRootDirty(devices.Shared);
                NativeOperationTrace.BeforeMutation("s7plus-device-mark-modified");
                markDevice(NativeMemory.Add(devices.Manager, 0x38), 1);
            }

            // Strict UTF-16LE, 256 code units. BOM and the trailing CString NUL are not counted.
            internal static bool FitsScalarBudget(string name) {
                if (String.IsNullOrWhiteSpace(name) || name.Length > 256) return false;
                try { return new UnicodeEncoding(false, false, true).GetByteCount(name) <= 512; }
                catch (EncoderFallbackException) { return false; }
            }

            internal static void RequireCreateInput(string name, int kind, IDictionary<string,S7PlusVariable> variables) {
                NativePageControlPreparation.Name(name);
                NativeMemory.Require(kind >= 1 && kind <= 3 && S7Plan.ValidScalarName(name) &&
                    !variables.ContainsKey(name), "Invalid or duplicate S7Plus scalar name/type.");
            }

            internal int Create(string name, int kind) {
                NativeMemory.Require(started && !finished && created < planned, "Unexpected S7Plus scalar creation.");
                RequireCreateInput(name, kind, Variables);
                data.Current();
                data.Check("DataCreate");
                NativeMemory.Require(NativeMemory.I32(data.DataManager, 0x38) == NextId, "Native data allocator changed.");
                IntPtr pointer;
                using (var text = new NativeStrategyProfile.CString(data.Shared, name)) {
                    NativeMemory.Require(text.Read() == name, "Native variable name failed its CString round trip.");
                    NativeOperationTrace.BeforeMutation("s7plus-data-create-" + created);
                    pointer = create(data.DataService, text.Storage, kind);
                }
                data.Table(pointer, "CObjData");
                var row = new S7PlusVariable(pointer);
                // Check just the new tail here. A complete independent read follows the refresh.
                IntPtr vector = NativeMemory.Add(data.DataManager, 0x68);
                IntPtr begin = NativeMemory.Ptr(vector, 0);
                IntPtr end = NativeMemory.Ptr(vector, 4);
                NativeMemory.Require(begin != IntPtr.Zero && NativeMemory.U(end) <= NativeMemory.U(NativeMemory.Ptr(vector, 8)) &&
                    (long)NativeMemory.U(end) - NativeMemory.U(begin) == 4L * (ordered.Count + 1) &&
                    NativeMemory.Ptr(end, -4) == pointer && row.Name == name && row.Id == NextId && row.Kind == kind &&
                    NativeMemory.I32(data.DataManager, 0x38) == NextId + 1, "DataCreate failed to append one matching CObjData.");
                Variables.Add(row.Name, row);
                ordered.Add(row);
                NextId++;
                created++;
                return row.Id;
            }

            internal void Finish() {
                NativeMemory.Require(started && !finished && created == planned, "Incomplete S7Plus scalar creation.");
                finished = true;
                data.Current();
                devices.Current();
                if (created != 0) {
                    data.GuardDataList();
                    NativeOperationTrace.BeforeMutation("s7plus-data-mark-modified");
                    markData(data.DataService, 1);
                    NativeOperationTrace.BeforeMutation("s7plus-data-list-refresh");
                    refresh(data.DataService);
                    data.GuardDataList();
                }
                NativeOperationTrace.BeforeMutation("s7plus-device-update-views");
                updateDeviceViews(devices.Document, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
                VerifyCatalog();
                NativeMemory.Require((created == 0 || Marshal.ReadByte(data.DataManager, 0x94) == 1) &&
                    NativeMemory.I32(devices.Document, NativeLayout.Offset("document.modified")) != 0 &&
                    NativeMemory.I32(devices.Root, NativeLayout.Offset("document.compile_valid")) == 0,
                    "Deferred S7Plus update did not retain dirty modules and pending compilation.");
            }
        }
    }
}
