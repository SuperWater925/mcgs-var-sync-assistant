// x86, managed-only contract checks. No native host or editor calls.
using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using Row = System.Collections.Generic.Dictionary<string, object>;

static class ProS7ManagedChecks {
    const BindingFlags Flags = BindingFlags.NonPublic | BindingFlags.Public |
                               BindingFlags.Instance | BindingFlags.Static;
    static Assembly engine;
    static int assertions;
    static Type T(string name) {
        return engine.GetType("McgsInternalBridge." +
            (name.StartsWith("S7") ? "NativeUsableDeviceBatch+" : "") + name, true);
    }
    static object New(string name, params object[] args) {
        return Activator.CreateInstance(T(name), Flags, null, args, null);
    }
    static IList Rows(string name) {
        return (IList)Activator.CreateInstance(typeof(List<>).MakeGenericType(T(name)));
    }
    static object Field(object item, string name) {
        return item.GetType().GetField(name, Flags).GetValue(item);
    }
    static void Set(object item, string name, object value) {
        item.GetType().GetField(name, Flags).SetValue(item, value);
    }
    static void Check(bool ok, string message) {
        if (!ok) throw new InvalidDataException(message);
        assertions++;
    }
    static void Reject(Action action) {
        try { action(); }
        catch (TargetInvocationException e) {
            if (e.InnerException is InvalidDataException) { assertions++; return; }
            throw;
        }
        throw new Exception("Invalid payload accepted");
    }
    static object DTO(string path, int kind) {
        object dto = New("ProS7Native+Channel");
        Set(dto, "Path", path);
        Set(dto, "NativeType", kind);
        Set(dto, "RwDir", 2);
        return dto;
    }
    static object ReadTree(string folder, string label, object aliases) {
        var bytes = File.ReadAllBytes(Path.Combine(folder,"multi-" + label + ".bin"));
        return T("ProS7TypeTree").GetMethod("Read",Flags).Invoke(null,new object[]{bytes,aliases,null});
    }
    static IList Channels(object tree) {
        var result = Rows("ProS7Native+Channel");
        foreach (var path in (List<string>)Field(tree,"Paths")) {
            var row = DTO(path,1);
            Set(row,"Index",result.Count);
            result.Add(row);
        }
        return result;
    }
    // Encode the same length-prefixed type records consumed by the managed
    // decoder, without a native driver, host, or external fixture directory.
    sealed class TypeWire {
        readonly MemoryStream body = new MemoryStream();
        readonly BinaryWriter types;
        int count;

        public TypeWire() { types = new BinaryWriter(body); }

        static void Text(BinaryWriter writer, string name) {
            var utf8 = System.Text.Encoding.UTF8.GetBytes(name);
            writer.Write(utf8.Length);
            writer.Write(utf8);
        }
        public void Header(byte kind, int code, string name, int size = 0, int access = 2) {
            ++count;
            types.Write(kind);
            types.Write(code);
            Text(types,name);
            Text(types,"");
            types.Write(size);
            types.Write(access);
        }
        public void Record(string name, params string[] pairs) {
            RecordWithAux(name,0,pairs);
        }
        public void RecordWithAux(string name, int auxiliary, params string[] pairs) {
            RecordLayout(name,0,2,auxiliary,pairs);
        }
        public void RecordLayout(string name, int size, int access, int auxiliary, params string[] pairs) {
            Header(2,20,name,size,access);
            types.Write(pairs.Length / 2);
            for (int i = 0; i < pairs.Length; i += 2) {
                Text(types,pairs[i]);
                Text(types,pairs[i + 1]);
                Text(types,"");
                types.Write(auxiliary);
            }
        }
        public string ArrayOf(string element, int upper, int access) {
            string name = "ARRAY [-2.." + upper + ",2..2] of " + element;
            Header(1,19,name,0,access);
            Text(types,element);
            foreach (int value in new[]{2,-2,upper,2,2}) types.Write(value);
            return name;
        }
        public object Read() {
            using (var stream = new MemoryStream())
            using (var writer = new BinaryWriter(stream)) {
                int directory = checked(20 + 4 + "MCGS_ROOT".Length + 4 + (int)body.Length);
                foreach (int value in new[]{40000,directory + 12,0,1,directory}) writer.Write(value);
                Text(writer,"MCGS_ROOT");
                writer.Write(count);
                writer.Write(body.ToArray());
                writer.Write(3);
                writer.Write(20);
                writer.Write(directory - 20);
                return T("ProS7TypeTree").GetMethod("Read",Flags).Invoke(null,
                    new object[]{stream.ToArray(),null,null});
            }
        }
    }

