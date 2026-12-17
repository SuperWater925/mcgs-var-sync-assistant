// SPDX-License-Identifier: AGPL-3.0-only
// Compile with the Stu source set as an isolated x86 console application.
// No editor, device module, bridge transport or vendor binary is required.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using Map = System.Collections.Generic.Dictionary<string, object>;
using Leaf = McgsInternalBridge.StuS7PlusNative.Channel;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private sealed partial class StuDocument {
            private static int assertions;
            private static bool emitReceipts;

            // Optional stdout feed for the Python client's pure receipt validators.
            private static void EmitFixture(Map report, Map request, DeviceRecord target) {
                if (!emitReceipts) return;
                var fixture = new Map { {"receipt", report}, {"options", request}, {"device", target.Value(true)} };
                string json = new System.Web.Script.Serialization.JavaScriptSerializer().Serialize(fixture);
                Console.WriteLine("fixture " + Convert.ToBase64String(Encoding.UTF8.GetBytes(json)));
            }

            private static void Expect(bool ok, string label) {
                if (!ok) throw new Exception(label);
                assertions++;
            }

            private static void Refuse(Action run, string label) {
                try { run(); }
                catch (InvalidOperationException) { assertions++; return; }
                catch (InvalidDataException) { assertions++; return; }
                throw new Exception("Accepted " + label);
            }

            private static void PutText(BinaryWriter writer, string value) {
                var utf8 = Encoding.UTF8.GetBytes(value);
                writer.Write(utf8.Length);
                writer.Write(utf8);
            }

            private static void Definition(BinaryWriter writer, string type, params string[] fields) {
                writer.Write((byte)(fields.Length == 0 ? 0 : 2));
                writer.Write(fields.Length == 0 ? 1 : 20);
                PutText(writer, type);
                PutText(writer, "");
                writer.Write(0L);
                if (fields.Length == 0) return;
                writer.Write(fields.Length / 2);
                for (int i = 0; i < fields.Length; i += 2) {
                    PutText(writer, fields[i]);
                    PutText(writer, fields[i + 1]);
                    PutText(writer, "");
                    writer.Write(0);
                }
            }

            private static byte[] SymbolTree(string left, string right, int width = 0, bool overlap = false) {
                using (var buffer = new MemoryStream())
                using (var writer = new BinaryWriter(buffer)) {
                    PutText(writer, "Tree");
                    writer.Write(width > 0 ? 6 : 5);
                    Definition(writer, "Tree", left, "CPU-02", right, "控制器甲");
                    Definition(writer, "CPU-02", overlap ? "Blocks" : "Tags", "Group");
                    Definition(writer, "控制器甲", overlap ? "Blocks" : "bLoCkS", "Group");
                    Definition(writer, "Group", overlap ? "DB.Run" : "温度", width > 0 ? "Array" : "Float");
                    Definition(writer, "Float");
                    if (width > 0) {
                        writer.Write((byte)1);
                        writer.Write(19);
                        PutText(writer, "Array");
                        PutText(writer, "");
                        writer.Write(0L);
                        PutText(writer, "Float");
                        writer.Write(1);
                        writer.Write(0);
                        writer.Write(width - 1);
                    }
                    byte[] tree = buffer.ToArray();
                    buffer.SetLength(0);
                    // An opaque future TLV before and after the tree must survive alias edits.
                    int directory = 20 + 8 + tree.Length;
                    writer.Write(40000);
                    writer.Write(directory + 36);
                    writer.Write(17);
                    writer.Write(3);
                    writer.Write(directory);
                    writer.Write(1234);
                    writer.Write(tree);
                    writer.Write(5678);
                    writer.Write(41); writer.Write(20); writer.Write(4);
                    writer.Write(3); writer.Write(24); writer.Write(tree.Length);
                    writer.Write(42); writer.Write(24 + tree.Length); writer.Write(4);
                    return buffer.ToArray();
                }
            }

            private static void ReferenceScopeChecks() {
                const string target = "Data.Rate";
                var summary = new ReferenceRecord { Path = target, Status = 2, First = "Logic.A" };
                var first = new ReferenceEdge { Source = summary.First, Target = target };
                var second = new ReferenceEdge { Source = "Logic.B", Target = target };
                var edges = new List<ReferenceEdge> { second, first };
                RequireExactConsumers(summary, edges);
                Expect(edges.Count == 2 && edges[0] == second, "consumer order changed");
                Refuse(() => RequireExactConsumers(summary, new List<ReferenceEdge> {second}), "missing first reference");
                second.Target = "Data.Peer";
                Refuse(() => RequireExactConsumers(summary, edges), "wrong destination");
                summary.Status = 0;
                summary.First = String.Empty;
                Refuse(() => RequireExactConsumers(summary, edges), "inconsistent zero references");
                RequireExactConsumers(summary, new List<ReferenceEdge>());
                Expect(ValidStuName(new string('测', 256)) && !ValidStuName(new string('测', 257)), "rename unit budget");
            }

            private static void TreeChecks() {
                byte[] inner = SymbolTree("Line", "Line.二");
                var tree = S7PlusTypeTree.Read(inner, null);
                Expect(inner.SequenceEqual(tree.Inner), "unchanged tree round trip");
                var sameSize = S7PlusTypeTree.Read(inner, new Dictionary<string, string> {{"CPU-02", "Area"}});
                Expect(sameSize.Inner.Length == inner.Length && !sameSize.Inner.SequenceEqual(inner) &&
                    S7PlusTypeTree.Read(sameSize.Inner, null).RootAliases["CPU-02"] == "Area", "same-sized alias change");
                var largeTree = SymbolTree("L", "R", 32769);
                var expanded = S7PlusTypeTree.Read(largeTree, null);
                Expect(expanded.Paths.Count == 65538 && expanded.Paths[65537] == "R.bLoCkS.温度[32768]", "large tree");
                var rootsOnly = S7PlusTypeTree.Read(largeTree, null, null, null, false);
                Expect(rootsOnly.Paths.Count == 0 && rootsOnly.RootAliases.Count == 2, "no expansion for empty selection");
                Expect(tree.Paths.SequenceEqual(new[] { "Line.Tags.温度", "Line.二.bLoCkS.温度" }), "multiple native roots");
                Expect(tree.ProjectKeys[tree.Paths[1]] == "控制器甲", "tree root owns dotted alias");
                Expect(expanded.ProjectKeys[expanded.Paths[0]] == "CPU-02" &&
                    expanded.ProjectKeys[expanded.Paths.Last()] == "控制器甲", "array elements retain the owning root");
                Expect(S7PlusTypeTree.SelectKey(tree.RootAliases.Keys, "Unit/cpu-02") == "CPU-02", "qualified selector");
                Expect(S7PlusTypeTree.SelectKey(new[] { "CPU", "Station/CPU" }, "station/cpu") == "Station/CPU",
                    "full selector has precedence");
                Expect(S7PlusTypeTree.SelectKey(new[] { "A/CPU", "B/CPU" }, "CPU") == null, "ambiguous short key");
                Expect(S7PlusTypeTree.SelectKey(new[] { "A/CPU", "B/Other" }, "cpu") == "A/CPU", "unique short key");
                Expect(S7PlusTypeTree.SelectKey(new[] { "A/CPU" }, "B/CPU") == null, "different station");
                var aliases = new Dictionary<string, string> { {"cpu-02", "Δ.機組"}, {"控制器甲", "L-2"} };
                var moved = S7PlusTypeTree.Read(inner, aliases);
                var reread = S7PlusTypeTree.Read(moved.Inner, null);
                Expect(reread.Paths.SequenceEqual(new[] { "Δ.機組.Tags.温度", "L-2.bLoCkS.温度" }), "multi-alias rewrite");
                Expect(reread.Inner.SequenceEqual(moved.Inner) && BitConverter.ToInt32(moved.Inner, 20) == 1234 &&
                    BitConverter.ToInt32(moved.Inner, BitConverter.ToInt32(moved.Inner, 16) - 4) == 5678,
                    "unknown TLV, offsets and round trip");
                var prior = new Dictionary<string, string> { {"Old", "保留"}, {"控制器甲", "Alias.2"} };
                var renamed = S7PlusTypeTree.Read(inner, null, "CPU-02", prior);
                Expect(renamed.RootAliases["CPU-02"] == "保留" && renamed.RootAliases["控制器甲"] == "Alias.2",
                    "selected rename retains sibling alias");
                var duplicate = S7PlusTypeTree.Read(SymbolTree("Alias", "Alias"), null);
                Expect(duplicate.RootAliases.Values.SequenceEqual(new[] { "CPU-02", "控制器甲" }), "duplicate defaults disambiguated");
                Refuse(() => S7PlusTypeTree.Read(inner, null, "Missing"), "missing PLC");
                prior.Add("Another", "Other");
                Refuse(() => S7PlusTypeTree.Read(inner, null, "CPU-02", prior), "two dropped roots");
                aliases["控制器甲"] = "δ.機組";
                Refuse(() => S7PlusTypeTree.Read(inner, aliases), "explicit alias collision");
                inner[4]++;
                Refuse(() => S7PlusTypeTree.Read(inner, null), "damaged TLV size");
                string key = "Αβ-控制器_02";
                Expect(DecodeS7PlusKey(EncodeS7PlusKey(key)) == key, "UTF8 key");
                Refuse(() => DecodeS7PlusKey(new byte[] { 97, 0 }), "embedded NUL");
            }

            private static DeviceRecord Device(string name, DeviceRecord parent, string ui = null) {
                var row = new DeviceRecord {
                    Name = name, IsTagDevice = ui != null, UiPath = ui,
                    HelperPointer = new IntPtr(1), DataTagPointer = new IntPtr(2),
                    WrapperPointer = new IntPtr(3), UiModuleHandle = new IntPtr(4)
                };
                row.SetParent(parent);
                return row;
            }

            private static ChannelRecord Current(int index, string path, string variable, int kind = 2) {
                return new ChannelRecord { ChIndex = index, TagName = path, VarName = variable,
                    VarType = kind, DataType = 1, RwDir = 2 };
            }

            private static Leaf Scalar(string path, string alias, int kind = 2, int direction = 2) {
                return new Leaf { Path = path, Alias = alias, NativeType = kind, DataType = 1, RwDir = direction };
            }

            private static void HotIdentityChecks() {
                var one = Device("PLC", Device("COM1", null), "FreeTag.ui");
                var two = Device("PLC", Device("COM2", null), "FreeTag.ui");
                var devices = new[] { one, two };
                Func<DeviceRecord, int> id = row => row == one ? 7 : 17;
                var request = new Map { {"xml_path", "synthetic.xml"}, {"device", "PLC"},
                    {"full_path", new[] {"COM2", "PLC"}}, {"parent_path", new[] {"COM2"}}, {"native_id", 17} };
                ValidateFreeTagImportOptions(request);
                var selector = DeviceSelector.Read(request);
                Refuse(() => FindFreeTagDevice(new[] {one}, selector), "wrong unique FreeTag leaf");
                Expect(FindFreeTagDevice(devices, selector, 17, id) == two, "path and ID select COM2");
                RequireFreeTagIdentity(two, two);
                Refuse(() => RequireFreeTagIdentity(two, one), "FreeTag parent changed after parsing");
                Refuse(() => FindFreeTagDevice(devices, selector, 7, id), "path and ID disagree");
                Refuse(() => FindFreeTagDevice(devices, selector, 17), "unavailable ID reader");
                var leaf = DeviceSelector.Read(new Map {{"device", "PLC"}});
                Refuse(() => FindFreeTagDevice(devices, leaf), "ambiguous leaf");
                Expect(FindFreeTagDevice(devices, leaf, 7, id) == one, "native ID disambiguation");
                request["parent_path"] = new[] {"COM1"};
                Refuse(() => FindFreeTagDevice(devices, DeviceSelector.Read(request), 17, id), "wrong parent");
                request["native_id"] = true;
                Refuse(() => ValidateFreeTagImportOptions(request), "boolean native ID");
                request["native_id"] = 17;
                request["device_row"] = 2;
                Refuse(() => ValidateFreeTagImportOptions(request), "unknown selector");

                var a = Current(5, "T0", "A");
                var ab = Current(6, "T1", "A.B");
                a.ObjId = 41;
                ab.ObjId = 42;
                two.Channels.AddRange(new[] {a, ab});
                Expect(((List<int>)two.Value(true)["channel_obj_ids"]).SequenceEqual(new[] {41, 42}),
                    "channel object IDs are aligned with native channel order");
                var variables = new Dictionary<string, VariableRecord>(StuNameComparer.Instance) {
                    {"A", new VariableRecord(new IntPtr(10), 0) { Name = "A", Id = 41, Kind = 2 }},
                    {"A.B", new VariableRecord(new IntPtr(11), 1) { Name = "A.B", Id = 42, Kind = 2 }}
                };
                var owner = "Devices.COM2.PLC";
                var exact = new ReferenceEdge { Source = owner, Target = "Data.A" };
                var dotted = new ReferenceEdge { Source = owner, Target = "Data.A.B" };
                var other = new ReferenceEdge { Source = "Devices.COM1.PLC", Target = "Data.A" };
                var screen = new ReferenceEdge { Source = "Screen.PLC", Target = "Data.A.B" };
                var graph = new List<ReferenceEdge> {exact, dotted, other, screen};
                var selected = new List<ChannelRecord> {a};
                Func<HashSet<string>> release = () => ScalarReleases(two, selected, variables,
                    new HashSet<int>(), graph.Where(e => StuDeletion.Guard.DeviceSource(e.Source, two.FullPath, false)),
                    ptr => ptr == new IntPtr(10) ? "Data.A" : "Data.A.B");
                Expect(release().SetEquals(new[] {exact.Key}), "only the exact scalar and device can be released");
                Expect(ScalarIncomingEdges(graph, "Data.A").SequenceEqual(new[] {exact, other}), "scalar incoming edges");
                Expect(ScalarIncomingEdges(graph, "Data.A.B").SequenceEqual(new[] {dotted, screen}), "dotted incoming edges");
                Expect(StuDeletion.Guard.PreservesReferences(graph.Select(e => e.Key), release(),
                    new[] {dotted.Key, other.Key, screen.Key}), "all independent edges retained");
                Expect(!StuDeletion.Guard.PreservesReferences(graph.Select(e => e.Key), release(),
                    new[] {other.Key, screen.Key}), "dotted edge loss detected");
                Expect(RenamedReferenceKeys(graph, "Data.A", "Data.C", true).SequenceEqual(new[] {
                    owner + "\0Data.C", dotted.Key, other.Source + "\0Data.C", screen.Key }), "scalar-only rename");
                Expect(RenamedReferenceKeys(graph, "Data.A", "Data.C", false).Contains(owner + "\0Data.C.B"),
                    "hierarchical rename remains separate");
                selected[0] = ab;
                Expect(release().SetEquals(new[] {dotted.Key}), "dotted scalar itself is selectable");
                selected[0] = a;
                a.ObjId = 42;
                Refuse(() => release(), "stale object ID");
                a.ObjId = 41;
                variables["A"].Kind = 4;
                Refuse(() => release(), "non-scalar cannot authorize member removal");
                variables["A"].Kind = 2;
                var shared = Current(7, "T2", "A");
                two.Channels.Add(shared);
                Expect(release().Count == 0, "surviving binding retains the owner edge");
                selected.Add(shared);
                Expect(release().SetEquals(new[] {exact.Key}), "last two bindings release one edge");
            }

            private static void OverlappingRootAndDirectionChecks() {
                var tree = S7PlusTypeTree.Read(SymbolTree("Line-A", "Line-A.Blocks", 0, true), null);
                string a = "Line-A.Blocks.DB.Run", b = "Line-A.Blocks.Blocks.DB.Run";
                Expect(tree.Paths.SequenceEqual(new[] {a, b}) && tree.ProjectKeys[a] == "CPU-02" &&
                    tree.ProjectKeys[b] == "控制器甲", "N10 same leaf belongs to actual root");
                var leaves = new List<Leaf> { Scalar(b, "Run"), Scalar(a, "Run") };
                foreach (var leaf in leaves) leaf.ProjectKey = tree.ProjectKeys[leaf.Path];
                var options = new S7PlusRequest { All = true, Aliases = tree.RootAliases };
                var before = new List<ChannelRecord>();
                var variables = new Dictionary<string, VariableRecord>();
                foreach (var path in new[] {a, b}) {
                    options.Cpu = tree.ProjectKeys[path];
                    var plan = BuildS7PlusPlan(options, leaves, before, variables);
                    Expect(plan.CanApply && plan.BlocksCount == 1 && plan.Items.Single().Leaf.Path == path,
                        "N10 import_all filters on tree root");
                    var report = new Map();
                    WriteS7PlusPlan(report, plan, new StuS7PlusNative.DetachedResult { RootAliases = tree.RootAliases });
                    var row = (Map)((List<object>)report["channels"]).Single();
                    Expect((string)row["project_key"] == options.Cpu &&
                        ((List<string>)report["selected_project_keys"]).Single() == options.Cpu,
                        "N10 receipt identifies native root");
                }
                options.All = false;
                options.Tags.Add(a, null);
                Expect(!BuildS7PlusPlan(options, leaves, before, variables).CanApply, "N10 explicit cross-CPU tag refused");
                options.Cpu = null;
                var onlyA = BuildS7PlusPlan(options, leaves, before, variables);
                Expect(SelectS7PlusProjectKey(options, onlyA, "控制器甲") == "CPU-02", "N10 selected leaf chooses owner");
                leaves[1].ProjectKey = null;
                Refuse(() => BuildS7PlusPlan(options, leaves, before, variables), "N10 missing native root");
                leaves[1].ProjectKey = tree.ProjectKeys[a];
                var old = Current(3, a, "Prior");
                old.RwDir = 0;
                before.Add(old);
                options.Directions[a] = 2;
                leaves[1].RwDir = 0;
                var denied = BuildS7PlusPlan(options, leaves, before, variables);
                Expect(!denied.CanApply && denied.Items.Count == 0 &&
                    (string)((Map)denied.Conflicts.Single())["reason"] == "requested_direction_would_change_existing_or_exceed_native",
                    "N11 RO cannot grant RW even on a retiring path");
                leaves[1].RwDir = 2;
                var changed = BuildS7PlusPlan(options, leaves, before, variables);
                Expect(changed.CanApply && changed.Items.Single().Direction == 2 && old.RwDir == 0,
                    "N11 projection can request RW without mutating old RO");
                changed.Conflicts.Add(S7PlusProblem(a, "Prior", "existing_channel_type_mismatch"));
                Expect(CanProjectS7PlusReplacement(options, changed, "CPU-02") && !changed.CanApply,
                    "F3 L approved projection still cannot publish");
                foreach (string key in new string[] { null, "", "控制器甲", "unknown" })
                    Expect(!CanProjectS7PlusReplacement(options, changed, key), "F3 L missing or wrong persisted owner");
                changed.Conflicts.Add(S7PlusProblem(a, "Prior", "tag_not_found"));
                Expect(!CanProjectS7PlusReplacement(options, changed, "CPU-02"), "F3 L non-retirement conflict");
                before.Clear();
                options.Directions[a] = 0;
                var narrowed = BuildS7PlusPlan(options, leaves, before, variables);
                Expect(narrowed.CanApply && narrowed.Add == 1 && narrowed.Items.Single().Direction == 0,
                    "N11 new path narrows native RW to RO");
            }

            private static void QualifiedDetachChecks() {
                var one = Device("PLC", Device("COM1", null), "S7Plus.ui");
                var two = Device("PLC", Device("COM2", null), "S7Plus.ui");
                var nested = Device("PLC", Device("COM2", Device("Other", null)), "S7Plus.ui");
                var spec = new Map { {"device", "PLC"}, {"full_path", two.FullPath}, {"channels", new[] {"T"}}, {"save", false} };
                StuDeletion.Request request;
                DeviceSelector selector;
                Expect(ReadDeleteRequest(DeviceChannelDeleteAction, spec, out request, out selector) == null &&
                    selector.Matches(two) && !selector.Matches(one) && !selector.Matches(nested) &&
                    request.Tags.Single() == "T", "N20 detach only exact COM2/PLC");
                Expect(FindS7PlusDevice(new[] {one, two, nested}, selector) == two, "N20 same identity on reimport");
                var removed = ChannelReceipt(two, Current(1, "T", "Old"));
                Expect(((string[])removed["full_path"]).SequenceEqual(two.FullPath), "N20 removed row carries full path");
                var slash = Device("PLC", Device("Bus/COM2", null), "S7Plus.ui");
                spec["device"] = "Bus/COM2/PLC";
                spec["full_path"] = slash.FullPath;
                Expect(ReadDeleteRequest(DeviceChannelDeleteAction, spec, out request, out selector) == null &&
                    selector.Matches(slash) && !selector.Matches(Device("PLC", Device("COM2", Device("Bus", null)), "S7Plus.ui")),
                    "N20 literal slash remains one segment");
                spec["full_path"] = "COM2/PLC";
                Expect(ReadDeleteRequest(DeviceChannelDeleteAction, spec, out request, out selector) == "bad_fields",
                    "N20 never discard malformed path");
                spec["full_path"] = two.FullPath;
                spec["save"] = true;
                Expect(ReadDeleteRequest(DeviceChannelDeleteAction, spec, out request, out selector) == "compile_and_readback_required",
                    "N20 path cannot bypass save guard");
            }

            private static void DeviceChecks() {
                var left = Device("A", null);
                var right = Device("B", null);
                var bus = Device("Bus", right);
                var a = Device("-Dev", left, "S7.plus_A.3.ui");
                var b = Device("-Dev", bus, "Family-S7+_B.UI");
                var rows = new List<DeviceRecord> { left, a, right, bus, Device("Other", bus, "Ethernet.ui") };
                var auto = DeviceSelector.Read(new Map());
                Expect(FindS7PlusDevice(rows, auto) == a, "auto-detect unique tag driver");
                rows.Add(b);
                var leaf = DeviceSelector.Read(new Map { {"device", "-dev"} });
                Refuse(() => FindS7PlusDevice(rows, leaf), "repeated device leaf");
                Refuse(() => FindS7PlusDevice(rows, auto), "ambiguous auto selection");
                var selector = DeviceSelector.Read(new Map { {"device", "b/bus/-DEV"} });
                Expect(FindS7PlusDevice(rows, selector) == b, "nested full device path");
                Expect(FindS7PlusDevice(rows, DeviceSelector.Read(new Map { {"device", "bus/-dev"} })) == b, "parent/leaf");
                Expect(rows.Count(leaf.Matches) == 2 && rows.Count(selector.Matches) == 1, "catalog path filter");
                var output = b.Value(true);
                Expect(((string[])output["full_path"]).SequenceEqual(new[] { "B", "Bus", "-Dev" }) &&
                    (string)output["parent_name"] == "Bus" && (int)output["depth"] == 2, "catalog path from actual parents");
                Expect(((string[])right.Value(false)["full_path"]).Single() == "B", "root catalog path");
                var parent = DeviceSelector.Read(new Map { {"parent_path", new[] {"B", "BUS"}} });
                Expect(rows.Count(parent.Matches) == 2 && !parent.Matches(bus), "filter direct children by parent");
                var exact = DeviceSelector.Read(new Map { {"full_path", new object[] {"a", "-DEV"}}, {"device", "-Dev"} });
                Expect(FindS7PlusDevice(rows, exact) == a, "full_path and leaf agree");
                Refuse(() => FindS7PlusDevice(rows, DeviceSelector.Read(new Map {
                    {"full_path", new[] {"A", "-Dev"}}, {"device", "B/Bus/-Dev"} })), "contradictory selectors");
                var result = new Map();
                WriteDeviceIdentity(result, b);
                Expect((string)result["device"] == "-Dev" && (string)result["device_name"] == "-Dev" &&
                    ((string[])result["full_path"]).SequenceEqual(b.FullPath), "S7Plus receipt uses native leaf name");
                var ft = Device("Drive", left, "Family_FreeTag_1.2.ui");
                rows.Add(ft);
                Expect(FindFreeTagDevice(rows, auto) == ft, "FreeTag unique auto selection");
                var other = Device("Drive", bus, "Easy_Free.Tag_2.ui");
                rows.Add(other);
                Refuse(() => FindFreeTagDevice(rows, auto), "ambiguous FreeTag auto selection");
                Refuse(() => FindFreeTagDevice(rows, DeviceSelector.Read(new Map {{"device", "drive"}})), "FreeTag leaf collision");
                var ftChoice = DeviceSelector.Read(new Map { {"device", "bus/DRIVE"} });
                Expect(FindFreeTagDevice(rows, ftChoice) == other, "FreeTag qualified name");
                Expect(FreeTagVariablePrefix(new Map { {"device", "B/Bus/Drive"} }, other) == "Drive_" &&
                    FreeTagVariablePrefix(new Map { {"var_prefix", ""} }, other) == "", "leaf prefix and explicit empty prefix");
                ValidateFreeTagImportOptions(new Map {{"device", "B/Bus/Drive"}, {"xml_path", "Tags.xml"}});
                ValidateFreeTagImportOptions(new Map {{"full_path", other.FullPath}, {"xml_path", "Tags.xml"}});
                Refuse(() => ValidateFreeTagImportOptions(new Map {{"device", "B/Bus/Drive"}}), "missing FreeTag XML");
                WriteDeviceIdentity(result, other);
                Expect((string)result["device"] == "Drive" && (string)result["device_name"] == "Drive" &&
                    ((string[])result["full_path"]).SequenceEqual(other.FullPath), "FreeTag receipt uses native leaf name");
                var split = Device("A/B", left, "S7Plus.ui");
                rows.Add(split);
                Expect(FindS7PlusDevice(rows, DeviceSelector.Read(new Map {{"device_path", new[] {"A", "A/B"}}})) == split,
                    "array path keeps slash inside a segment");
                a.Channels.Add(Current(-2, "Flag", "!Renamed", 1));
                a.Channels[0].ObjId = 2;
                a.Channels.Add(Current(10, "通讯状态", "自定义通信状态"));
                b.Channels.Add(Current(-2, "", "", 2));
                var slots = StatusSlots.Collect(rows);
                Expect(slots.Protects("!renamed") && slots.Protects("stale", 2), "real status name and ID");
                Expect(!slots.Protects("自定义通信状态", 1) && !slots.Protects("@A", 0), "user variable and low IDs");
                Expect(slots.Protects("$Builtin") && !slots.Protects("!Flag"), "real system prefix only");
                var current = new List<ChannelRecord> { a.Channels[0], a.Channels[1], Current(91, "Next", "") };
                var index = IndexS7PlusChannels(current);
                Expect(index.Count == 2 && index["nEXT"].ChIndex == 91, "sparse indices and no status in leaf index");
                VerifyS7PlusPreserved(current, new List<ChannelRecord> { current[2], current[0], current[1] }, new S7PlusPlan());
                var changed = new List<ChannelRecord>(current);
                changed[0] = Current(-2, "Flag", "");
                Refuse(() => VerifyS7PlusPreserved(current, changed, new S7PlusPlan()), "mutated status");
                changed[0] = Current(91, "Third", "");
                Refuse(() => IndexS7PlusChannels(changed), "duplicate logical index");
            }
            private static void PlanChecks(string path) {
                var leaves = new List<Leaf> {
                    Scalar("Line.Tags.A", "Value"), Scalar("Line.二.bLoCkS.B", "Value"),
                    Scalar("Line.二.bLoCkS.C", "Value"), Scalar("Line.二.UDTs.U", "Type"),
                    Scalar("Line.二.Custom.D", "Ext", 3), Scalar("Line.二.Custom.New", "Future", 4)
                };
                leaves[0].ProjectKey = "CPU-02";
                foreach (var leaf in leaves.Skip(1)) leaf.ProjectKey = "控制器甲";
                var current = new List<ChannelRecord> { Current(-2, "状态", "State", 1), Current(20, leaves[0].Path, "Prior") };
                current[1].VectorIndex = 1;
                var variables = new Dictionary<string, VariableRecord> {
                    {"Prior", new VariableRecord(IntPtr.Zero, 0) { Kind = 2, Id = 1, Name = "Prior" }}
                };
                var aliases = new Dictionary<string, string> { {"CPU-02", "Line"}, {"控制器甲", "Line.二"} };
                var first = new Map { {"tag", leaves[1].Path}, {"rw_dir", 1}, {"var_name", "@共享通信状态"} };
                var second = new Map { {"tag", leaves[2].Path}, {"rw_dir", 0}, {"var_name", "@共享通信状态"} };
                var raw = new Map { {"tags", new[] {first, second}}, {"cache_file", path}, {"import_all", false},
                    {"device", ""}, {"batch_size", 1}, {"extra_metadata", 7} };
                var options = ReadS7PlusRequest(raw, true);
                raw["device"] = "Parent/Leaf";
                var filtered = ReadS7PlusRequest(raw, false);
                var child = Device("Leaf", Device("Parent", null), "New_S7Plus.ui");
                Expect(filtered.Target.Matches(child) && ReadS7PlusRequest(raw, true).Target.Matches(child),
                    "qualified device in both plan and import");
                raw.Remove("device");
                options.Aliases = aliases;
                var plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(!options.Target.Specified && plan.CanApply && plan.Add == 2 && plan.Retained == 2, "two bindings and status retained");
                Expect(plan.Create == 1 && plan.Items[0].Create && !plan.Items[1].Create, "shared variable across batches");
                Expect(plan.Items[0].Variable == "@共享通信状态" && plan.Items[1].Variable == plan.Items[0].Variable,
                    "explicit alias preserved");
                Expect(plan.Items[0].Direction == 1 && plan.Items[1].Direction == 0, "write-only and read-only narrowing");
                Expect(SelectS7PlusProjectKey(options, plan, "") == "控制器甲", "new device project key");
                Expect(SelectS7PlusProjectKey(options, plan, "Old") == "控制器甲", "renamed device project key");
                child.Channels = current;
                var report = new Map {
                    {"ok", true}, {"read_only", true}, {"write_attempted", false}, {"native_result_may_be_partial", false},
                    {"saved", false}, {"op", S7PlusPlanAction}, {"status", "planned"}, {"operation_phase", "complete"},
                    {"apply_available", true}, {"aglink_loaded", true}, {"channels_before_count", current.Count},
                    {"cache_sha256", S7PlusSource.Sha256(File.ReadAllBytes(path))}
                };
                WriteDeviceIdentity(report, child);
                var detached = new StuS7PlusNative.DetachedResult { RootAliases = aliases };
                WriteS7PlusPlan(report, plan, detached);
                var wire = new Map(raw);
                wire["device"] = "Parent/Leaf";
                wire["skip_existing_channels"] = wire["bind_variables"] = wire["auto_create_variables"] = true;
                wire.Remove("cache_file");
                wire.Remove("extra_metadata");
                EmitFixture(report, wire, child);
                Expect((int)report["planned_variables_created"] == 1 && (int)report["selected_count"] == 2 &&
                    (int)report["existing_channels_preserved"] == current.Count, "receipt counts");
                leaves[2].NativeType = 1;
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "shared type mismatch");
                leaves[2].NativeType = 2;
                leaves[1].RwDir = 0;
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "read-only cannot grant writes");
                leaves[1].RwDir = 1;
                Expect(BuildS7PlusPlan(options, leaves, current, variables).CanApply, "native write-only accepted");
                options.Tags[leaves[1].Path] = "State";
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "status variable cannot be reused");
                options.Tags[leaves[1].Path] = "prior";
                options.Tags[leaves[2].Path] = "Prior";
                plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(plan.CanApply && plan.Create == 0 && plan.Items.All(i => i.Variable == "Prior"), "casefold existing shared owner");
                variables["Prior"].Ambiguous = true;
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "ambiguous shared owner refused");
                variables["Prior"].Ambiguous = false;
                options.Status.Add(new[] {Current(-2, "", "PRIOR")});
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "sibling status protected");
                raw["tags"] = new object[0];
                options = ReadS7PlusRequest(raw, true);
                plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(options.EmptySelection && plan.Items.Count == 0 && plan.Retained == 2 && plan.CanApply, "explicit empty plan");
                WriteS7PlusPlan(report, plan, detached);
                CompleteEmptyS7Plus(report, current, false);
                wire["tags"] = new object[0];
                EmitFixture(report, wire, child);
                Expect((string)report["status"] == "planned" && (int)report["selected_count"] == 0 &&
                    (int)report["planned_channels_added"] == 0 && (bool)report["apply_available"], "empty read-only receipt");
                CompleteEmptyS7Plus(report, current, true);
                report["op"] = S7PlusImportAction;
                EmitFixture(report, wire, child);
                Expect((string)report["status"] == "no_changes" && !(bool)report["write_attempted"] &&
                    !(bool)report["tree_published"] && !(bool)report["saved"], "empty import never writes");
                raw.Remove("import_all");
                Expect(ReadS7PlusRequest(raw, false).EmptySelection, "empty list overrides implicit import_all");
                raw.Remove("tags");
                raw["path_prefixes"] = new [] {"line.二.BLOCKS."};
                raw["var_prefix"] = "A-";
                options = ReadS7PlusRequest(raw, true);
                options.Aliases = aliases;
                plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(plan.CanApply && plan.Items.Count == 2 && plan.Items[0].Variable == "A_Value" &&
                    plan.Items[0].Variable != plan.Items[1].Variable, "case insensitive prefix and generated collision");
                options.Prefixes.Clear();
                options.Cpu = "Station/控制器甲";
                options.All = true;
                plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(plan.CanApply && plan.TagsCount == 0 && plan.BlocksCount == 2 && plan.Items.Count == 3 &&
                    plan.Warnings.Count == 1 && plan.UdtsSkipped == 1, "CPU narrowing, future group and warning");
                options.IncludeUdts = true;
                Expect(BuildS7PlusPlan(options, leaves, current, variables).Items.Count == 4, "include UDTs");
                var original = current[1];
                current[1] = Current(20, "Line.Tags.Missing", "Prior");
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "orphaned sibling");
                current[1] = original;
                options = new S7PlusRequest { Bind = true, Reuse = true, Aliases = aliases };
                options.Tags.Add(leaves[0].Path, "Prior");
                options.Directions.Add(leaves[0].Path, 1);
                plan = BuildS7PlusPlan(options, leaves, current, variables);
                Expect(plan.CanApply && plan.Items.Single().Direction == 1 && plan.Add == 0, "requested direction on existing channel");
                options.Bind = false;
                original.VarName = "$System";
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "system direction change");
                original.VarName = "Prior";
                options.Bind = true;
                options.SkipExisting = true;
                Expect(!BuildS7PlusPlan(options, leaves, current, variables).CanApply, "skip existing preserves direction");
                options.Directions.Clear();
                Expect(BuildS7PlusPlan(options, leaves, current, variables).Preserved == 1, "preserved binding count");
            }

            private static void NameChecks() {
                string boundary = new String('語', 254) + Char.ConvertFromUtf32(0x20000);
                Expect(ValidStuName(boundary) && !ValidStuName(boundary + "a"), "512 and 514 UTF16 bytes");
                Expect(!ValidStuName("$x") && !ValidStuName("\ud800") && !ValidStuName("a\0b"), "unrepresentable name");
                Expect(ValidStuName("!User") && ValidStuName("@User") && ValidStuName("通信状态"), "ordinary user names");
                Expect(S7PlusSanitizeAlias("9-Ω.温度") == "PLC_9_Ω_温度" && S7PlusSanitizeAlias("IF") == "PLC_IF",
                    "digit and keyword prefix");
                Expect(StuNameComparer.Instance.Equals("Straße", "STRASSE"), "Python-compatible Unicode fold");
                var stem = new String('字', 244) + Char.ConvertFromUtf32(0x20000) + new String('a', 50);
                var generated = S7PlusGeneratedAlias(new S7PlusRequest(), Scalar("A.B", stem),
                    new Dictionary<string, VariableRecord>(), new HashSet<string>());
                Expect(ValidStuName(generated) && generated.Length == 255, "trim leaves whole supplementary characters");
                var spec = new Map { {"native_type", 2}, {"comment", "value"} };
                MergeVariableSpec(spec, new Map { {"native_type", 2}, {"unit", "m"} });
                Expect((string)spec["unit"] == "m", "merge matching variable requests");
                Refuse(() => MergeVariableSpec(spec, new Map { {"native_type", 2}, {"comment", "another"} }), "conflicting comment");
                Refuse(() => MergeVariableSpec(spec, new Map { {"native_type", 3} }), "conflicting shared type");
            }

            private static void DataChecks() {
                var first = new Map { {"name", "!Straße"}, {"native_type", 2}, {"comment", "Text"} };
                var other = new Map { {"name", "!STRASSE"}, {"native_type", 2}, {"unit", "m"} };
                var request = new Map { {"items", new[] {first, other}}, {"save", false} };
                var legacy = new Map { {"variables", new[] {first, other}} };
                var merged = ReadVariableSpecs(request);
                Expect(merged.Count == 1 && (string)merged[0]["unit"] == "m" && !first.ContainsKey("unit"), "CLI shared data items");
                Expect(ReadVariableSpecs(legacy).Count == 1 && DataCreateStatus(false, false, false) == "all_reused",
                    "legacy data variables");
                Refuse(() => ReadVariableSpecs(new Map { {"items", new[] {first}}, {"variables", new[] {other}} }),
                    "two competing batch lists");
                Refuse(() => ReadVariableSpecs(new Map { {"items", new[] {
                    new Map { {"name", "$X"}, {"native_type", 1} } }} }), "system variable creation");
                var result = new Map { {"ok", true}, {"op", DataCreateBatchAction}, {"native_result_may_be_partial", false} };
                var records = CreateDataReceipt(result);
                var original = new VariableRecord(IntPtr.Zero, 1) {
                    Id = 1, Kind = 2, Name = "!Straße", Comment = "Text", Unit = "m", Initial = "0"
                };
                var row = new VariableCreateOutcome { Record = original, Created = false };
                records.Add(row.Value());
                result["status"] = DataCreateStatus(true, false, false);
                Expect((string)result["status"] == "already_exists" && Object.ReferenceEquals(result["items"], result["records"]),
                    "CLI reuse receipt and legacy records");
                Expect(DataCreateStatus(true, true, false) == "created_unsaved" &&
                    DataCreateStatus(true, true, true) == "created_and_saved", "save status from actual outcome");
                EmitFixture(result, request, Device("Drive", null, "S7Plus.ui"));
                var delta = new Map { {"before", new Map { {"comment", "Text"} }}, {"after", new Map { {"comment", "Updated"} }} };
                Expect(PlanVariableText(delta, original).Single().After == "Updated", "metadata-only change on low-ID user record");
                original.Comment = "Changed";
                Refuse(() => PlanVariableText(delta, original), "stale metadata preimage");
            }

            private static void CompileChecks() {
                var a = new Map { {"message", "A"}, {"object", "Page"} };
                var b = new Map { {"message", "B"}, {"object", "Page"} };
                var warn = new Map { {"severity", "warning"} };
                var report = new Map { {"ok", true}, {"errors", 2}, {"native_compile_executed", true},
                    {"diagnostics", new[] { a, b, warn }} };
                var before = S7PlusCompileErrors(report);
                report["diagnostics"] = new[] { b, a };
                Expect(NoNewS7PlusErrors(before, S7PlusCompileErrors(report)), "old diagnostics can reorder");
                report["diagnostics"] = new[] { b, b };
                Expect(!NoNewS7PlusErrors(before, S7PlusCompileErrors(report)), "new duplicate at unchanged count");
                report["errors"] = 3;
                Refuse(() => S7PlusCompileErrors(report), "incomplete diagnostics");
                report["errors"] = 0;
                Refuse(() => S7PlusCompileErrors(report), "unverified zero");
                report["native_compile_verified"] = true;
                Expect(NoNewS7PlusErrors(before, S7PlusCompileErrors(report)), "verified clean result");
            }
            private static void SourceChecks(string folder) {
                var versions = new[] {"AGLink40.dll", "AGLinkNext.dll"};
                Expect(StuS7PlusRoleBinding.SelectCompanion(versions, file => file == versions[1]) == versions[1],
                    "loaded companion before fallback");
                Expect(StuS7PlusRoleBinding.SelectCompanion(versions.Skip(1), file => false) == versions[1],
                    "new companion filename");
                Refuse(() => StuS7PlusRoleBinding.SelectCompanion(new[] {"AGLinkA.dll", "AGLinkB.dll"}, file => false),
                    "ambiguous companion");
                foreach (string suffix in new[] {".ap14", ".AP15_1", ".ap21", ".ZAP28", ".Als30_2", ".ams22"})
                    Expect(S7PlusSource.IsProjectFile("Project" + suffix), "TIA " + suffix);
                foreach (string suffix in new[] {".ap", ".ap15_", ".zip", ".ap23.bad", ".als-1"})
                    Expect(!S7PlusSource.IsProjectFile("Project" + suffix), "invalid extension " + suffix);
                int rejected = unchecked((int)0xFFFA0075u);
                Expect(S7PlusSource.NeedsCompatibilityAlias("A.ap21", rejected) &&
                    S7PlusSource.NeedsCompatibilityAlias("A.ALS26_1", rejected) &&
                    !S7PlusSource.NeedsCompatibilityAlias("A.ap20", rejected) &&
                    !S7PlusSource.NeedsCompatibilityAlias("A.ap21", 0) &&
                    !S7PlusSource.NeedsCompatibilityAlias("A.ap22", 7), "conditional alias retry");
                string input = Path.Combine(folder, "Demo.als23");
                string stage = Path.Combine(folder, "stage");
                Directory.CreateDirectory(stage);
                File.WriteAllText(input, "Synthetic session");
                try {
                    string copy = S7PlusSource.CopyProjectInputs(input, stage);
                    Expect(Path.GetExtension(copy) == ".als23" && File.ReadAllText(copy) == File.ReadAllText(input),
                        "first attempt uses real suffix without mandatory System folder");
                    RefuseOverwrite(input, stage);
                    Expect(File.ReadAllText(input) == "Synthetic session", "source untouched");
                } finally {
                    File.Delete(Path.Combine(stage, "project.als23"));
                    File.Delete(input);
                    Directory.Delete(stage);
                }
            }

            private static void RefuseOverwrite(string input, string stage) {
                try { S7PlusSource.CopyProjectInputs(input, stage); }
                catch (IOException) { assertions++; return; }
                throw new Exception("Overwrote an existing staged copy");
            }

            internal static int RunManagedS7Checks(bool receipts) {
                try {
                    emitReceipts = receipts;
                    Expect(IntPtr.Size == 4, "x86 runner");
                    var root = Path.Combine(Path.GetTempPath(), "StuSynthetic-" + Guid.NewGuid().ToString("N"));
                    Directory.CreateDirectory(root);
                    string cache = Path.Combine(root, "symbols.aglink");
                    try {
                        SourceChecks(root);
                        TreeChecks();
                        DeviceChecks();
                        HotIdentityChecks();
                        OverlappingRootAndDirectionChecks();
                        QualifiedDetachChecks();
                        NameChecks();
                        DataChecks();
                        ReferenceScopeChecks();
                        File.WriteAllBytes(cache, Encoding.ASCII.GetBytes("AGLINK\0\0Synthetic"));
                        PlanChecks(cache);
                        CompileChecks();
                    } finally {
                        File.Delete(cache);
                        Directory.Delete(root);
                    }
                    Console.WriteLine("Stu S7Plus managed checks passed: " + assertions);
                    return 0;
                } catch (Exception error) {
                    Console.Error.WriteLine(error.ToString());
                    return 1;
                }
            }
        }

        public static int Main(string[] args) {
            return StuDocument.RunManagedS7Checks(args.Contains("--receipts"));
        }
    }
}
