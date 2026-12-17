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
    static void Fixture(string folder) {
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
        var spec = File.ReadAllLines(Path.Combine(folder, "identity.txt"));
        Check((string)Field(payload, "Cpu") == spec[0], "CPU");
        Check(((IDictionary)Field(tree, "RootAliases"))[spec[0]].Equals(spec[1]), "alias");
        Check((bool)Field(payload, "InferredCpu") == Boolean.Parse(spec[2]), "directory");
        string incoming = Path.Combine(folder, "incoming.bin");
        if (File.Exists(incoming)) {
            var source = T("ProS7TypeTree").GetMethod("Read",Flags).Invoke(null,
                new object[]{File.ReadAllBytes(incoming), Field(tree,"RootAliases"), null});
            tree = T("ProS7TypeTree").GetMethod("AlignTo",Flags).Invoke(source,new[]{tree});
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
        Set(detached,"Cache",T("S7Payload").GetProperty("Cache",Flags).GetValue(payload,null));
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