    static object Layout(string mode, string fault = "", bool arrayOnly = false) {
        bool compact = mode == "compact", grouped = mode == "grouped";
        const string cpu = "Cell-01", blocks = cpu + ".Blocks", udts = cpu + ".UDTs";
        var t = new TypeWire();
        t.Record("MCGS_ROOT","Line.A",cpu);
        t.Record(cpu,"Blocks",blocks,"UDTs",udts);
        string db = blocks + (grouped ? ".Zone.Area" : "") + ".State";
        string peer = blocks + (grouped ? ".Zone.Area" : "") + ".Side";
        bool nestedUdt = (grouped && fault != "flatUdt") || fault == "nestedUdt" || fault == "foreignUdt";
        string udt = fault == "foreignUdt" ? blocks + ".External.Pair" :
                     udts + (nestedUdt ? ".Lib" : "") + ".Pair";
        if (grouped) {
            if (fault == "dotted")
                t.Record(blocks,"Zone.Area",blocks+".Zone.Area","Empty",blocks+".Empty","Placeholder","");
            else {
                t.Record(blocks,"Zone",blocks+".Zone","Empty",blocks+".Empty","Placeholder","");
                if (fault == "duplicate") {
                    t.Record(blocks+".Zone","Area",blocks+".Zone.Area","State",blocks+".Zone.State");
                    t.Record(blocks+".Zone.State","Other","Word");
                } else t.RecordWithAux(blocks+".Zone",fault == "folderAux" ? 1 : 0,"Area",blocks+".Zone.Area");
            }
            t.Record(blocks+".Empty");
            if (fault == "missingPeer") t.Record(blocks+".Zone.Area","State",db);
            else if (fault == "scalarFolder") t.Record(blocks+".Zone.Area","State",db,"Side",peer,"Extra","Word");
            else t.RecordLayout(blocks+".Zone.Area",fault == "folderSize" ? 64 : 0,
                                fault == "folderAccess" ? 0 : 2,0,"State",db,"Side",peer);
            if (fault == "sharedFolder") t.Record("Unrelated","Shared",blocks+".Zone");
        } else if (compact) t.Record(blocks,"State",db);
        else t.RecordWithAux(blocks,fault == "dbEdge" ? 1 : 0,"State",db,"Side",peer);
        if (!compact && fault != "missingPeer")
            t.Record(peer,fault == "changedPeer" ? "Changed" : "Other","Word");
        if ((compact && fault != "nonemptyUdt") || fault == "undeclared") t.Record(udts);
        else if (nestedUdt) {
            t.RecordWithAux(udts,fault == "libAux" ? 1 : 0,"Lib",udts+".Lib");
            t.RecordLayout(udts+".Lib",fault == "libSize" ? 64 : 0,fault == "libAccess" ? 0 : 2,0,"Pair",udt);
        } else t.Record(udts,"Pair",udt);
        if (!compact || fault == "nonemptyUdt")
            t.RecordWithAux(udt,fault == "auxiliary" ? 1 : 0,"Value","Word");
        string live = compact ? db + (fault == "wrongPath" ? ".Other" : ".Live") : udt;
        string item = compact ? db + (fault == "wrongLower" ? ".Slots[-1][2]" : ".Slots[-2][2]") : udt;
        if (compact) {
            t.RecordWithAux(live,fault == "auxiliary" ? 1 : 0,"Value","Word");
            if (fault == "extraMember") t.Record(item,"Value","Word","Unexpected","Word");
            else t.Record(item,"Value","Word");
        }
        if (fault == "detached") {
            live = item = db + ".Lookalike";
            t.Record(item,"Value","Word");
        }
        string array = t.ArrayOf(item,fault == "bounds" ? 0 : -1,fault == "arrayAccess" ? 0 : 2);
        if (arrayOnly) t.Record(db,"Slots",array);
        else t.RecordLayout(db,fault == "dbSize" ? 64 : 0,fault == "dbAccess" ? 0 : 2,
                            fault == "instanceEdge" ? 1 : 0,"Live",live,"Slots",array);
        t.Header(0,fault == "code" ? 5 : 4,"Word",fault == "size" ? 4 : 2,fault == "access" ? 0 : 2);
        return t.Read();
    }

    static byte[] Words(params int[] words) {
        return words.SelectMany(value => BitConverter.GetBytes(value)).ToArray();
    }

