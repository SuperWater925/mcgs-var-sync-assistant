using System;
using System.Collections.Generic;
using System.IO;
using System.Text;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        // Pro stores the DFS selection in the outer directory, not the Stu compressed map.
        internal sealed class S7Payload {
            private sealed class Directory40000 {
                readonly List<int> ids = new List<int>();
                internal readonly Dictionary<int, byte[]> Values = new Dictionary<int, byte[]>();

                internal Directory40000(byte[] bytes, params int[] expected) {
                    using (var reader = new BinaryReader(new MemoryStream(bytes, false))) {
                        Require(reader.ReadInt32() == 40000 && reader.ReadInt32() == bytes.Length &&
                            reader.ReadInt32() == 0, "Invalid Pro S7Plus directory header.");
                        int count = reader.ReadInt32(), directory = reader.ReadInt32();
                        Require(count > 0 && directory >= 20 && directory + count * 12L == bytes.Length &&
                            (expected.Length == 0 || count == expected.Length), "Invalid S7Plus directory size.");
                        reader.BaseStream.Position = directory;
                        int next = 20;
                        for (int i = 0; i < count; ++i) {
                            int id = reader.ReadInt32(), offset = reader.ReadInt32(), size = reader.ReadInt32();
                            Require(!Values.ContainsKey(id) && (expected.Length == 0 || id == expected[i]) &&
                                offset == next && size >= 0 && size <= directory - offset, "Invalid S7Plus directory entry.");
                            var raw = new byte[size];
                            Buffer.BlockCopy(bytes, offset, raw, 0, size);
                            Values.Add(id, raw);
                            ids.Add(id);
                            next += size;
                        }
                        Require(next == directory, "Unclaimed S7Plus directory bytes.");
                    }
                }

                internal byte[] Encode() {
                    using (var stream = new MemoryStream())
                    using (var writer = new BinaryWriter(stream)) {
                        int directory = 20;
                        foreach (int id in ids) directory = checked(directory + Values[id].Length);
                        writer.Write(40000);
                        writer.Write(checked(directory + 12 * ids.Count));
                        writer.Write(0);
                        writer.Write(ids.Count);
                        writer.Write(directory);
                        foreach (int id in ids) writer.Write(Values[id]);
                        int pos = 20;
                        foreach (int id in ids) {
                            writer.Write(id);
                            writer.Write(pos);
                            writer.Write(Values[id].Length);
                            pos += Values[id].Length;
                        }
                        return stream.ToArray();
                    }
                }
            }

            static void Require(bool ok, string message) {
                if (!ok) throw new InvalidDataException(message);
            }

            readonly Directory40000 outer, inner;
            internal readonly string Cpu;
            internal readonly List<int> Indices = new List<int>();
            internal byte[] Inner { get { return outer.Values[65535]; } }
            internal byte[] Cache { get { return outer.Values[5]; } }

            static bool HasAgLinkHeader(byte[] cache) {
                return cache != null && cache.Length >= 8 && Encoding.ASCII.GetString(cache, 0, 8) == "AGLINK\0\0";
            }

            // G2 can rebuild runtime cache 5. Validate both complete trees,
            // retaining all other directory values, including the selection.
            internal static void VerifyStore(byte[] input, byte[] stored, IList<S7Channel> rows, bool emptyAllowed) {
                if (Hash(input) == Hash(stored)) return;
                var expected = new S7Payload(input,rows);
                var actual = new S7Payload(stored,rows);
                Require((emptyAllowed && rows.Count==0) || (rows.Count>0 && HasAgLinkHeader(actual.Cache) &&
                    actual.Cache.Length>8), "Invalid G2 STORE cache.");
                foreach (var item in expected.outer.Values)
                    if (item.Key != 5) Require(Hash(item.Value) == Hash(actual.outer.Values[item.Key]),
                        "G2 STORE changed retained directory entry " + item.Key);
            }

            internal S7Payload(byte[] blob, IList<S7Channel> current) {
                int length = blob.Length - 20;
                Require(length >= 20 && BitConverter.ToInt32(blob, 0) == length &&
                    BitConverter.ToInt32(blob, 4) == 2 && BitConverter.ToInt32(blob, 8) == length &&
                    BitConverter.ToInt32(blob, 12) == 0 && BitConverter.ToInt32(blob, blob.Length - 4) == 0,
                    "Expected the framed Pro G2 private configuration.");
                var body = new byte[length];
                Buffer.BlockCopy(blob, 16, body, 0, length);
                outer = new Directory40000(body, 1,5,7,9,10,11,12,99,65534,65535);
                inner = new Directory40000(Inner, 1,2,3,4);
                var projects = outer.Values[10];
                Require(projects.Length >= 13 && BitConverter.ToInt32(projects, 0) == 1 &&
                    BitConverter.ToInt32(projects, 4) == projects.Length - 12, "Expected exactly one Pro PLC.");
                Cpu = new UTF8Encoding(false, true).GetString(projects, 8, projects.Length - 12);
                byte[] indexes = outer.Values[65534];
                Require(indexes.Length == 8L + 4L * current.Count && BitConverter.ToInt32(indexes, 0) == current.Count &&
                    BitConverter.ToInt32(indexes, 4) == 4, "Invalid Pro selection count or width.");
                // Native SaveData may replace TLV 5 with one opaque byte on a zero-channel G2 device.
                // This is a stored preimage only. The empty index vector above and PLC tree still have to agree.
                bool emptyPreimage = current.Count == 0 && Cache.Length == 1;
                Require(emptyPreimage || HasAgLinkHeader(Cache), "Missing Pro AGLink cache signature.");
                var tree = ProS7TypeTree.Read(Inner, null);
                Require(tree.RootAliases.ContainsKey(Cpu), "Cached tree and Pro CPU directory differ.");
                var selected = new HashSet<int>();
                for (int i = 0; i < current.Count; ++i) {
                    int n = BitConverter.ToInt32(indexes, 8 + i * 4);
                    Require(n >= 0 && n < tree.Paths.Count && selected.Add(n) && tree.Paths[n] == current[i].Tag,
                        "Selection index and host channel differ at " + i);
                    Indices.Add(n);
                }
            }

            // The vendor rewrites the single placeholder byte across consecutive
            // zero-channel saves. Compare every other TLV byte in directory order.
            internal static bool EmptyStoreMatches(byte[] before, byte[] after) {
                var empty = new List<S7Channel>();
                var prior = new S7Payload(before, empty);
                var saved = new S7Payload(after, empty);
                if (prior.Indices.Count != 0 || saved.Indices.Count != 0) return false;
                if (Hash(before) == Hash(after)) return true;
                if (saved.Cache.Length != 1 || prior.Cpu != saved.Cpu) return false;
                var body = new byte[after.Length-20];
                Buffer.BlockCopy(after,16,body,0,body.Length);
                prior.outer.Values[5] = saved.Cache;
                return Hash(prior.outer.Encode()) == Hash(body);
            }

            // A nonempty native STORE can serialize a smaller AGLink cache. Verify
            // all remaining directory bytes, then independently parse the stored
            // cache and compare every selected symbol with the exact inner tree.
            internal static Dictionary<string,object> CheckSavedCache(string ui, byte[] before, byte[] after,
                                                                      IList<S7Channel> channels) {
                Require(channels.Count != 0, "A populated G2 selection is required.");
                var prior = new S7Payload(before,channels);
                var saved = new S7Payload(after,channels);
                var body = new byte[after.Length - 20];
                Buffer.BlockCopy(after,16,body,0,body.Length);
                Require(prior.Cpu == saved.Cpu, "STORE changed PLC identity.");
                string originalCache = Hash(prior.Cache);
                prior.outer.Values[5] = saved.Cache;
                Require(Hash(prior.outer.Encode()) == Hash(body), "STORE changed fields outside AGLink.");
                var receipt = new Dictionary<string,object>();
                var dtos = ProS7Driver.ProbeChannels(ui,saved.Inner,receipt);
                var file = Path.Combine(Path.GetTempPath(),"mcgs-store-" + Guid.NewGuid().ToString("N") + ".aglink");
                ProS7Source.SaveNew(file,saved.Cache);
                ProS7Native.DetachedResult parsed;
                try {
                    parsed = ProS7Driver.Read(ui,null,file,null,new Dictionary<string,object>());
                } finally { File.Delete(file); }
                Require(parsed.RootAliases.Count == 1 && parsed.RootAliases.ContainsKey(saved.Cpu) &&
                        Hash(parsed.Cache) == Hash(saved.Cache), "STORE cache identity mismatch.");
                var byPath = new Dictionary<string,ProS7Native.Channel>(StringComparer.Ordinal);
                foreach (var row in parsed.Channels) byPath.Add(row.Path,row);
                for (int i = 0; i < channels.Count; ++i) {
                    var dto = dtos[saved.Indices[i]];
                    ProS7Native.Channel actual;
                    Require(dto.Path == channels[i].Tag && dto.NativeType == channels[i].Kind &&
                            byPath.TryGetValue(dto.Path,out actual) && dto.NativeType == actual.NativeType &&
                            dto.DataType == actual.DataType && dto.RwDir == actual.RwDir,
                            "STORE lost or changed a selected G2 symbol: " + channels[i].Tag);
                }
                return new Dictionary<string,object> {
                    {"configuration_before",Hash(before)}, {"configuration_after",Hash(after)},
                    {"cache_before",originalCache}, {"cache_after",Hash(saved.Cache)}, {"cpu",saved.Cpu},
                    {"checked_channels",channels.Count}, {"native_cache_verified",true}
                };
            }

            internal byte[] Build(ProS7Native.DetachedResult source, IList<S7Channel> final) {
                Require(HasAgLinkHeader(source.Cache), "Replacement requires a Pro AGLink cache.");
                var incoming = new Directory40000(source.InnerBytes);
                var parsed = ProS7TypeTree.Read(source.InnerBytes, null);
                Require(parsed.RootAliases.ContainsKey(Cpu) && parsed.Paths.Count == source.Channels.Count,
                    "Replacement requires a single matching PLC and complete native scalar set.");
                var lookup = new Dictionary<string, int>(StringComparer.Ordinal);
                for (int i = 0; i < parsed.Paths.Count; ++i) lookup.Add(parsed.Paths[i], i);
                using (var stream = new MemoryStream())
                using (var writer = new BinaryWriter(stream)) {
                    writer.Write(final.Count);
                    writer.Write(4);
                    foreach (S7Channel c in final) {
                        int index;
                        Require(lookup.TryGetValue(c.Tag, out index), "Channel absent from replacement tree: " + c.Tag);
                        writer.Write(index);
                    }
                    outer.Values[65534] = stream.ToArray();
                }
                inner.Values[3] = incoming.Values[3];
                outer.Values[65535] = inner.Encode();
                outer.Values[5] = source.Cache;
                byte[] body = outer.Encode();
                using (var stream = new MemoryStream())
                using (var writer = new BinaryWriter(stream)) {
                    writer.Write(body.Length);
                    writer.Write(2);
                    writer.Write(body.Length);
                    writer.Write(0);
                    writer.Write(body);
                    writer.Write(0);
                    var result = stream.ToArray();
                    var checkedBody = new S7Payload(result, final);
                    Require(checkedBody.Cpu == Cpu && Hash(checkedBody.Cache) == Hash(source.Cache),
                        "Pro cache postimage does not match.");
                    return result;
                }
            }
        }
    }
}
