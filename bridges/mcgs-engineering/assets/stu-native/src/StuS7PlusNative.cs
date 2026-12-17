using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace McgsInternalBridge {
    internal static class StuS7PlusNative {
        private const int MaxPayload = 128 * 1024 * 1024;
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
            internal string Path, Alias, Comment;
            internal int NativeType, DataType, RwDir;
        }

        internal sealed class DetachedResult {
            internal byte[] InnerBytes;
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

            internal DetachedController(StuS7PlusRoleBinding roles) {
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
        private static readonly string[] SymbolExports = {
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

        internal static DetachedResult Build(StuS7PlusRoleBinding roles, byte[] cache, string stageDirectory,
            int mode, IDictionary<string, string> rootAliases = null, string cpu = null,
            IDictionary<string, string> savedAliases = null, bool enumerate = true) {
            Check(roles != null && IntPtr.Size == 4 && mode == 0, "The observed S7Plus detached import requires x86 and mode 0.");
            Check(cache != null && cache.Length >= 10 && cache.Length <= MaxPayload &&
                Encoding.ASCII.GetString(cache, 0, 8) == "AGLINK\0\0", "Invalid detached S7Plus cache header or size.");
            Check(!String.IsNullOrEmpty(stageDirectory) && Path.IsPathRooted(stageDirectory) &&
                Directory.Exists(stageDirectory), "The S7Plus staging directory must already exist.");
            string path = Path.Combine(Path.GetFullPath(stageDirectory), "s7plus-" + Guid.NewGuid().ToString("N") + ".aglink");
            Encoding acp = Encoding.GetEncoding(checked((int)GetACP()), EncoderFallback.ExceptionFallback,
                DecoderFallback.ExceptionFallback);
            byte[] encodedPath = S7PlusSource.NativePath(path, acp);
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
                    if (status != 0) throw new S7PlusAgLinkException("load detached S7Plus cache", unchecked((int)status));
                }
                Check(root != IntPtr.Zero, "AGLink returned no detached root.");
                var result = new DetachedResult();
                result.InnerBytes = BuildInner(roles, root, freeEntry, mode, out result.NativeParserRecords);
                var tree = S7PlusTypeTree.Read(result.InnerBytes, rootAliases, cpu, savedAliases, enumerate);
                result.InnerBytes = tree.Inner;
                result.EmptySkipped = tree.EmptySkipped;
                result.RootAliases = tree.RootAliases;
                if (tree.Paths.Count == 0) result.Channels = new List<Channel>();
                else using (var controller = OpenDetached(roles, tree.Inner))
                    result.Channels = ReadChannels(roles, controller, tree.Paths);
                return result;
            } finally {
                try {
                    if (root != IntPtr.Zero) Status(free(root), "release detached AGLink root");
                } finally {
                    if (ownsFile) File.Delete(path);
                }
            }
        }

        private static byte[] BuildInner(StuS7PlusRoleBinding roles, IntPtr root, IntPtr freeEntry, int mode,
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
                    long size = (long)unchecked((uint)Pointer(vector, 4).ToInt32()) -
                        unchecked((uint)Pointer(vector, 0).ToInt32());
                    Check(size >= 0 && size <= Int32.MaxValue && size % roles.ParserRecordBytes == 0 &&
                        (size == 0 || Pointer(vector, 0) != IntPtr.Zero),
                        "Unexpected S7Plus parser record bounds.");
                    parserRecords = (int)(size / roles.ParserRecordBytes);

                    using (var controller = new DetachedController(roles)) {
                        Status(unchecked((uint)Bind<Import>(roles.ManagerImportParser)(Pointer(controller.Manager, 0), parser, owner, mode)),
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

        private static void WriteApi(StuS7PlusRoleBinding roles, IntPtr table, HashSet<int> offsets,
            string name, IntPtr export) {
            int offset = roles.AgLinkApiSlot(name);
            Check(export != IntPtr.Zero && offset >= 8 && offset <= 0x39c && offset % 4 == 0 && offsets.Add(offset),
                "Invalid detached AGLink table slot for " + name);
            Marshal.WriteIntPtr(table, offset, export);
        }

        internal static DetachedController OpenDetached(StuS7PlusRoleBinding roles, byte[] inner) {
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

        internal static Dictionary<string, string> ReadSavedRoots(StuS7PlusRoleBinding roles, IntPtr manager) {
            return S7PlusTypeTree.Read(Serialize(roles, manager), null, null, null, false).RootAliases;
        }

        private static byte[] Serialize(StuS7PlusRoleBinding roles, IntPtr manager) {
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

        private static List<Channel> ReadChannels(StuS7PlusRoleBinding roles, DetachedController controller,
            List<string> paths) {
            var addSelected = Bind<Int1>(roles.AddSelectedPath);
            var constructName = Bind<Ptr0>(roles.MfcCStringConstruct);
            var assignName = Bind<WideAssign>(roles.MfcCStringAssign);
            var destroyName = Bind<Release>(roles.MfcCStringDestroy);
            // The selected DTOs already carry Unicode paths, aliases and comments.
            // Do not ask GetTagInfo to reinterpret a symbol through the system ANSI code page.
            var pending = new HashSet<string>(paths, StringComparer.Ordinal);

            using (var input = new NativeMemory(4)) {
                constructName(input.Pointer);
                try {
                    foreach (string path in paths) {
                        assignName(input.Pointer, path);
                        Check((addSelected(controller.Device, input.Pointer) & 0xff) == 1,
                            "S7Plus native selection rejected path: " + path);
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
                    var indices = new HashSet<int>();
                    for (int i = 0; i < count; i++) {
                        IntPtr row = IntPtr.Add(first, checked(i * 0x58));
                        string path = WideText(row, 0x14), fullPath = WideText(row, 0x24);
                        int index = Marshal.ReadInt32(row, 4);
                        Check(index >= 0 && indices.Add(index) && path == fullPath && pending.Remove(path),
                            "Native S7Plus selected DTO identity or path disagrees with the symbol tree.");
                        var item = new Channel { Path = path, Alias = WideText(row, 0x28), Comment = WideText(row, 0x2c) };
                        item.NativeType = Marshal.ReadInt32(row, 0x20);
                        item.DataType = Marshal.ReadInt32(row, 0x18);
                        item.RwDir = Marshal.ReadInt32(row, 0x1c);
                        result.Add(item);
                    }
                    Check(pending.Count == 0, "S7Plus selected DTOs omitted scalar paths.");
                    return result;
                } finally { release(output.Pointer, 0, -1); }
            }
        }

        // The verified driver owns this std::string. Use its assignment routine so that
        // allocator ownership, the inline representation and the terminator stay native.
        internal static void AssignProjectKey(StuS7PlusRoleBinding roles, IntPtr key, byte[] bytes) {
            using (var input = new NativeMemory(checked(bytes.Length + 1))) {
                Marshal.Copy(bytes, 0, input.Pointer, bytes.Length);
                Marshal.WriteByte(input.Pointer, bytes.Length, 0);
                Check(Bind<NarrowAssign>(roles.NarrowStringAssign)(key, input.Pointer, bytes.Length) == key,
                    "S7Plus project key assignment failed.");
            }
        }

        private static string WideText(IntPtr value, int offset) {
            IntPtr pointer = Pointer(value, offset);
            Check(pointer != IntPtr.Zero, "Missing native S7Plus DTO string.");
            int length = Marshal.ReadInt32(pointer, -12);
            Check(length >= 0 && length <= 1024 * 1024, "Invalid native S7Plus DTO string length.");
            return Marshal.PtrToStringUni(pointer, length);
        }

        private static IntPtr Pointer(IntPtr owner, int offset) { return Marshal.ReadIntPtr(owner, offset); }

        private static IntPtr Slot(StuS7PlusRoleBinding roles, IntPtr self, int offset) {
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
    internal sealed class S7PlusTypeTree {
        private const int MaxNodes = 1000000;
        private static readonly Encoding Utf8 = new UTF8Encoding(false, true);

        private sealed class Entry {
            internal uint Id;
            internal int Offset, Length;
        }
        private sealed class Member {
            internal string Name, Type;
            internal int NameStart, NameEnd;
        }
        private sealed class Axis {
            internal int First, Last;
        }
        private sealed class Definition {
            internal byte Kind;
            internal string Name, Element;
            internal List<Member> Members;
            internal List<Axis> Dimensions;
        }

        internal byte[] Inner;
        internal int EmptySkipped;
        internal readonly List<string> Paths = new List<string>();
        internal readonly Dictionary<string, string> RootAliases = new Dictionary<string, string>(StringComparer.Ordinal);
        private readonly Dictionary<string, Definition> definitions = new Dictionary<string, Definition>(StringComparer.Ordinal);
        private readonly HashSet<string> pathsSeen = new HashSet<string>(StringComparer.Ordinal);
        private int nodes;

        internal static string SelectKey(IEnumerable<string> keys, string selector) {
            if (String.IsNullOrWhiteSpace(selector)) return null;
            string folded = StuS7PlusCaseFold.Fold(selector);
            string shortKey = folded.Substring(folded.LastIndexOf('/') + 1);
            string match = null;
            int matches = 0;
            foreach (string key in keys) {
                string candidate = StuS7PlusCaseFold.Fold(key);
                if (candidate == folded) return key;
                if (candidate == shortKey || (shortKey == folded &&
                    candidate.Substring(candidate.LastIndexOf('/') + 1) == shortKey)) {
                    match = key;
                    matches++;
                }
            }
            return matches == 1 ? match : null;
        }

        internal static string ProjectForPath(IDictionary<string, string> aliases, string path) {
            string found = null;
            int length = 0;
            foreach (var pair in aliases) {
                if (pair.Value.Length <= length ||
                    !path.StartsWith(pair.Value + ".", StringComparison.OrdinalIgnoreCase)) continue;
                found = pair.Key;
                length = pair.Value.Length;
            }
            return found;
        }

        internal static S7PlusTypeTree Read(byte[] inner, IDictionary<string, string> aliases, string cpu = null,
            IDictionary<string, string> savedAliases = null, bool expand = true) {
            var result = new S7PlusTypeTree();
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
                        newType = result.ReadTypes(bytes, aliases, cpu, savedAliases, expand);
                        originalTypeSize = bytes.Length;
                        if (Object.ReferenceEquals(bytes, newType)) result.Inner = inner;
                    }
                }
                Check(newType != null && nextOffset == directory, "Missing or incomplete S7Plus type tree.");
                if (result.Inner != null) return result;
                int newDirectory = checked(directory - originalTypeSize + newType.Length);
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

        private byte[] ReadTypes(byte[] bytes, IDictionary<string, string> aliases, string cpu,
            IDictionary<string, string> savedAliases, bool expand) {
            using (var stream = new MemoryStream(bytes, false))
            using (var reader = new BinaryReader(stream)) {
                string name = Text(reader);
                int count = Count(reader, 21);
                for (int i = 0; i < count; i++) {
                    byte kind = reader.ReadByte();
                    uint code = reader.ReadUInt32();
                    var item = new Definition { Kind = kind, Name = Text(reader) };
                    Text(reader);
                    reader.ReadUInt32();
                    reader.ReadUInt32();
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
                        int members = Count(reader, 16);
                        item.Members = new List<Member>(members);
                        for (int index = 0; index < members; index++) {
                            var row = new Member { NameStart = (int)stream.Position, Name = Text(reader) };
                            row.NameEnd = (int)stream.Position;
                            row.Type = Text(reader);
                            Text(reader);
                            reader.ReadUInt32();
                            item.Members.Add(row);
                        }
                    } else Check(kind == 0, "Unknown S7Plus type kind.");
                    Check(item.Name.Length > 0 && !definitions.ContainsKey(item.Name), "Duplicate or empty S7Plus type name.");
                    definitions.Add(item.Name, item);
                }
                Check(stream.Position == stream.Length && definitions.ContainsKey(name),
                    "Invalid S7Plus root type.");
                Definition root = definitions[name];
                Check(root.Kind == 2, "S7Plus root is not a structure.");
                var requested = new Dictionary<string, string>(StringComparer.Ordinal);
                if (aliases != null) foreach (var pair in aliases) {
                    string key = StuS7PlusCaseFold.Fold(pair.Key);
                    Check(!requested.ContainsKey(key), "Ambiguous S7Plus alias selector.");
                    requested.Add(key, pair.Value);
                }
                var keys = new HashSet<string>(StringComparer.Ordinal);
                var displays = new HashSet<string>(StringComparer.Ordinal);
                var duplicate = new HashSet<string>(StringComparer.Ordinal);
                foreach (Member project in root.Members) {
                    Check(project.Type.Length > 0 && definitions.ContainsKey(project.Type), "Unresolved S7Plus PLC root type.");
                    Check(keys.Add(StuS7PlusCaseFold.Fold(project.Type)), "Ambiguous S7Plus PLC root type.");
                    if (!displays.Add(StuS7PlusCaseFold.Fold(project.Name)))
                        duplicate.Add(StuS7PlusCaseFold.Fold(project.Name));
                }
                // Preserve every live root by identity. A rename needs one missing root
                // and an unambiguous replacement, never a positional or substring match.
                var incoming = new List<string>();
                foreach (Member project in root.Members) incoming.Add(project.Type);
                string selected = SelectKey(incoming, cpu);
                Check(String.IsNullOrWhiteSpace(cpu) || selected != null, "Selected PLC was not found in the S7Plus tree.");
                if (savedAliases != null) {
                    var remaining = new HashSet<string>(keys, StringComparer.Ordinal);
                    var missing = new List<string>();
                    foreach (var old in savedAliases) {
                        string key = StuS7PlusCaseFold.Fold(old.Key);
                        if (!remaining.Remove(key)) missing.Add(old.Value);
                        else if (!requested.ContainsKey(key)) requested.Add(key, old.Value);
                    }
                    if (missing.Count != 0) {
                        string replacement = selected == null ? null : StuS7PlusCaseFold.Fold(selected);
                        if (replacement == null && remaining.Count == 1)
                            foreach (string key in remaining) replacement = key;
                        Check(missing.Count == 1 && replacement != null && remaining.Contains(replacement),
                            "The S7Plus source omits existing PLCs or has an ambiguous rename.");
                        if (!requested.ContainsKey(replacement)) requested.Add(replacement, missing[0]);
                    }
                }
                displays.Clear();
                using (var rewritten = new MemoryStream())
                using (var writer = new BinaryWriter(rewritten)) {
                    int offset = 0;
                    foreach (Member project in root.Members) {
                        string alias;
                        if (!requested.TryGetValue(StuS7PlusCaseFold.Fold(project.Type), out alias))
                            alias = String.IsNullOrWhiteSpace(project.Name) ||
                                duplicate.Contains(StuS7PlusCaseFold.Fold(project.Name)) ? project.Type : project.Name;
                        Check(!String.IsNullOrWhiteSpace(alias) && alias.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0 &&
                            displays.Add(StuS7PlusCaseFold.Fold(alias)), "Invalid or ambiguous S7Plus PLC display alias.");
                        RootAliases.Add(project.Type, alias);
                        if (project.Name == alias) continue;
                        project.Name = alias;
                        byte[] encodedName = Utf8.GetBytes(alias);
                        writer.Write(bytes, offset, project.NameStart - offset);
                        writer.Write(encodedName.Length);
                        writer.Write(encodedName);
                        offset = project.NameEnd;
                    }
                    if (expand) Walk(name, "", new HashSet<string>(StringComparer.Ordinal), 0);
                    if (offset == 0) return bytes;
                    writer.Write(bytes, offset, bytes.Length - offset);
                    return rewritten.ToArray();
                }
            }
        }

        private void Walk(string type, string path, HashSet<string> active, int depth) {
            Check(depth <= 256 && ++nodes <= MaxNodes && path.Length <= 32768, "Oversized S7Plus symbol tree.");
            if (type.Length == 0) {
                EmptySkipped++;
                return;
            }
            Definition definition;
            Check(definitions.TryGetValue(type, out definition) && active.Add(type), "Missing or cyclic S7Plus type: " + type);
            if (definition.Kind == 0) {
                Check(path.Length > 0 && pathsSeen.Add(path), "Duplicate or empty S7Plus channel path.");
                Paths.Add(path);
            } else if (definition.Kind == 2) {
                foreach (Member member in definition.Members) {
                    Check(member.Name.Length > 0, "Empty S7Plus symbol name.");
                    Walk(member.Type, path.Length == 0 ? member.Name : path + "." + member.Name, active, depth + 1);
                }
            } else {
                long combinations = 1;
                foreach (Axis axis in definition.Dimensions) {
                    long width = (long)axis.Last - axis.First + 1;
                    Check(width <= MaxNodes / combinations, "Oversized S7Plus array expansion.");
                    combinations *= width;
                }
                Check(definition.Element.Length > 0, "Unresolved S7Plus array element type.");
                Expand(definition, 0, path, active, depth);
            }
            active.Remove(type);
        }

        private void Expand(Definition definition, int rank, string path, HashSet<string> active, int depth) {
            if (rank == definition.Dimensions.Count) {
                Walk(definition.Element, path, active, depth + 1);
                return;
            }
            Axis axis = definition.Dimensions[rank];
            for (long i = axis.First; i <= axis.Last; i++)
                Expand(definition, rank + 1, path + "[" + i.ToString(CultureInfo.InvariantCulture) + "]", active, depth);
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