    // Reload the projected tree from the real payload reader. The evidence
    // must come from TLV 5, not from a caller-assigned digest on the tree.
    static object StoredTree(object tree, byte[] cache, params string[] tags) {
        var paths = (List<string>)Field(tree,"Paths");
        var channels = Rows("S7Channel");
        foreach (var tag in tags) {
            var channel = New("S7Channel");
            Set(channel,"Tag",tag);
            channels.Add(channel);
        }
        var indices = Words(tags.Length,4).Concat(Words(tags.Select(tag => paths.IndexOf(tag)).ToArray())).ToArray();
        var ids = new[]{5,10,65534,65535};
        var entries = new[]{cache,Words(1,0,1),indices,(byte[])Field(tree,"Inner")};
        int directory = 20 + entries.Sum(x => x.Length);
        int size = directory + ids.Length * 12;
        using (var stream = new MemoryStream())
        using (var writer = new BinaryWriter(stream)) {
            writer.Write(Words(size,2,size,0,40000,size,0,ids.Length,directory));
            foreach (var data in entries) writer.Write(data);
            int offset = 20;
            for (int i = 0; i < entries.Length; ++i) {
                writer.Write(Words(ids[i],offset,entries[i].Length));
                offset += entries[i].Length;
            }
            writer.Write(0);
            return Field(New("S7Payload",stream.ToArray(),channels),"Tree");
        }
    }

    static void CheckCacheLayouts() {
        var decoded = T("ProS7TypeTree").GetMethod("AlignDecoded",Flags);
        var strict = T("ProS7TypeTree").GetMethod("AlignTo",Flags);
        var verify = T("ProS7TypeTree").GetMethod("VerifyChannels",Flags);
        var saved = System.Text.Encoding.ASCII.GetBytes("AGLINK\0\0saved");
        var replacement = System.Text.Encoding.ASCII.GetBytes("AGLINK\0\0replacement");
        const string live = "Line.A.Blocks.State.Live.Value", item = "Line.A.Blocks.State.Slots[-2][2].Value";
        var old = StoredTree(Layout("flat"),saved,live,item);
        var bound = (HashSet<string>)Field(old,"Bound");
        foreach (var error in new[]{"dbSize","dbAccess","dbEdge","instanceEdge","auxiliary","arrayAccess"}) {
            var changed = Layout("flat",error);
            Reject(() => strict.Invoke(changed,new[]{old}));
            Reject(() => decoded.Invoke(changed,new[]{old,saved}));
        }

        var compact = Layout("compact");
        var result = decoded.Invoke(compact,new[]{old,saved});
        Check(bound.IsSubsetOf((List<string>)Field(result,"Paths")), "lost compact UDT or array");
        Reject(() => strict.Invoke(compact,new[]{old}));
        Reject(() => decoded.Invoke(compact,new[]{old,replacement}));
        foreach (var error in new[]{"wrongPath","wrongLower","extraMember","bounds","size","access",
                                   "nonemptyUdt","auxiliary","code"}) {
            var bad = Layout("compact",error);
            Reject(() => decoded.Invoke(bad,new[]{old,saved}));
        }
        foreach (var error in new[]{"undeclared","foreignUdt"}) {
            var undeclared = StoredTree(Layout("flat",error),saved,live,item);
            Reject(() => decoded.Invoke(compact,new[]{undeclared,saved}));
        }
        var nested = StoredTree(Layout("flat","nestedUdt"),saved,live,item);
        var inline = decoded.Invoke(compact,new[]{nested,saved});
        Check(bound.IsSubsetOf((List<string>)Field(inline,"Paths")), "valid nested UDT declaration lost");

        var full = Layout("grouped");
        Reject(() => strict.Invoke(full,new[]{old}));
        var next = decoded.Invoke(full,new[]{old,replacement});
        var paths = (List<string>)Field(next,"Paths");
        Check(bound.IsSubsetOf(paths) && paths.Contains("Line.A.Blocks.Zone.Area.Side.Other") &&
              paths.Contains("Line.A.UDTs.Lib.Pair.Value"),"projection moved an unbound DB or declaration");
        var original = Channels(full);
        var projected = Channels(next);
        verify.Invoke(next,new[]{projected,full,original});
        Set(projected[paths.IndexOf(item)],"RwDir",0);
        Reject(() => verify.Invoke(next,new[]{projected,full,original}));
        ((HashSet<string>)Field(next,"Bound")).UnionWith(bound);
        Reject(() => decoded.Invoke(full,new[]{next,replacement}));
        var stored = StoredTree(next,replacement,live,item);
        Reject(() => decoded.Invoke(full,new[]{stored,saved}));
        var changedPeer = Layout("grouped","changedPeer");
        Reject(() => decoded.Invoke(changedPeer,new[]{stored,replacement}));
        var dotted = Layout("grouped","dotted");
        Check(((List<string>)Field(dotted,"Paths")).SequenceEqual((List<string>)Field(full,"Paths")),
              "single-segment control must expose the same scalar display paths");
        Reject(() => decoded.Invoke(dotted,new[]{stored,replacement}));
        var replay = decoded.Invoke(full,new[]{stored,replacement});
        Check(((byte[])Field(next,"Inner")).SequenceEqual((byte[])Field(replay,"Inner")),
              "a second read of the original grouped cache changed its projection");
        foreach (var error in new[]{"missingPeer","changedPeer","scalarFolder","sharedFolder",
                                   "flatUdt","bounds","size","access","detached","auxiliary","code","duplicate",
                                   "folderSize","folderAccess","folderAux","libSize","libAccess","libAux"}) {
            var bad = Layout("grouped",error);
            Reject(() => decoded.Invoke(bad,new[]{old,replacement}));
        }
        var unbound = decoded.Invoke(full,new[]{Layout("flat"),replacement});
        Check(((List<string>)Field(unbound,"Paths")).SequenceEqual((List<string>)Field(full,"Paths")),
              "unbound DB was projected");
        var onlyArray = Layout("flat","",true);
        ((HashSet<string>)Field(onlyArray,"Bound")).Add(item);
        var throughArray = decoded.Invoke(Layout("grouped","",true),new[]{onlyArray,replacement});
        Check(((List<string>)Field(throughArray,"Paths")).Contains(item),"missed array-only UDT witness");
        var lookalike = Layout("flat","detached");
        ((HashSet<string>)Field(lookalike,"Bound")).Add(live);
        Reject(() => decoded.Invoke(Layout("grouped","detached"),new[]{lookalike,replacement}));
    }

