using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace McgsInternalBridge {
    internal static class ProS7Native {
        private const int MaxPayload = 128 * 1024 * 1024;
        private const int MaxChannels = 1000000;
        private const string SymbolPrefix = "AGL_Symbolic_";

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate IntPtr Create();
        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int Destroy(IntPtr value);
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate IntPtr ParserFactory(IntPtr output);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate IntPtr Ptr0(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate IntPtr Ptr1(IntPtr self, IntPtr value);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate int Int0(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate int Int1(IntPtr self, IntPtr value);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate long Size(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate void Release(IntPtr self);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate int Attach(IntPtr self, IntPtr bytes, long length);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate int Import(IntPtr manager, IntPtr parser, IntPtr parserOwner, int mode);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate IntPtr WideAssign(IntPtr self, [MarshalAs(UnmanagedType.LPWStr)] string value);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate IntPtr NarrowAssign(IntPtr self, IntPtr bytes, int length);
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate void NativeDelete(IntPtr pointer);
        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate int ReadDtos(IntPtr context, IntPtr requested, IntPtr output);
        [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
        private delegate void ResizeDtos(IntPtr self, int size, int grow);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate uint LoadCache(IntPtr path, ref IntPtr root);
        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate uint FreeCache(IntPtr root);
        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern uint GetACP();

        internal sealed class Channel {
            internal string Path, Alias, Comment, ProjectKey, Group;
            internal int NativeType, DataType, RwDir, Index;
            internal bool IsArrayElement;
        }

        internal sealed class DetachedResult {
            internal byte[] Cache, InnerBytes;
            internal List<Channel> Channels;
            internal int NativeParserRecords, EmptySkipped;
            internal Dictionary<string, string> RootAliases;
        }

        internal sealed class DetachedController : IDisposable {
            private readonly Destroy destroy;
            private NativeMemory payload;
            internal IntPtr Wrapper { get; private set; }
            internal IntPtr Device { get; private set; }
            internal IntPtr Manager { get; private set; }

            internal DetachedController(ProS7RoleBinding roles) {
                destroy = Bind<Destroy>(roles.UiExport("DestroyDeviceCtrl"));
                Wrapper = Bind<Create>(roles.UiExport("CreateDeviceCtrl"))();
                Check(Wrapper != IntPtr.Zero, "Could not create detached S7Plus controller.");
                try {
                    Check(Pointer(Wrapper, 0) == roles.ControllerVtable, "Unexpected detached S7Plus wrapper.");
                    Device = Pointer(Wrapper, roles.ControllerDeviceOffset);
                    Check(Device != IntPtr.Zero && Pointer(Device, 0) == roles.DeviceVtable,
                        "Unexpected detached S7Plus device.");
                    Manager = Pointer(Device, roles.DeviceTagManagerOffset);
                    Check(Manager != IntPtr.Zero && Pointer(Manager, 0) != IntPtr.Zero,
                        "Detached S7Plus manager is unavailable.");
                } catch {
                    Dispose();
                    throw;
                }
            }

            internal IntPtr OwnPayload(byte[] inner) {
                Check(payload == null, "Detached controller already owns a backing buffer.");
                payload = new NativeMemory(inner.Length);
                Marshal.Copy(inner, 0, payload.Pointer, inner.Length);
                return payload.Pointer;
            }

            public void Dispose() {
                IntPtr wrapper = Wrapper;
                if (wrapper == IntPtr.Zero) return;
                Wrapper = IntPtr.Zero;
                Device = IntPtr.Zero;
                Manager = IntPtr.Zero;
                try { destroy(wrapper); }
                finally { if (payload != null) payload.Dispose(); }
            }
        }

        private sealed class NativeMemory : IDisposable {
            internal readonly IntPtr Pointer;
            internal NativeMemory(int size) {
                var empty = new byte[size];
                Pointer = Marshal.AllocHGlobal(size);
                Marshal.Copy(empty, 0, Pointer, size);
            }
            public void Dispose() { Marshal.FreeHGlobal(Pointer); }
        }

        // Named exports consumed by the verified detached symbol parser.
        // The resolver witnesses each table slot in the currently loaded driver.
        internal static readonly string[] SymbolExports = {
            "GetChildCount", "GetChild", "GetChildByName", "GetName", "GetLocalOffset",
            "GetSystemType", "GetHierarchyType", "GetArrayDimensionCount", "GetArrayDimension",
            "GetMaxStringSize", "GetValueType", "GetTypeState", "GetSegmentType", "GetPermissionType",
            "EscapeString", "GetNodeByPath", "GetIndexSize", "GetIndex", "GetLinearIndex",
            "GetArrayElementCount", "Expand", "Collapse", "GetSystemScope", "GetSystemTypeState",
            "CreateAccess", "CreateAccessByPath", "GetType", "GetAccessBufferSize",
            "GetAccessBufferElementSize", "GetAccessStringSize", "GetAccessBufferElementCount",
            "GetAccessElementSystemType", "GetAccessElementValueType", "GetArrayIndexAsLinearIndex",
            "GetArrayLinearIndexAsIndex", "CreateArrayAccessByLinearIndex", "CreateArrayRangeAccessByLinearIndex",
            "CreateArrayAccessByIndex", "CreateArrayRangeAccessByIndex", "GetProjectEditingCulture",
            "GetProjectReferenceCulture", "GetProjectCultureCount", "GetProjectCulture", "GetComment",
            "GetCommentCultureCount", "GetCommentCulture", "DatablockGetNumber", "DatablockIsSymbolic",
            "DatablockGetType", "GetPath", "GetEscapedPath", "GetAttributeHMIAccessible",
            "GetAttributeHMIVisible", "GetAttributeRemanent", "GetS7PlcTypeName",
            "GetS7PlcFirmware", "GetS7PlcMLFB", "GetS7PlcFamily"
        };

        internal static DetachedResult Build(ProS7RoleBinding roles, byte[] cache, string stageDirectory,
            int mode, ProS7TypeTree baseline = null) {
            Check(roles != null && IntPtr.Size == 4 && mode == 0, "The observed S7Plus detached import requires x86 and mode 0.");
            Check(cache != null && cache.Length >= 10 && cache.Length <= MaxPayload &&
                Encoding.ASCII.GetString(cache, 0, 8) == "AGLINK\0\0", "Invalid detached S7Plus cache header or size.");
            Check(!String.IsNullOrEmpty(stageDirectory) && Path.IsPathRooted(stageDirectory) &&
                Directory.Exists(stageDirectory), "The S7Plus staging directory must already exist.");
            string path = Path.Combine(Path.GetFullPath(stageDirectory), "s7plus-" + Guid.NewGuid().ToString("N") + ".aglink");
            Encoding acp = Encoding.GetEncoding(checked((int)GetACP()), EncoderFallback.ExceptionFallback,
                DecoderFallback.ExceptionFallback);
            byte[] encodedPath = acp.GetBytes(path + "\0");
            Check(acp.GetString(encodedPath) == path + "\0", "S7Plus cache path cannot round trip through the local code page.");
            var load = Bind<LoadCache>(roles.AgLinkExport(SymbolPrefix + "LoadAGLinkSymbolsFromFile"));
            IntPtr freeEntry = roles.AgLinkExport(SymbolPrefix + "FreeHandle");
            var free = Bind<FreeCache>(freeEntry);
            bool ownsFile = false;
            IntPtr root = IntPtr.Zero;
            try {
                using (var file = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                    ownsFile = true;
                    file.Write(cache, 0, cache.Length);
                }
                using (var nativePath = new NativeMemory(encodedPath.Length)) {
                    Marshal.Copy(encodedPath, 0, nativePath.Pointer, encodedPath.Length);
                    uint status = load(nativePath.Pointer, ref root);
                    if (status != 0) throw new ProS7AgLinkException("load detached S7Plus cache", unchecked((int)status));
                }
                Check(root != IntPtr.Zero, "AGLink returned no detached root.");
                var result = new DetachedResult { Cache = cache };
                result.InnerBytes = BuildInner(roles, root, freeEntry, mode, out result.NativeParserRecords);
                var raw = ProS7TypeTree.Read(result.InnerBytes, null);
                var tree = baseline == null ? raw :
                    ProS7TypeTree.Read(result.InnerBytes, baseline.RootAliases).AlignDecoded(baseline,cache);
                List<Channel> original;
                using (var controller = OpenDetached(roles, raw.Inner))
                    original = ReadChannels(roles, controller, raw.Paths);
                result.InnerBytes = tree.Inner;
                result.EmptySkipped = tree.EmptySkipped;
                result.RootAliases = tree.RootAliases;
                if (tree == raw || System.Linq.Enumerable.SequenceEqual(raw.Inner, tree.Inner))
                    result.Channels = original;
                else using (var controller = OpenDetached(roles, tree.Inner))
                    result.Channels = ReadChannels(roles, controller, tree.Paths);
                tree.VerifyChannels(result.Channels, raw, original);
                return result;
            } finally {
                try {
                    if (root != IntPtr.Zero) Status(free(root), "release detached AGLink root");
                } finally {
                    if (ownsFile) File.Delete(path);
                }
            }
        }

        private static byte[] BuildInner(ProS7RoleBinding roles, IntPtr root, IntPtr freeEntry, int mode,
            out int parserRecords) {
            using (var rootSlot = new NativeMemory(4))
            using (var api = new NativeMemory(0x3a0))
            using (var apiShared = new NativeMemory(8))
            using (var pinnedControl = new NativeMemory(12))
            using (var parserShared = new NativeMemory(8)) {
                Marshal.WriteIntPtr(rootSlot.Pointer, root);
                Marshal.WriteIntPtr(api.Pointer, roles.AgLinkBase);
                var tableSlots = new HashSet<int>();
                WriteApi(roles, api.Pointer, tableSlots, "AGL_GetErrorMsg", roles.AgLinkExport("AGL_GetErrorMsg"));
                WriteApi(roles, api.Pointer, tableSlots, "AGL_GetErrorCodeName", roles.AgLinkExport("AGL_GetErrorCodeName"));
                WriteApi(roles, api.Pointer, tableSlots, SymbolPrefix + "FreeHandle", freeEntry);
                foreach (string symbol in SymbolExports) {
                    string name = SymbolPrefix + symbol;
                    WriteApi(roles, api.Pointer, tableSlots, name, roles.AgLinkExport(name));
                }
                Marshal.WriteIntPtr(apiShared.Pointer, api.Pointer);
                Marshal.WriteIntPtr(apiShared.Pointer, 4, pinnedControl.Pointer);
                // The two managed allocations own the table and keep an artificial strong
                // reference throughout parsing. The parser consumes an ordinary C++ weak ref.
                Marshal.WriteInt32(pinnedControl.Pointer, 4, 1);
                Marshal.WriteInt32(pinnedControl.Pointer, 8, 1);
                var release = Bind<Release>(roles.ReleaseParserOwner);
                try {
                    Bind<ParserFactory>(roles.ParserFactory)(parserShared.Pointer);
                    IntPtr parser = Pointer(parserShared.Pointer, 0);
                    IntPtr owner = Pointer(parserShared.Pointer, 4);
                    Check(parser != IntPtr.Zero && owner != IntPtr.Zero && Pointer(parser, 0) == roles.ParserVtable,
                        "Unexpected detached S7Plus parser identity.");
                    Bind<Ptr1>(roles.ParserAttachApi)(parser, apiShared.Pointer);
                    Status(unchecked((uint)Bind<Int1>(roles.ParserParse)(parser, rootSlot.Pointer)), "parse detached S7Plus symbols");
                    IntPtr vector = Bind<Ptr0>(roles.ParserRecords)(parser);
                    Check(vector != IntPtr.Zero, "S7Plus parser record vector is missing.");
                    long size = Pointer(vector, 4).ToInt64() - Pointer(vector, 0).ToInt64();
                    Check(size > 0 && size % roles.ParserRecordBytes == 0 && size / roles.ParserRecordBytes <= MaxChannels,
                        "Unexpected S7Plus parser record bounds.");
                    parserRecords = (int)(size / roles.ParserRecordBytes);

                    using (var controller = new DetachedController(roles)) {
                        var import = Bind<Import>(roles.ManagerImportParser);
                        IntPtr manager = Pointer(controller.Manager, 0);
                        Check(manager != IntPtr.Zero, "Missing detached S7Plus manager.");
                        // The G2 import takes a shared_ptr by value and releases its owner on return.
                        // Move this reference. The finally block releases only a pre-call failure.
                        Marshal.WriteIntPtr(parserShared.Pointer, 0, IntPtr.Zero);
                        Marshal.WriteIntPtr(parserShared.Pointer, 4, IntPtr.Zero);
                        Status(unchecked((uint)import(manager, parser, owner, mode)),
                            "build detached S7Plus tree");
                        return Serialize(roles, controller.Manager);
                    }
                } finally {
                    if (Pointer(parserShared.Pointer, 4) != IntPtr.Zero) release(parserShared.Pointer);
                    Check(Marshal.ReadInt32(pinnedControl.Pointer, 4) == 1 &&
                        Marshal.ReadInt32(pinnedControl.Pointer, 8) == 1, "The detached parser retained its borrowed AGLink API.");
                }
            }
        }

        private static void WriteApi(ProS7RoleBinding roles, IntPtr table, HashSet<int> offsets,
            string name, IntPtr export) {
            int offset = roles.AgLinkApiSlot(name);
            Check(export != IntPtr.Zero && offset >= 8 && offset <= 0x39c && offset % 4 == 0 && offsets.Add(offset),
                "Invalid detached AGLink table slot for " + name);
            Marshal.WriteIntPtr(table, offset, export);
        }

        internal static DetachedController OpenDetached(ProS7RoleBinding roles, byte[] inner) {
            Check(roles != null && IntPtr.Size == 4 && inner != null && inner.Length >= 20 &&
                inner.Length <= MaxPayload, "Invalid detached S7Plus inner buffer.");
            var controller = new DetachedController(roles);
            try {
                IntPtr raw = controller.OwnPayload(inner);
                using (var buffer = new NativeMemory(roles.MemoryBufferBytes)) {
                    Bind<Ptr0>(roles.BufferCreate)(buffer.Pointer);
                    try {
                        Check(Pointer(buffer.Pointer, 0) == roles.BufferVtable, "Unexpected detached S7Plus memory buffer.");
                        Bind<Attach>(roles.BufferAttach)(buffer.Pointer, raw, inner.Length);
                        Status(unchecked((uint)Bind<Int1>(roles.ManagerDeserialize)(controller.Manager, buffer.Pointer)),
                            "read detached S7Plus tree back");
                    } finally {
                        Bind<Release>(roles.BufferDestroy)(buffer.Pointer);
                    }
                }
                Bind<Ptr0>(roles.ManagerGetTree)(controller.Manager);
                IntPtr cache = Pointer(Pointer(controller.Manager, 0), 0x50);
                Check(cache != IntPtr.Zero && Pointer(cache, 8) != IntPtr.Zero,
                    "S7Plus detached tree did not materialize.");
                return controller;
            } catch {
                controller.Dispose();
                throw;
            }
        }

        private static byte[] Serialize(ProS7RoleBinding roles, IntPtr manager) {
            using (var buffer = new NativeMemory(roles.MemoryBufferBytes)) {
                Bind<Ptr0>(roles.BufferCreate)(buffer.Pointer);
                try {
                    Check(Pointer(buffer.Pointer, 0) == roles.BufferVtable, "Unexpected detached S7Plus memory buffer.");
                    Status(unchecked((uint)Bind<Int1>(roles.ManagerSerialize)(manager, buffer.Pointer)), "serialize detached S7Plus tree");
                    long size = Bind<Size>(Slot(roles, buffer.Pointer, 0))(buffer.Pointer);
                    IntPtr data = Bind<Ptr0>(Slot(roles, buffer.Pointer, 0x20))(buffer.Pointer);
                    Check(size >= 20 && size <= MaxPayload && data != IntPtr.Zero, "Invalid detached S7Plus inner size.");
                    byte[] value = new byte[(int)size];
                    Marshal.Copy(data, value, 0, value.Length);
                    return value;
                } finally {
                    Bind<Release>(roles.BufferDestroy)(buffer.Pointer);
                }
            }
        }

        internal static List<Channel> ReadChannels(ProS7RoleBinding roles, DetachedController controller,
            List<string> paths) {
            Encoding acp = Encoding.GetEncoding(checked((int)GetACP()), EncoderFallback.ExceptionFallback,
                DecoderFallback.ExceptionFallback);
            var addSelected = Bind<Int1>(roles.AddSelectedPath);
            var constructName = Bind<Ptr0>(roles.MfcCStringConstruct);
            var assignName = Bind<WideAssign>(roles.MfcCStringAssign);
            var destroyName = Bind<Release>(roles.MfcCStringDestroy);
            var addNarrow = Bind<NarrowAssign>(roles.NarrowStringAssign);
            var deleteNarrow = Bind<NativeDelete>(roles.NativeDelete);
            var describe = Bind<Ptr1>(Slot(roles, controller.Wrapper, 0x5c));
            var metadata = new Dictionary<string, Channel>(StringComparer.Ordinal);

            using (var input = new NativeMemory(4)) {
                constructName(input.Pointer);
                try {
                    foreach (string path in paths) {
                        assignName(input.Pointer, path);
                        Check((addSelected(controller.Device, input.Pointer) & 0xff) == 1,
                            "S7Plus native selection rejected path: " + path);
                        var leaf = ReadMetadata(roles, controller.Wrapper, path, acp,
                            describe, addNarrow, deleteNarrow);
                        leaf.Index = metadata.Count; // Pro stores the full scalar DFS ordinal, before filtering.
                        metadata.Add(path, leaf);
                    }
                } finally { destroyName(input.Pointer); }
            }

            using (var callContext = new NativeMemory(0x24))
            using (var requested = new NativeMemory(0x20))
            using (var output = new NativeMemory(0x20)) {
                Marshal.WriteIntPtr(callContext.Pointer, 0x10, controller.Wrapper);
                var release = Bind<ResizeDtos>(roles.FreeSelectedChannelInfos);
                try {
                    int count = Bind<ReadDtos>(roles.GetSelectedChannelInfos)(
                        callContext.Pointer, requested.Pointer, output.Pointer);
                    IntPtr first = Pointer(output.Pointer, 4);
                    Check(count == paths.Count && Marshal.ReadInt32(output.Pointer, 8) == count && first != IntPtr.Zero,
                        "Native S7Plus selected DTO count differs from the detached scalar tree.");
                    var result = new List<Channel>(count);
                    var aliases = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    for (int i = 0; i < count; i++) {
                        IntPtr row = IntPtr.Add(first, checked(i * 0x58));
                        string path = WideText(row, 0x14), fullPath = WideText(row, 0x24);
                        Channel item;
                        Check(Marshal.ReadInt32(row, 4) == i && path == fullPath && metadata.TryGetValue(path, out item),
                            "Native S7Plus selected DTO order or path disagrees with the symbol tree.");
                        item = metadata[path];
                        metadata.Remove(path);
                        item.Alias = WideText(row, 0x28);
                        item.NativeType = Marshal.ReadInt32(row, 0x20);
                        item.DataType = Marshal.ReadInt32(row, 0x18);
                        item.RwDir = Marshal.ReadInt32(row, 0x1c);
                        Check(item.Alias.Length > 0 && aliases.Add(item.Alias) && item.Comment == WideText(row, 0x2c) &&
                            item.DataType == 1 &&
                            Marshal.ReadInt32(row, 8) == 0 && Marshal.ReadInt32(row, 0x0c) == -1 &&
                            Marshal.ReadInt32(row, 0x10) == -1,
                            "Native S7Plus selected DTO metadata differs for " + path);
                        result.Add(item);
                    }
                    Check(metadata.Count == 0, "S7Plus selected DTOs omitted scalar paths.");
                    return result;
                } finally { release(output.Pointer, 0, -1); }
            }
        }

        private static Channel ReadMetadata(ProS7RoleBinding roles, IntPtr wrapper, string path, Encoding acp,
            Ptr1 describe, NarrowAssign assign, NativeDelete delete) {
            byte[] bytes = acp.GetBytes(path + "\0");
            Check(acp.GetString(bytes) == path + "\0", "S7Plus path cannot round trip through the local code page: " + path);
            using (var input = new NativeMemory(24))
            using (var raw = new NativeMemory(bytes.Length)) {
                Marshal.WriteInt32(input.Pointer, 20, 15);
                Marshal.Copy(bytes, 0, raw.Pointer, bytes.Length);
                try {
                    assign(input.Pointer, raw.Pointer, bytes.Length - 1);
                    IntPtr outer = describe(wrapper, input.Pointer);
                    Check(outer != IntPtr.Zero, "S7Plus GetTagInfo returned no metadata: " + path);
                    IntPtr meta = Bind<Ptr0>(Slot(roles, outer, 0))(outer);
                    Check(meta != IntPtr.Zero, "S7Plus GetTagInfo returned no base metadata: " + path);
                    int flag = Bind<Int0>(Slot(roles, meta, 0x14))(meta) & 0xff;
                    Check(flag <= 1, "Unknown S7Plus array flag: " + path);
                    using (var comment = new NativeMemory(24)) {
                        try {
                            Bind<Ptr1>(Slot(roles, meta, 4))(meta, comment.Pointer);
                            return new Channel { Path = path, Comment = ReadNarrowString(comment.Pointer, acp),
                                IsArrayElement = flag == 1 };
                        } finally { ReleaseNarrowString(comment.Pointer, delete); }
                    }
                } finally { ReleaseNarrowString(input.Pointer, delete); }
            }
        }

        private static string ReadNarrowString(IntPtr value, Encoding encoding) {
            int capacity = Marshal.ReadInt32(value, 20), length = Marshal.ReadInt32(value, 16);
            Check(capacity >= 15 && capacity < 4 * 1024 * 1024 && length >= 0 && length <= capacity,
                "Invalid native S7Plus metadata string.");
            byte[] bytes = new byte[length];
            if (length > 0) Marshal.Copy(capacity >= 16 ? Pointer(value, 0) : value, bytes, 0, length);
            return encoding.GetString(bytes);
        }

        private static void ReleaseNarrowString(IntPtr value, NativeDelete delete) {
            if (Marshal.ReadInt32(value, 20) >= 16 && Pointer(value, 0) != IntPtr.Zero)
                delete(Pointer(value, 0));
        }

        private static string WideText(IntPtr value, int offset) {
            IntPtr pointer = Pointer(value, offset);
            Check(pointer != IntPtr.Zero, "Missing native S7Plus DTO string.");
            int length = Marshal.ReadInt32(pointer, -12);
            Check(length >= 0 && length <= 1024 * 1024, "Invalid native S7Plus DTO string length.");
            return Marshal.PtrToStringUni(pointer, length);
        }

        private static IntPtr Pointer(IntPtr owner, int offset) { return Marshal.ReadIntPtr(owner, offset); }

        private static IntPtr Slot(ProS7RoleBinding roles, IntPtr self, int offset) {
            IntPtr table = Pointer(self, 0);
            int slot = checked((int)(table.ToInt64() - roles.UiBase.ToInt64()) + offset);
            IntPtr entry = Pointer(roles.UiRva(slot, false), 0);
            return roles.UiRva(checked((int)(entry.ToInt64() - roles.UiBase.ToInt64())), true);
        }

        private static T Bind<T>(IntPtr entry) where T : class {
            Check(entry != IntPtr.Zero, "Missing detached S7Plus native role.");
            return (T)(object)Marshal.GetDelegateForFunctionPointer(entry, typeof(T));
        }

        private static void Status(uint code, string operation) {
            Check(code == 0, operation + " failed with 0x" + code.ToString("X8", CultureInfo.InvariantCulture));
        }

        private static void Check(bool ok, string detail) {
            if (!ok) throw new InvalidDataException(detail);
        }
    }
}
namespace McgsInternalBridge {
    internal sealed class ProS7TypeTree {
        private const int MaxNodes = 1000000;
        private static readonly Encoding Utf8 = new UTF8Encoding(false, true);

        private sealed class Entry {
            internal uint Id;
            internal int Offset, Length;
        }
        private sealed class Member {
            internal string Name, Type;
            internal uint Auxiliary;
            internal int NameStart, NameEnd, End;
        }
        private sealed class Axis {
            internal int First, Last;
        }
        private sealed class Definition {
            internal byte Kind;
            internal uint Code, Size, Access;
            internal string Name, Element, Signature, Layout;
            internal int Start, End;
            internal List<Member> Members;
            internal List<Axis> Dimensions;
        }

        internal byte[] Inner;
        internal string Cpu;
        private byte[] typeBytes;
        private sealed class Scalar {
            internal string ProjectKey, Group, Container, Signature, Ancestors;
            internal bool DirectTableMember;
        }
        private readonly Dictionary<string,Scalar> scalars = new Dictionary<string,Scalar>(StringComparer.Ordinal);
        private readonly List<Member> chain = new List<Member>();
        internal int EmptySkipped;
        internal readonly List<string> Paths = new List<string>();
        internal readonly Dictionary<string, string> RootAliases = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        private readonly Dictionary<string, Definition> definitions = new Dictionary<string, Definition>(StringComparer.Ordinal);
        private readonly HashSet<string> pathsSeen = new HashSet<string>(StringComparer.Ordinal);
        private int nodes;

        internal static ProS7TypeTree Read(byte[] inner, IDictionary<string, string> aliases,
            byte[] projected = null) {
            var result = new ProS7TypeTree();
            using (var source = new MemoryStream(inner, false))
            using (var reader = new BinaryReader(source)) {
                Check(source.Length >= 20 && reader.ReadUInt32() == 40000 &&
                    reader.ReadUInt32() == source.Length, "Invalid S7Plus inner TLV header.");
                uint reserved = reader.ReadUInt32();
                int entries = Count(reader, 12);
                int directory = checked((int)reader.ReadUInt32());
                Check(directory >= 20 && directory + entries * 12L == source.Length, "Invalid S7Plus TLV directory.");
                source.Position = directory;
                var slots = new List<Entry>(entries);
                var ids = new HashSet<uint>();
                int nextOffset = 20;
                byte[] newType = null;
                int originalTypeSize = 0;
                for (int i = 0; i < entries; i++) {
                    var entry = new Entry { Id = reader.ReadUInt32(),
                        Offset = checked((int)reader.ReadUInt32()), Length = checked((int)reader.ReadUInt32()) };
                    Check(ids.Add(entry.Id) && entry.Offset == nextOffset &&
                        entry.Offset + (long)entry.Length <= directory, "Overlapping S7Plus inner TLV payloads.");
                    nextOffset += entry.Length;
                    slots.Add(entry);
                    if (entry.Id == 3) {
                        byte[] bytes = new byte[entry.Length];
                        Buffer.BlockCopy(inner, entry.Offset, bytes, 0, bytes.Length);
                        newType = result.ReadTypes(projected ?? bytes, aliases);
                        result.typeBytes = newType;
                        originalTypeSize = bytes.Length;
                    }
                }
                Check(newType != null && nextOffset == directory, "Missing or incomplete S7Plus type tree.");
                int newDirectory = checked(directory + newType.Length - originalTypeSize);
                using (var output = new MemoryStream())
                using (var writer = new BinaryWriter(output)) {
                    writer.Write(40000u);
                    writer.Write(checked(newDirectory + slots.Count * 12));
                    writer.Write(reserved);
                    writer.Write(slots.Count);
                    writer.Write(newDirectory);
                    foreach (Entry entry in slots) {
                        if (entry.Id == 3) writer.Write(newType);
                        else writer.Write(inner, entry.Offset, entry.Length);
                    }
                    int offset = 20;
                    foreach (Entry entry in slots) {
                        int size = entry.Id == 3 ? newType.Length : entry.Length;
                        writer.Write(entry.Id);
                        writer.Write(offset);
                        writer.Write(size);
                        offset += size;
                    }
                    result.Inner = output.ToArray();
                    return result;
                }
            }
        }

        private byte[] ReadTypes(byte[] bytes, IDictionary<string, string> aliases) {
            using (var stream = new MemoryStream(bytes, false))
            using (var reader = new BinaryReader(stream)) {
                string name = Text(reader);
                int count = Count(reader, 21);
                for (int i = 0; i < count; i++) {
                    byte kind = reader.ReadByte();
                    uint code = reader.ReadUInt32();
                    var item = new Definition { Kind = kind, Code = code, Name = Text(reader) };
                    Text(reader);
                    item.Size = reader.ReadUInt32();
                    item.Access = reader.ReadUInt32();
                    item.Layout = "/" + kind + ":" + code + ":" + item.Size + ":" + item.Access;
                    item.Signature = item.Name + "\0" + code + "/" + item.Size + "/" + item.Access;
                    if (kind == 1 && code == 19) {
                        item.Element = Text(reader);
                        int rank = Count(reader, 8);
                        Check(rank > 0 && rank <= 32, "Invalid S7Plus array rank.");
                        item.Dimensions = new List<Axis>(rank);
                        for (int dimension = 0; dimension < rank; dimension++) {
                            var axis = new Axis { First = reader.ReadInt32(), Last = reader.ReadInt32() };
                            Check(axis.First <= axis.Last, "Invalid S7Plus array dimension.");
                            item.Dimensions.Add(axis);
                        }
                    } else if (kind == 2 && code == 20) {
                        item.Start = (int)stream.Position;
                        int members = Count(reader, 16);
                        item.Members = new List<Member>(members);
                        var distinct = new HashSet<string>(StringComparer.Ordinal);
                        for (int index = 0; index < members; index++) {
                            var row = new Member { NameStart = (int)stream.Position, Name = Text(reader) };
                            Check(row.Name.Length > 0 && distinct.Add(StuS7PlusCaseFold.Fold(row.Name)),
                                "Ambiguous Pro DB or table: " + row.Name);
                            row.NameEnd = (int)stream.Position;
                            row.Type = Text(reader);
                            Text(reader);
                            row.Auxiliary = reader.ReadUInt32();
                            row.End = (int)stream.Position;
                            item.Members.Add(row);
                        }
                        item.End = (int)stream.Position;
                    } else Check(kind == 0, "Unknown S7Plus type kind.");
                    Check(item.Name.Length > 0 && !definitions.ContainsKey(item.Name), "Duplicate or empty S7Plus type name.");
                    definitions.Add(item.Name, item);
                }
                Check(stream.Position == stream.Length && name == "MCGS_ROOT" && definitions.ContainsKey(name),
                    "Invalid S7Plus root type.");
                Definition root = definitions[name];
                Check(root.Kind == 2 && root.Members.Count > 0, "S7Plus tree has no PLC root.");
            var names = new HashSet<string>(StringComparer.Ordinal);
            var projects = new HashSet<string>(StringComparer.Ordinal);
            var saved = new Dictionary<string,string>(StringComparer.Ordinal);
            if (aliases != null)
                foreach (var pair in aliases) saved.Add(StuS7PlusCaseFold.Fold(pair.Key),pair.Value);
                using (var rewritten = new MemoryStream())
                using (var writer = new BinaryWriter(rewritten)) {
                    int at = 0;
                    foreach (Member project in root.Members) {
                        Check(!String.IsNullOrWhiteSpace(project.Type) && !HasControl(project.Type)
                            && definitions.ContainsKey(project.Type) && definitions[project.Type].Kind == 2,
                            "Unresolved S7Plus PLC root type.");
                        string alias;
                        string key = StuS7PlusCaseFold.Fold(project.Type);
                        Check(projects.Add(key), "Ambiguous S7Plus PLC root type.");
                        if (!saved.TryGetValue(key, out alias)) alias = project.Name;
                        Check(!String.IsNullOrWhiteSpace(alias) && !HasControl(alias) && names.Add(StuS7PlusCaseFold.Fold(alias)),
                            "Invalid or ambiguous S7Plus PLC display alias.");
                        RootAliases.Add(project.Type, alias);
                        if (Cpu == null) Cpu = project.Type;
                        if (project.Name == alias) continue;
                        writer.Write(bytes, at, project.NameStart - at);
                        byte[] encodedName = Utf8.GetBytes(alias);
                        writer.Write(encodedName.Length);
                        writer.Write(encodedName);
                        at = project.NameEnd;
                        project.Name = alias;
                    }
                    Walk(name, "", new HashSet<string>(StringComparer.Ordinal), 0, "", "");
                    if (at == 0) return bytes;
                    writer.Write(bytes, at, bytes.Length - at);
                    return rewritten.ToArray();
                }
            }
        }

        private static bool HasControl(string value) {
            foreach (char ch in value) if (Char.IsControl(ch)) return true;
            return false;
        }

        internal readonly HashSet<string> Bound = new HashSet<string>(StringComparer.Ordinal);

        private Member Group(string cpu, string name) {
            foreach (Member row in definitions[cpu].Members)
                if (StuS7PlusCaseFold.Fold(row.Name) == name) return row;
            return null;
        }

        private Definition Section(string cpu, string group) {
            var row = Group(cpu,group);
            return row == null || row.Type.Length == 0 ? null : definitions[row.Type];
        }

        // G2 uses the same record kind for folders, DBs and structures. Prove a
        // complete relocation of the two declaration graphs before moving a DB.
        // A separate, inverse representation occurs in a pruned saved cache:
        // a declared UDT is materialized at its exact instance path instead.
        private sealed class LayoutProof {
            private readonly ProS7TypeTree prior, source;
            private readonly Dictionary<string,int> uses = new Dictionary<string,int>(StringComparer.Ordinal);
            private readonly Dictionary<string,string> relocated = new Dictionary<string,string>(StringComparer.Ordinal);
            private readonly HashSet<string> movedUdts = new HashSet<string>(StringComparer.Ordinal);
            private readonly Dictionary<Tuple<string,string>,bool> links = new Dictionary<Tuple<string,string>,bool>();
            private readonly HashSet<string> declared = new HashSet<string>(StringComparer.Ordinal);
            private readonly HashSet<string> instances = new HashSet<string>(StringComparer.Ordinal);

            internal LayoutProof(ProS7TypeTree prior, ProS7TypeTree source) {
                this.prior = prior;
                this.source = source;
                foreach (var def in source.definitions.Values) {
                    if (def.Element != null) Use(def.Element);
                    if (def.Members != null) foreach (var row in def.Members) Use(row.Type);
                }
            }

            private void Use(string name) {
                int count;
                uses.TryGetValue(name,out count);
                uses[name] = count + 1;
            }

            private void Collect(Definition node) {
                // Follow declaration edges only. A UDT field can also refer to
                // an unrelated DB type; reachability does not declare that type.
                foreach (var row in node.Members) {
                    if (row.Type != node.Name + "." + row.Name) continue;
                    var child = prior.definitions[row.Type];
                    if (child.Kind == 2 && declared.Add(row.Type)) Collect(child);
                }
            }

            internal void RequireCompact(string cpu, string db) {
                var old = prior.Section(cpu,"blocks");
                var next = source.Section(cpu,"blocks");
                var udts = prior.Section(cpu,"udts");
                var remaining = source.Section(cpu,"udts");
                Check(old != null && old.Kind == 2 && next != null && next.Kind == 2 &&
                      udts != null && udts.Kind == 2 && udts.Name == cpu + "." + prior.Group(cpu,"udts").Name &&
                      (remaining == null ||
                      (remaining.Kind == 2 && remaining.Members.Count == 0)), "Not a compact Pro G2 tree.");
                var a = old.Members.Find(m => m.Name == db);
                var b = next.Members.Find(m => m.Name == db);
                Check(a != null && b != null && a.Type == b.Type && a.Auxiliary == b.Auxiliary &&
                      a.Type == old.Name + "." + db && old.Name == next.Name, "Compact Pro DB identity changed.");
                Collect(udts);
                Compare(a.Type,b.Type,a.Type);
                Check(instances.Count > 0, "No inlined Pro UDT in bound DB.");
            }

            private void RequireFolder(Definition parent, Member edge) {
                var folder = source.definitions[edge.Type];
                Check(folder.Kind == 2 && folder.Code == 20 && folder.Layout == parent.Layout &&
                      edge.Auxiliary == 0 && uses[edge.Type] == 1, "Invalid or shared Pro folder: " + edge.Name);
            }

            private void MapBranch(Definition node, Dictionary<string,Member> wanted,
                                   HashSet<string> folded, bool udts) {
                foreach (var row in node.Members) {
                    if (row.Type.Length == 0) continue;
                    var child = source.definitions[row.Type];
                    Check(child.Kind == 2 && row.Type == node.Name + "." + row.Name &&
                          (udts || uses[row.Type] == 1), "Invalid or shared Pro namespace entry: " + row.Name);
                    Member saved;
                    if (wanted.TryGetValue(row.Name,out saved)) {
                        Check(saved.Auxiliary == row.Auxiliary && !relocated.ContainsKey(saved.Type),
                              "Ambiguous Pro DB or UDT: " + row.Name);
                        relocated.Add(saved.Type,row.Type);
                        if (udts && saved.Type != row.Type) movedUdts.Add(saved.Type);
                    } else {
                        Check(!folded.Contains(StuS7PlusCaseFold.Fold(row.Name)),
                              "Ambiguous Pro namespace folder: " + row.Name);
                        RequireFolder(node,row);
                        MapBranch(child,wanted,folded,udts);
                    }
                }
            }

            internal void RequireNamespace(string cpu) {
                foreach (var group in new[]{"blocks","udts"}) {
                    var old = prior.Section(cpu,group);
                    var next = source.Section(cpu,group);
                    Check(old != null && next != null && old.Kind == 2 && next.Kind == 2 &&
                          old.Members.Count != 0 && old.Name == next.Name && old.Layout == next.Layout &&
                          uses[next.Name] == 1 &&
                          old.Name == cpu + "." + prior.Group(cpu,group).Name,
                          "Missing independent Pro DB and UDT namespaces.");
                    var wanted = new Dictionary<string,Member>(StringComparer.Ordinal);
                    var folded = new HashSet<string>(StringComparer.Ordinal);
                    foreach (var row in old.Members) {
                        Check(row.Type == old.Name + "." + row.Name, "Not a flat Pro declaration: " + row.Name);
                        wanted.Add(row.Name,row);
                        folded.Add(StuS7PlusCaseFold.Fold(row.Name));
                    }
                    MapBranch(next,wanted,folded,group == "udts");
                    foreach (var row in old.Members)
                        Check(relocated.ContainsKey(row.Type), "Missing Pro declaration: " + row.Name);
                }
                Check(movedUdts.Count > 0 && new HashSet<string>(relocated.Values,StringComparer.Ordinal).Count ==
                      relocated.Count, "No bijective Pro DB and UDT relocation.");
                foreach (var pair in relocated) Compare(pair.Key,pair.Value,null);
            }

            internal string MovedType(string name) {
                string target;
                Check(relocated.TryGetValue(name,out target) && Compare(name,target,null),
                      "Missing relocated UDT reference in Pro DB: " + name);
                return target;
            }

            private string RelocatedType(string name) {
                string target;
                if (relocated.TryGetValue(name,out target)) return target;
                string match = null;
                foreach (var pair in relocated) {
                    if (!name.StartsWith(pair.Key + ".",StringComparison.Ordinal)) continue;
                    Check(match == null, "Ambiguous Pro declaration prefix: " + name);
                    match = pair.Value + name.Substring(pair.Key.Length);
                }
                return match ?? name;
            }

            // A non-null location means compact comparison. Only full catalog
            // comparisons can be memoized: compact identities depend on the path.
            private bool Compare(string left, string right, string location) {
                if (left.Length == 0 || right.Length == 0) {
                    Check(left == right, "Pro placeholder changed.");
                    return false;
                }
                var key = Tuple.Create(left,right);
                bool linked;
                if (location == null && links.TryGetValue(key,out linked)) return linked;
                var a = prior.definitions[left];
                var b = source.definitions[right];
                Check(a.Kind == b.Kind && a.Code == b.Code && a.Size == b.Size && a.Access == b.Access,
                      "Pro type or access changed: " + left);
                if (a.Kind == 0) {
                    Check(left == right, "Pro scalar reference changed: " + left);
                    return false;
                }
                if (a.Kind == 1) {
                    Check(a.Dimensions.Count == b.Dimensions.Count &&
                          left.EndsWith(a.Element,StringComparison.Ordinal) &&
                          right == left.Substring(0,left.Length-a.Element.Length) + b.Element,
                          "Pro array type changed: " + left);
                    for (int i = 0; i < a.Dimensions.Count; ++i) {
                        var axis = a.Dimensions[i];
                        Check(axis.First == b.Dimensions[i].First && axis.Last == b.Dimensions[i].Last,
                              "Pro array bounds changed: " + left);
                        if (location != null) location += "[" + axis.First.ToString(CultureInfo.InvariantCulture) + "]";
                    }
                    return Compare(a.Element,b.Element,location);
                }
                if (location == null)
                    Check(RelocatedType(left) == right, "Pro type relocation mismatch: " + left);
                else if (left != right)
                    Check(declared.Contains(left) && right == location && instances.Add(right),
                          "Unproven compact Pro UDT reference: " + left);
                Check(a.Members.Count == b.Members.Count, "Pro member count changed: " + left);
                linked = movedUdts.Contains(left);
                for (int i = 0; i < a.Members.Count; i++) {
                    var x = a.Members[i];
                    var y = b.Members[i];
                    Check(x.Name == y.Name && x.Auxiliary == y.Auxiliary, "Pro member changed: " + x.Name);
                    linked |= Compare(x.Type,y.Type,location == null ? null : location + "." + x.Name);
                }
                if (location == null) links.Add(key,linked);
                return linked;
            }

            internal Lift Locate(Definition top, Member saved, string target) {
                var move = new Lift { Top = top };
                var node = top;
                while (true) {
                    Member step = null;
                    foreach (var row in node.Members) {
                        if (row.Type.Length == 0) continue;
                        Check(source.definitions[row.Type].Kind == 2, "Not a Pro DB folder: " + node.Name);
                        if (row.Type != target && !target.StartsWith(row.Type + ".",StringComparison.Ordinal)) continue;
                        Check(step == null && uses[row.Type] == 1 && row.Type == node.Name + "." + row.Name,
                              "Ambiguous or shared Pro DB folder: " + row.Name);
                        step = row;
                    }
                    Check(step != null, "Missing original Pro DB: " + target);
                    if (node == top) move.First = step.Name;
                    move.Prefix = AppendMember(move.Prefix,step);
                    if (step.Type == target) {
                        Check(node != top && step.Name == saved.Name && step.Auxiliary == saved.Auxiliary,
                              "Pro DB path changed: " + target);
                        move.Parent = node;
                        move.Entry = step;
                        return move;
                    }
                    RequireFolder(node,step);
                    node = source.definitions[step.Type];
                }
            }
        }

        private sealed class Lift {
            internal string First, Prefix = "";
            internal Definition Parent, Top;
            internal Member Entry;
        }
        private readonly Dictionary<string,Lift> lifts = new Dictionary<string,Lift>(StringComparer.Ordinal);
        internal string SavedCacheSha256;

        private static string AppendMember(string shape, Member member) {
            return shape.Length == 0 ? "\0C" + member.Type : shape + "\0M" + member.Name + "\0" + member.Type;
        }

        private void RestoreBlocks(ProS7TypeTree prior, string cpu, HashSet<Definition> edited,
                                   Dictionary<string,Lift> moves, HashSet<string> verified) {
            var top = Section(cpu,"blocks");
            var old = prior.Section(cpu,"blocks");
            if (old == null || top == null || old.Kind != 2 || top.Kind != 2) return;
            var bound = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var tag in prior.Bound) {
                var leaf = prior.scalars[tag];
                if (leaf.ProjectKey == cpu && leaf.Group == "blocks" && leaf.Container != null)
                    bound.Add(leaf.Container);
            }
            LayoutProof proof = null;
            bool mapped = false;
            foreach (var db in bound) {
                if (top.Members.Exists(m => m.Name == db)) continue;
                var saved = old.Members.Find(m => m.Name == db);
                Check(saved != null && top.Name == old.Name, "Pro DB namespace changed: " + db);
                if (proof == null) proof = new LayoutProof(prior,this);
                string target = saved.Type;
                string key = cpu + "\0" + db;
                if (target == old.Name + "." + db) {
                    if (!mapped) {
                        proof.RequireNamespace(cpu);
                        mapped = true;
                    }
                    target = proof.MovedType(target);
                    verified.Add(key);
                } else {
                    // Previously projected member: its fully qualified type
                    // still records the original folders. Keep strict signatures.
                    Check(target.StartsWith(old.Name + ".",StringComparison.Ordinal) &&
                          target.EndsWith("." + db,StringComparison.Ordinal), "Missing original Pro DB path.");
                }
                var move = proof.Locate(top,saved,target);
                moves.Add(key,move);
                edited.Add(move.Parent);
                edited.Add(top);
            }
        }

        private string Identity(Scalar leaf) {
            string container = leaf.Container;
            string signature = leaf.Signature;
            Lift moved;
            if (leaf.Group == "blocks" && lifts.TryGetValue(leaf.ProjectKey + "\0" + container,out moved)) {
                // Reconstruct the *original* typed edges for native DTO checks,
                // including unbound leaves. Display paths and ordinals can change.
                string direct = AppendMember("",moved.Entry);
                Check(signature.StartsWith(direct + "\0",StringComparison.Ordinal), "Pro DB type lost in projection.");
                signature = moved.Prefix + signature.Substring(direct.Length);
                container = moved.First;
            }
            if (leaf.Group == "tags" && container != null) {
                var group = Group(leaf.ProjectKey,leaf.Group);
                Check(group != null && definitions[group.Type].Kind == 2, "Invalid Pro tag group.");
                if (definitions[group.Type].Members.Count == 1) container = null;
            }
            return leaf.ProjectKey + "\0" + leaf.Group + "\0" + container + "\0" + signature;
        }

        // Both detached reads are indexed by member and array identities. Neither
        // the projected display path nor a DFS ordinal proves the original owner.
        internal void VerifyChannels(IList<ProS7Native.Channel> rows, ProS7TypeTree raw,
                                     IList<ProS7Native.Channel> original) {
            Check(original.Count == raw.Paths.Count && rows.Count == Paths.Count &&
                  rows.Count == original.Count, "Incomplete Pro G2 channel readback.");
            var byIdentity = new Dictionary<string,ProS7Native.Channel>(StringComparer.Ordinal);
            foreach (var item in original) {
                Check(item.Index >= 0 && item.Index < raw.Paths.Count && raw.Paths[item.Index] == item.Path,
                      "Invalid original Pro G2 scalar index.");
                byIdentity.Add(raw.Identity(raw.scalars[item.Path]), item);
            }
            foreach (var item in rows) {
                Check(item.Index >= 0 && item.Index < Paths.Count && Paths[item.Index] == item.Path,
                      "Invalid projected Pro G2 scalar index.");
                var leaf = scalars[item.Path];
                var key = Identity(leaf);
                ProS7Native.Channel prior;
                Check(byIdentity.TryGetValue(key,out prior) && prior.NativeType == item.NativeType &&
                      prior.DataType == item.DataType && prior.RwDir == item.RwDir &&
                      prior.IsArrayElement == item.IsArrayElement,
                      "Pro projection changed native identity or type: " + item.Path);
                byIdentity.Remove(key);
                item.ProjectKey = leaf.ProjectKey;
                item.Group = leaf.Group;
            }
            Check(byIdentity.Count == 0, "Pro projection dropped original channels.");
        }

        internal ProS7TypeTree AlignTo(ProS7TypeTree prior) {
            return Align(prior,false,false);
        }

        // Called immediately after BuildInner decoded these exact bytes. Do not
        // infer compact equivalence for a replacement supplied by another cache.
        internal ProS7TypeTree AlignDecoded(ProS7TypeTree prior, byte[] cache) {
            Check(cache != null && cache.Length > 8 && Encoding.ASCII.GetString(cache,0,8) == "AGLINK\0\0",
                  "Missing original Pro G2 cache.");
            return Align(prior,true,prior.SavedCacheSha256 == ProS7Source.Sha256(cache));
        }

        private ProS7TypeTree Align(ProS7TypeTree prior, bool decoded, bool savedCache) {
            // Even a zero-channel device retains its CPU directory and group
            // spelling. A localized table name needs an actual bound member.
            var current = new Dictionary<string,string>(StringComparer.Ordinal);
            foreach (string key in RootAliases.Keys) current.Add(StuS7PlusCaseFold.Fold(key),key);
            foreach (string key in prior.RootAliases.Keys)
                Check(current.ContainsKey(StuS7PlusCaseFold.Fold(key)), "PLC identity changed.");
            // Re-read member spans after root aliases changed length.
            var source = Read(Inner,null);
            var edited = new HashSet<Definition>();
            var moves = new Dictionary<string,Lift>(StringComparer.Ordinal);
            var verified = new HashSet<string>(StringComparer.Ordinal);
            bool replay = false;
            if (decoded) {
                foreach (var cpu in prior.RootAliases.Keys)
                    if (current[StuS7PlusCaseFold.Fold(cpu)] == cpu)
                        source.RestoreBlocks(prior,cpu,edited,moves,verified);
                // The first projection has a two-namespace proof. On subsequent
                // reads, a retained type name alone cannot prove segment boundaries.
                foreach (var key in moves.Keys)
                    if (!verified.Contains(key)) replay = true;
                Check(!replay || savedCache, "Projected Pro DB requires the original saved cache.");
                foreach (var move in moves.Values) {
                    Check(move.Parent.Members.Remove(move.Entry), "Repeated Pro DB projection.");
                    move.Top.Members.Add(move.Entry);
                }
            }
            foreach (string cpu in prior.RootAliases.Keys)
            foreach (string group in new[]{"blocks","tags","udts"}) {
                var old = prior.Group(cpu,group);
                string incoming = current[StuS7PlusCaseFold.Fold(cpu)];
                var next = source.Group(incoming,group);
                if (old == null || next == null) continue;
                if (old.Name != next.Name) {
                    next.Name = old.Name;
                    edited.Add(source.definitions[incoming]);
                }
                if (group != "tags" || old.Type.Length == 0 || next.Type.Length == 0) continue;
                var priorTop = prior.definitions[old.Type];
                var top = source.definitions[next.Type];
                if (priorTop.Kind != 2 || top.Kind != 2 || priorTop.Members.Count != 1 ||
                    top.Members.Count != 1) continue;
                var saved = priorTop.Members[0];
                var table = top.Members[0];
                if (saved.Name == table.Name) continue;
                bool bound = false, direct = false;
                foreach (string path in prior.Bound) {
                    var leaf = prior.scalars[path];
                    if (leaf.ProjectKey == cpu && leaf.Group == group && leaf.Container == saved.Name) {
                        bound = true;
                        direct |= leaf.DirectTableMember;
                    }
                }
                if (!bound) continue;
                Check(direct, "Cannot localize an unproven Pro table, folder or software unit.");
                Check(table.Type.Length > 0 && source.definitions[table.Type].Kind == 2 &&
                      saved.Type.Length > 0 && prior.definitions[saved.Type].Kind == 2,
                      "Invalid Pro tag table.");
                table.Name = saved.Name;
                edited.Add(top);
            }
            if (edited.Count != 0) {
                // A definition can be shared by different roots. Editing it
                // would also rename a table or group outside this selection.
                var referenced = new HashSet<Definition>();
                foreach (var def in source.definitions.Values) {
                    if (def.Members == null) continue;
                    foreach (var member in def.Members) {
                        Definition child;
                        if (source.definitions.TryGetValue(member.Type,out child) && edited.Contains(child))
                            Check(referenced.Add(child), "Shared Pro group or table definition: " + child.Name);
                    }
                }
                var ordered = new List<Definition>(edited);
                ordered.Sort((a,b) => a.Start.CompareTo(b.Start));
                using (var stream = new MemoryStream())
                using (var writer = new BinaryWriter(stream)) {
                    int at = 0;
                    foreach (var def in ordered) {
                        writer.Write(source.typeBytes,at,def.Start-at);
                        writer.Write(def.Members.Count);
                        foreach (var member in def.Members) {
                            byte[] name = Utf8.GetBytes(member.Name);
                            writer.Write(name.Length);
                            writer.Write(name);
                            writer.Write(source.typeBytes,member.NameEnd,member.End-member.NameEnd);
                        }
                        at = def.End;
                    }
                    writer.Write(source.typeBytes,at,source.typeBytes.Length-at);
                    var projected = Read(source.Inner,null,stream.ToArray());
                    Check(source.Paths.Count == projected.Paths.Count, "Pro projection changed scalar count.");
                    foreach (var pair in moves) projected.lifts.Add(pair.Key,pair.Value);
                    if (moves.Count != 0) {
                        var raw = new HashSet<string>(StringComparer.Ordinal);
                        foreach (var leaf in source.scalars.Values)
                            Check(raw.Add(source.Identity(leaf)), "Ambiguous original Pro scalar.");
                        foreach (var leaf in projected.scalars.Values)
                            Check(raw.Remove(projected.Identity(leaf)), "Pro projection changed a raw scalar.");
                    }
                    source = projected;
                }
            }
            if (replay)
                Check(System.Linq.Enumerable.SequenceEqual(source.typeBytes,prior.typeBytes),
                      "Replayed Pro DB has different declaration paths or layout.");
            foreach (string tag in prior.Bound) {
                Scalar next;
                var old = prior.scalars[tag];
                Check(source.scalars.TryGetValue(tag,out next) &&
                    next.Group == old.Group && next.Container == old.Container &&
                    next.Ancestors == old.Ancestors &&
                    StuS7PlusCaseFold.Fold(next.ProjectKey) == StuS7PlusCaseFold.Fold(old.ProjectKey),
                    "Missing or changed Pro scalar: " + tag);
                if (next.Signature == old.Signature) continue;
                Check(next.ProjectKey == old.ProjectKey && next.Group == "blocks" && next.Container != null,
                      "Missing or changed Pro scalar: " + tag);
                string key = next.ProjectKey + "\0" + next.Container;
                if (verified.Contains(key)) continue;
                Check(savedCache, "Missing or changed Pro scalar: " + tag);
                new LayoutProof(prior,source).RequireCompact(next.ProjectKey,next.Container);
                verified.Add(key);
            }
            return source;
        }

        private void Walk(string type, string path, HashSet<string> active, int depth, string shape, string ancestors) {
            Check(depth <= 256 && ++nodes <= MaxNodes && path.Length <= 32768, "Oversized S7Plus symbol tree.");
            if (type.Length == 0) {
                EmptySkipped++;
                return;
            }
            Definition definition;
            Check(definitions.TryGetValue(type, out definition) && active.Add(type), "Missing or cyclic S7Plus type: " + type);
            if (definition.Kind == 0) {
                Check(path.Length > 0 && chain.Count >= 2 && pathsSeen.Add(StuS7PlusCaseFold.Fold(path)),
                    "Duplicate, empty or oversized S7Plus channel path set.");
                Paths.Add(path);
                scalars.Add(path, new Scalar {
                    ProjectKey = chain[0].Type, Group = StuS7PlusCaseFold.Fold(chain[1].Name),
                    DirectTableMember = chain.Count == 4,
                    Container = chain.Count > 2 ? chain[2].Name : null,
                    Ancestors = ancestors,
                    Signature = shape + "\0S" + definition.Signature
                });
            } else if (definition.Kind == 2) {
                foreach (Member member in definition.Members) {
                    Check(member.Name.Length > 0, "Empty S7Plus symbol name.");
                    string next = shape;
                    if (chain.Count == 2 && StuS7PlusCaseFold.Fold(chain[1].Name) != "tags")
                        next += AppendMember("",member);
                    if (chain.Count > 2) next += "\0M" + member.Name + "\0" + member.Type;
                    chain.Add(member);
                    Walk(member.Type, path.Length == 0 ? member.Name : path + "." + member.Name,
                         active, depth + 1, next, ancestors + definition.Layout + ":" + member.Auxiliary);
                    chain.RemoveAt(chain.Count - 1);
                }
            } else {
                long combinations = 1;
                foreach (Axis axis in definition.Dimensions) {
                    long width = (long)axis.Last - axis.First + 1;
                    Check(width <= MaxNodes / combinations, "Oversized S7Plus array expansion.");
                    combinations *= width;
                }
                Check(definition.Element.Length > 0, "Unresolved S7Plus array element type.");
                Expand(definition, 0, path, active, depth, shape + "\0A" + type + "\0" + definition.Element,
                       ancestors + definition.Layout);
            }
            active.Remove(type);
        }

        private void Expand(Definition definition, int rank, string path, HashSet<string> active, int depth,
                            string shape, string ancestors) {
            if (rank == definition.Dimensions.Count) {
                Walk(definition.Element, path, active, depth + 1, shape, ancestors);
                return;
            }
            Axis axis = definition.Dimensions[rank];
            for (long i = axis.First; i <= axis.Last; i++)
                Expand(definition, rank + 1, path + "[" + i.ToString(CultureInfo.InvariantCulture) + "]",
                       active, depth, shape + "\0I" + axis.First + "/" + axis.Last + "/" + i, ancestors);
        }

        private static int Count(BinaryReader reader, int minimumSize) {
            uint count = reader.ReadUInt32();
            Check(count <= (reader.BaseStream.Length - reader.BaseStream.Position) / minimumSize, "Invalid S7Plus stream count.");
            return (int)count;
        }

        private static string Text(BinaryReader reader) {
            int count = Count(reader, 1);
            string value = Utf8.GetString(reader.ReadBytes(count));
            Check(value.IndexOf('\0') < 0, "Embedded NUL in S7Plus type stream.");
            return value;
        }

        private static void Check(bool condition, string message) {
            if (!condition) throw new InvalidDataException(message);
        }
    }
}
