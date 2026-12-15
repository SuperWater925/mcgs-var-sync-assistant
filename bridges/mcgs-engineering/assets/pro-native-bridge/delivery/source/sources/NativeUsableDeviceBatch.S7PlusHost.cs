using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        internal sealed class S7Channel {
            internal string Tag, Variable;
            internal int Kind, Id;
            internal string Third = "", Fourth = "";
            internal int Query = -1, Enabled = 1;

            internal bool Same(S7Channel other) {
                return other != null && Tag == other.Tag && Variable == other.Variable &&
                    Kind == other.Kind && Id == other.Id && Third == other.Third &&
                    Fourth == other.Fourth && Query == other.Query && Enabled == other.Enabled;
            }
        }

        // Resolve the x86 roles from the already attested CDevDll primary table. Never
        // apply an RVA from a reference build to an unexamined editor.
        internal sealed partial class S7Host {
            const int Vector = 0xcc, Status = 0xd8, Stride = 0x24, Frontend = 0xfc;
            const int ByteArray = 0x100, Ui = 0x118;
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            delegate void SetByteCount(IntPtr array, int bytes, int growth);

            readonly Api api;
            readonly IntPtr device;
            readonly VI resize;
            readonly SetByteCount resizeBytes;
            readonly PP assignWide;
            readonly S7Channel status;
            readonly string originalHash;
            internal readonly List<S7Channel> Channels;
            internal readonly byte[] Blob;
            internal readonly string UiPath;
            internal readonly Dictionary<string,object> Evidence = new Dictionary<string,object>();
            internal readonly string BlockReason;
            internal bool CanPublish { get { return String.IsNullOrEmpty(BlockReason); } }

            static void Check(bool condition, string reason) {
                if (!condition) throw new InvalidOperationException("Pro S7Plus host: " + reason);
            }

            // '?' masks a local displacement or register selector in a bounded
            // code window. Resolve CALL rel32 and linker JMP rel32 separately.
            static List<int> Hits(byte[] code, string pattern) {
                string[] parts = pattern.Split(' ');
                int[] mask = Array.ConvertAll(parts, delegate(string value) {
                    return value == "?" ? -1 : Convert.ToInt32(value, 16);
                });
                var hits = new List<int>();
                for (int i = 0; i <= code.Length-mask.Length; ++i) {
                    int k = 0;
                    while (k < mask.Length && (mask[k] < 0 || mask[k] == code[i+k])) ++k;
                    if (k == mask.Length) hits.Add(i);
                }
                return hits;
            }

            static int Unique(byte[] code, string pattern) {
                var sites = Hits(code, pattern);
                Check(sites.Count == 1, "missing or ambiguous structural role " + pattern);
                return sites[0];
            }

            IntPtr Resolve(IntPtr entry) {
                for (int i = 0; i < 4; ++i) {
                    api.Engine.Rva(entry);
                    if (NativeMemory.Bytes(entry, 1)[0] != 0xe9) return entry;
                    entry = NativeMemory.Add(entry, checked(5 + NativeMemory.I32(entry, 1)));
                }
                throw new InvalidOperationException("Pro device linker chain exceeded limit.");
            }

            IntPtr Direct(IntPtr owner, int offset) {
                IntPtr op = NativeMemory.Add(owner, offset);
                Check(NativeMemory.Bytes(op, 1)[0] == 0xe8, "expected direct x86 call");
                return Resolve(NativeMemory.Add(op, checked(5 + NativeMemory.I32(op, 1))));
            }

            IntPtr MemberCall(IntPtr body, byte[] code, int member, int ordinal, int count) {
                string field = BitConverter.ToString(BitConverter.GetBytes(member)).Replace('-', ' ');
                var hits = Hits(code, "81 c1 " + field + " e8");
                Check(hits.Count == count, "unexpected call graph on device member " + field);
                return Direct(body, hits[ordinal] + 6);
            }

            static byte[] Body(IntPtr address, int maximum) {
                byte[] bytes = NativeMemory.Bytes(address, maximum);
                // This member receives exactly one stack argument.
                int end = Unique(bytes, "8b e5 5d c2 04 00") + 6;
                Array.Resize(ref bytes, end);
                return bytes;
            }

            void BindRoles(out VI vectorResize, out SetByteCount bytesResize) {
                IntPtr table = NativeMemory.Ptr(device, 0);
                IntPtr store = Resolve(NativeMemory.Ptr(table, 2 * 4));
                IntPtr load = Resolve(NativeMemory.Ptr(table, 23 * 4));
                byte[] storeCode = Body(store, 448), loadCode = Body(load, 480);
                Unique(storeCode, "81 c1 18 01 00 00 51");
                Unique(storeCode, "8b 42 5c ff d0");
                Unique(loadCode, "81 c1 34 01 00 00 51");
                IntPtr saveChannel = MemberCall(store, storeCode, Status, 0, 1);
                IntPtr loadChannel = MemberCall(load, loadCode, Status, 0, 1);
                var channelCode = NativeMemory.Bytes(saveChannel, 144);
                int previous = 0;
                foreach (string marker in new[]{"83 c2 04 52", "83 c0 08 50", "83 c1 0c 51",
                    "8b 42 10 50", "8b 51 14 52", "8b 48 1c 51", "8b 42 18 50", "83 79 20 00"}) {
                    int current = Unique(channelCode, marker);
                    Check(previous < current, "channel STORE field order changed");
                    previous = current;
                }
                IntPtr count = MemberCall(store, storeCode, Vector, 0, 3);
                IntPtr at = MemberCall(store, storeCode, Vector, 2, 3);
                Check(MemberCall(store, storeCode, Vector, 1, 3) == count &&
                      MemberCall(load, loadCode, Vector, 1, 4) == count &&
                      MemberCall(load, loadCode, Vector, 2, 4) == at &&
                      MemberCall(load, loadCode, Vector, 3, 4) == at, "STORE/LOAD vector methods differ");
                Unique(NativeMemory.Bytes(count, 32), "b9 24 00 00 00 f7 f9");
                Unique(NativeMemory.Bytes(at, 24), "6b c0 24");
                var loadPair = Hits(loadCode, "81 c1 cc 00 00 00 e8 ? ? ? ? 8b c8 e8");
                Check(loadPair.Count == 2 && Direct(load, loadPair[0] + 13) == loadChannel,
                    "status/array LOAD serializer mismatch");
                IntPtr grow = MemberCall(load, loadCode, Vector, 0, 4);
                byte[] growCode = Body(grow, 336);
                Unique(growCode, "6b c9 24 8b 55 ? 03 4a 04 8b 45 ? 89 48 04");
                int sizeCalls = 0;
                foreach (int site in Hits(growCode, "8b 4d ? e8")) {
                    if (Direct(grow, site + 3) == count) ++sizeCalls;
                }
                Check(sizeCalls >= 3, "vector resize has no matching element-count calls");
                IntPtr thunk = MemberCall(load, loadCode, ByteArray, 0, 3);
                byte[] import = NativeMemory.Bytes(thunk, 6);
                Check(import[0] == 0xff && import[1] == 0x25, "CByteArray resize import thunk missing");
                IntPtr iat = NativeMemory.Ptr(thunk, 2);
                api.Engine.Rva(iat);
                IntPtr resizeAddress = NativeMemory.Ptr(iat, 0);
                uint mfcSize = unchecked((uint)NativeMemory.I32(api.Mfc, NativeMemory.I32(api.Mfc, 0x3c) + 80));
                Check(unchecked(NativeMemory.U(resizeAddress) - NativeMemory.U(api.Mfc)) < mfcSize,
                    "byte-array allocator does not belong to loaded MFC");
                IntPtr collect = Direct(store, Unique(storeCode, "eb ? 8b 4d ? e8 ? ? ? ? 8b 4d ? 81 c1 00 01 00 00 e8") + 5);
                byte[] collectCode = NativeMemory.Bytes(collect, 64);
                int wrapper = Unique(collectCode, "8b 8a fc 00 00 00 e8") + 6;
                IntPtr stream = Direct(collect, wrapper);
                int collectResize = Unique(NativeMemory.Bytes(stream, 152), "8b 4a 30 81 c1 00 01 00 00 e8");
                Check(Direct(stream, collectResize + 9) == thunk, "LOAD/STORE byte-array resize differs");
                vectorResize = api.Engine.Bind<VI>(grow);
                bytesResize = api.Engine.Bind<SetByteCount>(resizeAddress);
                Evidence["device_table_rva"] = api.Engine.Rva(table);
                Evidence["store_rva"] = api.Engine.Rva(store);
                Evidence["load_rva"] = api.Engine.Rva(load);
                Evidence["channel_resize_rva"] = api.Engine.Rva(grow);
                Evidence["byte_resize_thunk_rva"] = api.Engine.Rva(thunk);
                Evidence["channel_stride"] = Stride;
                Evidence["collect_rva"] = api.Engine.Rva(collect);
                IntPtr initialize = Direct(collect, Unique(collectCode,
                    "83 b8 fc 00 00 00 00 75 ? 8b 4d ? e8") + 12);
                byte[] init = NativeMemory.Bytes(initialize, 276);
                Unique(init, "6a 38 e8 ? ? ? ? 83 c4 04");
                Unique(init, "89 91 fc 00 00 00 8b 45 ? 8b 88 fc 00 00 00 e8");
                IntPtr cleanup = Direct(initialize, Unique(init,
                    "8b 4d ? e8 ? ? ? ? 8b 4d ? 81 c1 18 01 00 00") + 3);
                Unique(NativeMemory.Bytes(cleanup, 94), "c6 80 c8 00 00 00 00");
                Unique(NativeMemory.Bytes(cleanup, 94), "c7 82 fc 00 00 00 00 00 00 00");
                Evidence["initialize_rva"] = api.Engine.Rva(initialize);
                Evidence["release_rva"] = api.Engine.Rva(cleanup);
                Evidence["store_slot"] = 2;
                Evidence["load_slot"] = 23;
            }

            internal S7Host(NativeEngine engine, NativeContext context, IntPtr target) {
                Check(IntPtr.Size == 4 && target != IntPtr.Zero, "x86 CDevDll required");
                device = target;
                api = new Api(engine, context);
                api.Table(device, "DeviceComplete");
                BindRoles(out resize, out resizeBytes);
                assignWide = api.Shared.Bind<PP>("CStringAssignWide");
                UiPath = CString(NativeMemory.Add(device, Ui), 65536);
                Check(String.Equals(Path.GetFileName(UiPath), "Siemens_S7plus_1200_1500_Tag.ui",
                    StringComparison.OrdinalIgnoreCase), "device UI name differs");
                Check(NativeMemory.I32(device, 0x54) == 0, "target is not a leaf device");
                status = ReadRow(NativeMemory.Add(device, Status));
                Channels = ReadRows(device);
                Blob = ReadBlob(device);
                originalHash = Hash(Blob);
                Evidence["before_blob_sha256"] = originalHash;
                Evidence["before_channels"] = Channels.Count;
                frontend = NativeMemory.Ptr(device, Frontend);
                Evidence["frontend_present"] = Warm;
                if (Warm) {
                    try { CaptureFrontend(); }
                    catch (Exception error) { BlockReason = error.Message; }
                }
            }

            static S7Channel ReadRow(IntPtr record) {
                Check(NativeMemory.Ptr(record, 0x20) == IntPtr.Zero, "unsupported SChlInfo processing extension");
                return new S7Channel {
                    Tag = CString(record, 65536), Variable = CString(NativeMemory.Add(record, 4), 65536),
                    Third = CString(NativeMemory.Add(record, 8), 65536),
                    Fourth = CString(NativeMemory.Add(record, 12), 65536),
                    Id = NativeMemory.I32(record, 16), Kind = NativeMemory.I32(record, 20),
                    Enabled = NativeMemory.I32(record, 24), Query = NativeMemory.I32(record, 28)
                };
            }

            static int Count(IntPtr owner, out IntPtr begin) {
                begin = NativeMemory.Ptr(owner, Vector);
                uint start = NativeMemory.U(begin), end = NativeMemory.U(NativeMemory.Ptr(owner, Vector+4));
                uint limit = NativeMemory.U(NativeMemory.Ptr(owner, Vector+8));
                Check(start <= end && end <= limit && (start != 0 || limit == 0) &&
                    (end-start) % Stride == 0 && (limit-start) % Stride == 0 &&
                    (limit-start) / Stride <= 1000000, "channel vector bounds differ");
                if (start < end) NativeMemory.Readable(begin, checked((int)(end-start)));
                return checked((int)(end-start) / Stride);
            }

            static List<S7Channel> ReadRows(IntPtr owner) {
                IntPtr first;
                int count = Count(owner, out first);
                var rows = new List<S7Channel>(count);
                for (int i = 0; i < count; ++i)
                    rows.Add(ReadRow(NativeMemory.Add(first, checked(i * Stride))));
                return rows;
            }

            static byte[] ReadBlob(IntPtr owner) {
                int size = NativeMemory.I32(owner, ByteArray+8);
                int capacity = NativeMemory.I32(owner, ByteArray+12);
                Check(size >= 0 && size <= capacity && size <= 128 * 1024 * 1024,
                    "configuration array bounds differ");
                return size == 0 ? new byte[0] : NativeChunkedRawMemory.Read(NativeMemory.Ptr(owner, ByteArray+4), size);
            }

            void SetText(IntPtr target, string text) {
                Check(text != null && text.IndexOf('\0') < 0 && text.Length <= 65536, "invalid channel string");
                IntPtr utf16 = Marshal.StringToHGlobalUni(text);
                try { assignWide(target, utf16); }
                finally { Marshal.FreeHGlobal(utf16); }
            }

            void PrepareRows(IntPtr temporary, List<S7Channel> wanted, int batchSize) {
                IntPtr first;
                Check(Count(temporary, out first) == 0, "private factory returned populated device");
                for (int offset = 0; offset < wanted.Count; offset += batchSize) {
                    int end = Math.Min(checked(offset + batchSize), wanted.Count);
                    resize(NativeMemory.Add(temporary, Vector), end);
                    Check(Count(temporary, out first) == end, "resize returned unexpected row count");
                    for (int i = offset; i < end; ++i) {
                        IntPtr record = NativeMemory.Add(first, checked(i * Stride));
                        var item = wanted[i];
                        Check(NativeMemory.Ptr(record, 32) == IntPtr.Zero, "private channel has processing state");
                        SetText(record, item.Tag);
                        SetText(NativeMemory.Add(record, 4), item.Variable);
                        SetText(NativeMemory.Add(record, 8), item.Third);
                        SetText(NativeMemory.Add(record, 12), item.Fourth);
                        Marshal.WriteInt32(record, 16, item.Id);
                        Marshal.WriteInt32(record, 20, item.Kind);
                        Marshal.WriteInt32(record, 24, item.Enabled);
                        Marshal.WriteInt32(record, 28, item.Query);
                    }
                }
            }

            static void Verify(IntPtr owner, IList<S7Channel> rows, string hash) {
                Check(Hash(ReadBlob(owner)) == hash, "private configuration hash differs");
                var seen = ReadRows(owner);
                Check(seen.Count == rows.Count, "channel count changed");
                for (int i = 0; i < seen.Count; ++i)
                    Check(seen[i].Same(rows[i]), "channel differs at index " + i);
            }

            // Exchange only owned storage descriptors on the host UI thread. Both
            // sides have been built with the same factory/allocator. Vtables, status
            // channel, frontend and owning document are outside the exchange.
            static void SwapStores(IntPtr target, IntPtr temporary) {
                for (int i = Vector; i < Vector + 12; i += 4) Exchange(target, temporary, i);
                for (int i = ByteArray + 4; i < ByteArray + 20; i += 4) Exchange(target, temporary, i);
            }

            static void Exchange(IntPtr left, IntPtr right, int offset) {
                int a = Marshal.ReadInt32(left, offset), b = Marshal.ReadInt32(right, offset);
                Marshal.WriteInt32(left, offset, b);
                Marshal.WriteInt32(right, offset, a);
            }

            internal void Publish(byte[] payload, List<S7Channel> additions, int batchSize,
                Dictionary<int,S7Channel> rebind = null) {
                Check(CanPublish, BlockReason);
                Check(payload != null && payload.Length >= 40 && payload.Length <= 128 * 1024 * 1024,
                    "invalid private configuration extent");
                Check(batchSize >= 1 && batchSize <= 4500 && additions != null, "invalid channel batch");
                var wanted = new List<S7Channel>(Channels);
                if (rebind != null) foreach (var pair in rebind) {
                    var old = Channels[pair.Key];
                    var next = pair.Value;
                    Check(old.Tag == next.Tag && old.Kind == next.Kind && next.Id != -1 &&
                        !String.IsNullOrEmpty(next.Variable), "only explicit same-type rebinding is supported");
                    wanted[pair.Key] = new S7Channel {
                        Tag = old.Tag, Variable = next.Variable, Kind = old.Kind, Id = next.Id,
                        Third = old.Third, Fourth = old.Fourth, Enabled = old.Enabled, Query = old.Query
                    };
                }
                foreach (var item in additions) {
                    Check(!String.IsNullOrEmpty(item.Tag) && item.Kind >= 1 && item.Kind <= 3 &&
                        item.Enabled == 1 && item.Query == -1 && (item.Id == -1) == String.IsNullOrEmpty(item.Variable),
                        "invalid new binding");
                    wanted.Add(item);
                }
                string nextHash = Hash(payload);
                api.Current();
                var release = api.DeleteDevice;
                IntPtr temporary = api.CreateDevice();
                Check(temporary != IntPtr.Zero && temporary != device, "invalid private device factory return");
                api.Table(temporary, "DeviceComplete");
                try {
                    Check(NativeMemory.Ptr(temporary, Frontend) == IntPtr.Zero &&
                          NativeMemory.Ptr(temporary, ByteArray) == NativeMemory.Ptr(device, ByteArray),
                          "private device frontend or byte-array type differs");
                    PrepareRows(temporary, wanted, batchSize);
                    resizeBytes(NativeMemory.Add(temporary, ByteArray), payload.Length, -1);
                    IntPtr storage = NativeMemory.Ptr(temporary, ByteArray+4);
                    Check(storage != NativeMemory.Ptr(device, ByteArray+4) &&
                          NativeMemory.I32(temporary, ByteArray+8) == payload.Length,
                          "temporary byte-array allocation differs");
                    NativeMemory.Readable(storage, payload.Length);
                    Marshal.Copy(payload, 0, storage, payload.Length);
                    Verify(temporary, wanted, nextHash);
                    api.Current();
                    api.Table(device, "DeviceComplete");
                    Check(NativeMemory.Ptr(device, Frontend) == frontend &&
                        CString(NativeMemory.Add(device, Ui), 65536) == UiPath &&
                        ReadRow(NativeMemory.Add(device, Status)).Same(status), "target changed during preparation");
                    Verify(device, Channels, originalHash);
                    NativeOperationTrace.BeforeMutation("s7plus-publish-device-owned-storage");
                    bool swapped = false;
                    try {
                        if (Warm) RetireVerifiedFrontend();
                        SwapStores(device, temporary);
                        swapped = true;
                        Verify(device, wanted, nextHash);
                        if (Warm) ReloadAndVerify(payload, wanted);
                        Check(ReadRow(NativeMemory.Add(device, Status)).Same(status), "status channel changed");
                    } catch {
                        if (swapped) {
                            if (Warm && NativeMemory.Ptr(device,Frontend) != IntPtr.Zero)
                                ReleaseOwned(device);
                            SwapStores(device, temporary);
                            Verify(device, Channels, originalHash);
                        }
                        if (Warm && Evidence.ContainsKey("frontend_retired") &&
                            NativeMemory.Ptr(device,Frontend)==IntPtr.Zero) RestoreOriginal();
                        throw;
                    }
                } finally {
                    release(temporary, 1);
                }
            }
        }
    }
}