    static void RejectSameShapeNestedDbWithoutInventory(string folder, MethodInfo align) {
        var flat = ReadTree(folder,"flat",null);
        ((HashSet<string>)Field(flat,"Bound")).Add("Line-A.Blocks.DB.温度[-1]");
        var nested = ReadTree(folder,"nested",Field(flat,"RootAliases"));
        Reject(() => align.Invoke(nested,new[]{flat}));
        var decoded = T("ProS7TypeTree").GetMethod("AlignDecoded",Flags);
        Reject(() => decoded.Invoke(nested,new[]{flat,System.Text.Encoding.ASCII.GetBytes("AGLINK\0\0example")}));
    }
    static void MultiCpuAlignment(string folder) {
        var prior = ReadTree(folder,"prior",null);
        var aliases = Field(prior,"RootAliases");
        var raw = ReadTree(folder,"incoming",null);
        var align = T("ProS7TypeTree").GetMethod("AlignTo",Flags);
        var check = T("ProS7TypeTree").GetMethod("VerifyChannels",Flags);
        var next = align.Invoke(ReadTree(folder,"incoming",aliases),new[]{prior});
        var paths = (List<string>)Field(next,"Paths");
        Check(paths.Contains("Line-A.Blocks.Tags.新表.输入") && paths.Contains("Line-A.Blocks.DB.温度[0]"),
              "unbound multi-CPU group or table casing");
        Reject(() => align.Invoke(ReadTree(folder,"missing",aliases),new[]{prior}));
        var bound = (HashSet<string>)Field(prior,"Bound");
        bound.Add("Line-A.Blocks.Tags.旧表.输入");
        bound.Add("Line-A.Blocks.DB.温度[-1]");
        next = align.Invoke(ReadTree(folder,"incoming",aliases),new[]{prior});
        Check(((List<string>)Field(next,"Paths")).SequenceEqual((List<string>)Field(prior,"Paths")),
              "changed peer table identity");
        Reject(() => align.Invoke(ReadTree(folder,"rank",aliases),new[]{prior}));
        var rows = Channels(next);
        var original = Channels(raw);
        check.Invoke(next,new object[]{rows,raw,original});
        Check((string)Field(rows[7],"ProjectKey") == "Peer" && (string)Field(rows[7],"Group") == "tags",
              "raw membership not retained");
        Set(original[7],"RwDir",0);
        Reject(() => check.Invoke(next,new object[]{rows,raw,original}));
        RejectSameShapeNestedDbWithoutInventory(folder,align);
        var expanded = align.Invoke(ReadTree(folder,"expanded",aliases),new[]{prior});
        var incoming = ReadTree(folder,"expanded",null);
        var added = Channels(expanded);
        check.Invoke(expanded,new object[]{added,incoming,Channels(incoming)});
        var expandedPaths = (List<string>)Field(expanded,"Paths");
        foreach (var path in new[]{"Line-A.Blocks.Blocks.DB.New","Line-A.Blocks.Tags.旧表.Y"}) {
            int index = expandedPaths.IndexOf(path);
            Check(index >= 0 && (string)Field(added[index],"ProjectKey") == "Peer",
                  "new scalar lost its exact projected CPU or saved table");
        }
        var unit = ReadTree(folder,"unit",null);
        ((HashSet<string>)Field(unit,"Bound")).Add("Line-A.Tags.Unit-A.表一.输入");
        Reject(() => align.Invoke(ReadTree(folder,"other-unit",null),new[]{unit}));
    }
    static void Fixture(string folder) {
        if (File.Exists(Path.Combine(folder,"multi-prior.bin"))) MultiCpuAlignment(folder);
        string peer = Path.Combine(folder, "peer.bin");
        if (File.Exists(peer)) {
            byte[] before = File.ReadAllBytes(peer);
            byte[] after = File.ReadAllBytes(Path.Combine(folder, "peer-after.bin"));
            Check(before.Length > 0 && before.SequenceEqual(after), "peer device changed");
        }
        var rows = Rows("S7Channel");
        var vars = Rows("S7PlusVariable");
        var ids = new HashSet<int>();
        byte[] raw = File.ReadAllBytes(Path.Combine(folder, "payload.bin"));
        foreach (string line in File.ReadAllLines(Path.Combine(folder, "channels.tsv"))) {
            var cols = line.Split('\t');
            int kind = Int32.Parse(cols[1]), id = Int32.Parse(cols[2]);
            var ch = New("S7Channel");
            Set(ch, "Tag", cols[0]);
            Set(ch, "Kind", kind);
            Set(ch, "Id", id);
            Set(ch, "Variable", cols[3]);
            rows.Add(ch);
            if (id != -1 && ids.Add(id)) vars.Add(New("S7PlusVariable", cols[3], kind, id));
        }
        var payload = New("S7Payload", raw, rows);
        var tree = Field(payload, "Tree");
        var cache = (byte[])T("S7Payload").GetProperty("Cache",Flags).GetValue(payload,null);
        var spec = File.ReadAllLines(Path.Combine(folder, "identity.txt"));
        Check((string)Field(payload, "Cpu") == spec[0], "CPU");
        Check(((IDictionary)Field(tree, "RootAliases"))[spec[0]].Equals(spec[1]), "alias");
        Check((bool)Field(payload, "InferredCpu") == Boolean.Parse(spec[2]), "directory");
        string incoming = Path.Combine(folder, "incoming.bin");
        if (File.Exists(incoming)) {
            var source = T("ProS7TypeTree").GetMethod("Read",Flags).Invoke(null,
                new object[]{File.ReadAllBytes(incoming), Field(tree,"RootAliases"), null});
            string paired = Path.Combine(folder,"incoming.aglink");
            if (File.Exists(paired)) {
                cache = File.ReadAllBytes(paired);
                tree = T("ProS7TypeTree").GetMethod("AlignDecoded",Flags).Invoke(source,new[]{tree,cache});
            } else tree = T("ProS7TypeTree").GetMethod("AlignTo",Flags).Invoke(source,new[]{tree});
        }
        var kinds = new Dictionary<string,int>();
        foreach (var row in rows) kinds.Add((string)Field(row,"Tag"),(int)Field(row,"Kind"));
        var dtos = Rows("ProS7Native+Channel");
        foreach (var path in (List<string>)Field(tree,"Paths")) {
            dtos.Add(DTO(path,kinds.ContainsKey(path) ? kinds[path] : 1));
        }
        var options = New("S7Options", new Row {{"target",new Row {{"device","Dev2"}}}}, false);
        Set(options, "All", false);
        var tags = (IDictionary)Field(options,"Tags");
        foreach (var path in kinds.Keys) tags.Add(path,null);
        var plan = New("S7Plan",options,dtos,rows,vars);
        Check((bool)T("S7Plan").GetProperty("Valid",Flags).GetValue(plan,null),"invalid plan");
        Check(((IList)Field(plan,"Rows")).Count == rows.Count, "dropped channel");
        Check(((IDictionary)Field(plan,"Rebind")).Count == 0, "changed shared binding");
        var detached = New("ProS7Native+DetachedResult");
        Set(detached,"InnerBytes",Field(tree,"Inner"));
        Set(detached,"Channels",dtos);
        Set(detached,"Cache",cache);
        var post = (byte[])T("S7Payload").GetMethod("Build",Flags).Invoke(payload,
            new[]{detached,Field(plan,"Final")});
        var check = New("S7Payload",post,rows);
        Check(Field(check,"Cpu").Equals(spec[0]) && Field(check,"InferredCpu").Equals(Field(payload,"InferredCpu")),
              "directory identity changed");
        if (!File.Exists(incoming)) Check(post.SequenceEqual(raw), "non-identical roundtrip");
        if (ids.Count < rows.Count && ids.Count > 0 && rows.Count == 2) {
            Set(options,"Skip",false);
            tags[Field(rows[0],"Tag")] = "Reassigned";
            var reassigned = New("S7Plan",options,dtos,rows,vars);
            Check((bool)T("S7Plan").GetProperty("Valid",Flags).GetValue(reassigned,null)
                  && ((IDictionary)Field(reassigned,"Rebind")).Count == 1,
                  "single shared binding reassignment");
            Check(Field(((IList)Field(reassigned,"Final"))[1],"Variable").Equals(Field(rows[1],"Variable")),
                  "unselected alias changed");
            tags[Field(rows[1],"Tag")] = "Reassigned";
            var shared = New("S7Plan",options,dtos,Rows("S7Channel"),Rows("S7PlusVariable"));
            Check((bool)T("S7Plan").GetProperty("Valid",Flags).GetValue(shared,null)
                  && ((IList)Field(shared,"Added")).Count == 2
                  && ((IList)Field(shared,"Created")).Count == 1,
                  "two channels must allocate one shared variable");
        }
        string original = (string)Field(rows[0],"Tag");
        Set(rows[0],"Tag","unbound");
        Reject(() => New("S7Payload",raw,rows));
        foreach (string bad in Directory.GetFiles(folder,"reject-*.bin")) {
            Set(rows[0],"Tag",original);
            Reject(() => New("S7Payload",File.ReadAllBytes(bad),rows));
        }
        Console.WriteLine("PASS selected={0} inferred={1} projected={2}",rows.Count,spec[2],File.Exists(incoming));
    }
    static void Main(string[] args) {
        engine = Assembly.LoadFile(Path.GetFullPath(args[0]));
        var matches = T("S7Options").GetMethod("MatchesDevice", Flags);
        const string uid = "Family_S7-Plus.v2.ui";
        var auto = New("S7Options", new Row {{"target", new Row()}}, false);
        var one = new object[] {new List<string>{"LAN","Cell-A"}, uid};
        var other = new object[] {new List<string>{"Bus","Cell-A"}, uid};
        Check((bool)matches.Invoke(auto, one) && (bool)matches.Invoke(auto, other), "auto selection lost candidates");
        Check(!(bool)matches.Invoke(auto, new object[]{one[0],"Other.ui"}), "auto selected another driver");
        var qualified = New("S7Options", new Row {{"target",new Row {{"device","lan/cell-a"}}}}, false);
        Check((bool)matches.Invoke(qualified, one) && !(bool)matches.Invoke(qualified, other), "parent path ignored");
        var identity = New("S7Options", new Row {{"target",new Row {{"uid",uid},{"path",one[0]}}}}, false);
        Check((bool)matches.Invoke(identity, one) && !(bool)matches.Invoke(identity, other), "wrong native identity");

        Check(IntPtr.Size == 4 && engine.GetName().ProcessorArchitecture == ProcessorArchitecture.X86,"x86");
        CheckCacheLayouts();
        foreach (int bytes in new[]{60,62,64,136,270,512,514}) {
            string name = new String('x',bytes/2);
            foreach (var method in new[]{T("S7Plan").GetMethod("ValidScalarName",Flags),
                                        T("S7PlusData").GetMethod("FitsScalarBudget",Flags)})
                Check((bool)method.Invoke(null,new object[]{name}) == (bytes <= 512),"scalar budget");
        }
        foreach (string folder in args.Skip(1)) Fixture(folder);
        Console.WriteLine("PASS assertions={0}", assertions);
    }
}
