// Compile only with StuSerialDevice.cs and StuSerialParameters.cs. All ABI
// objects below are synthetic. The five fields use a private x86 test buffer.
using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.InteropServices;
using System.Web.Script.Serialization;
using Row = System.Collections.Generic.Dictionary<string, object>;

namespace McgsInternalBridge {
    internal sealed class StuNativeProfile {
        internal static readonly Dictionary<int, IntPtr> Pointers = new Dictionary<int, IntPtr>();
        internal Func<Type, string, object> Role;
        internal int Offset(string key) {
            switch (key) {
                case "serial_device_manager_service": return 40;
                case "serial_device_modified_service": return 44;
                case "serial_device_document_list": return 48;
                case "serial_device_children": return 52;
                case "serial_device_manager_loaded": return 56;
            }
            int index = Array.IndexOf(StuSerialParameters.Roles, key);
            EngineEntry.Require(index >= 0, "Unknown test field " + key);
            return index * 4;
        }
        internal T Bind<T>(string role) where T : class { return (T)Role(typeof(T), role); }
        internal static int Number(object value) { return (int)value; }
        internal static Row Map(object value) { return (Row)value; }
        internal static IntPtr Pointer(IntPtr array, int offset) { return Pointers[array.ToInt32() + offset]; }
        internal static byte ReadByte(IntPtr instance, int offset) { return 1; }
        internal static bool Readable(IntPtr address, int size, bool executable) {
            for (int i = 0; i < size; i += IntPtr.Size)
                if (!Pointers.ContainsKey(address.ToInt32() + i)) return false;
            return true;
        }
        internal void RequireFeature(string name) {}
        internal void CheckSlot(IntPtr instance, string name, int slot, string role) {
            if (name == "serial_device_parent") EngineEntry.Require(instance == EngineEntry.Target, "Wrong native class");
        }
        internal void CheckTable(IntPtr instance, string name) { EngineEntry.Require(instance != IntPtr.Zero, name); }
        internal string TryReadDeviceRtti(IntPtr instance, out bool ok) { ok = true; return "CDevObj"; }
    }

    public static partial class EngineEntry {
        internal static IntPtr Target;
        internal static void Require(bool value, string message) {
            if (!value) throw new InvalidOperationException(message);
        }
        private static void VerifyFeature(StuNativeProfile abi, string name) {}
        private delegate void SetNativeFlag(IntPtr instance, int flag);
        private delegate int SaveRoot(IntPtr root, IntPtr path);
        private delegate int LifecycleIsModified(IntPtr doc);
        private delegate IntPtr GetApplication();
        private static Row VerifyOpenChildrenClean(StuNativeProfile abi, IntPtr frame, LifecycleIsModified test, bool closing) {
            return new Row();
        }
        private static void CompileProject(Context context, Row check) {
            ++context.Compiles;
            check["native_compile_verified"] = check["native_compile_executed"] = true;
            check["compile_valid"] = 1;
            check["errors"] = check["compile_result"] = 0;
            check["warnings"] = 1;
            if (context.FailCheck) {
                check["errors"] = 1;
                check["native_compile_verified"] = false;
            }
            if (context.SwapChild) StuNativeProfile.Pointers[8000] = new IntPtr(3200);
            if (context.SwapPeer) StuNativeProfile.Pointers[7004] = new IntPtr(3300);
        }
        private sealed class Context {
            internal string Project = "anonymous.MCS";
            internal IntPtr Root = new IntPtr(100), App = new IntPtr(200), Manager = new IntPtr(300), Document = new IntPtr(400);
            internal IntPtr Peer = new IntPtr(2000), Bus = new IntPtr(2500), PeerChild = new IntPtr(2600);
            internal int RootDirty, DocDirty, Compiles, Saves, ChildCount = 2;
            internal bool Duplicate, Cycle, SwapChild, SwapPeer, FailCheck, FailSave, AlterOther, TopLevel;
            internal int? RequestedId;
            internal readonly StuNativeProfile Abi = new StuNativeProfile();
            internal void RequireProject() {}
            internal int Word(IntPtr instance, string field) {
                if (field == "serial_device_list_count") return 2;
                if (field == "serial_device_array_count") {
                    if (instance == IntPtr.Add(Peer, 52)) return 1;
                    return instance == IntPtr.Add(Bus, 52) ? 2 : ChildCount;
                }
                if (field == "serial_device_id") return instance == Target ? 42 : 91;
                if (field == "serial_device_binding_count") return 3;
                if (field == "document_dirty") return instance == Root ? RootDirty : DocDirty;
                if (field == "root_compile_valid") return 1;
                Require(instance == Target, "Unexpected field read");
                return Marshal.ReadInt32(Target, Abi.Offset(field));
            }
            internal string Text(IntPtr instance, string field) {
                if (field == "serial_device_driver") return "Serial.Variant";
                if (instance == Peer) return Duplicate ? (TopLevel ? "-Line" : "Bus") : "Other";
                if (instance == PeerChild) return "-Line";
                if (instance != Target && instance != Bus) return "Node";
                return instance == Bus ? "Bus" : "-Line";
            }
            internal IntPtr Ptr(IntPtr instance, string field) {
                switch (field) {
                    case "root_window_model": return new IntPtr(500);
                    case "serial_device_manager_document": case "serial_device_owner": return Document;
                    case "serial_device_list_head": return new IntPtr(600);
                    case "serial_device_list_tail": return new IntPtr(700);
                    case "serial_device_node_previous": return instance.ToInt32() == 600 ? IntPtr.Zero : new IntPtr(600);
                    case "serial_device_node_next": return instance.ToInt32() == 600 ? new IntPtr(700) :
                        Cycle ? new IntPtr(600) : IntPtr.Zero;
                    case "serial_device_node_object": return instance.ToInt32() == 600 ? Peer : TopLevel ? Target : Bus;
                    case "pointer_array_data":
                        if (instance == IntPtr.Add(Peer, 52)) return new IntPtr(6000);
                        return instance == IntPtr.Add(Bus, 52) ? new IntPtr(7000) : new IntPtr(8000);
                    case "serial_device_parent_object":
                        if (instance == PeerChild) return Peer;
                        return instance == Target && !TopLevel ? Bus : IntPtr.Zero;
                    case "lifecycle_app_main_frame": return new IntPtr(900);
                    default: throw new InvalidOperationException(field);
                }
            }
        }

        private sealed partial class StuDocument {
            private readonly Context context;
            private StuNativeProfile Abi { get { return context.Abi; } }
            private delegate IntPtr GetModuleObject(int number);
            internal StuDocument(Context ctx) {
                context = ctx;
                Abi.Role = delegate(Type type, string role) {
                    switch (role) {
                        case "get_module_object": return new GetModuleObject(delegate { return context.Manager; });
                        case "get_main_frame": return new GetApplication(delegate { return new IntPtr(900); });
                        case "serial_device_mark_modified": return new SetNativeFlag(delegate(IntPtr p, int f) { context.DocDirty = f; });
                        case "set_root_modified": return new SetNativeFlag(delegate(IntPtr p, int f) { context.RootDirty = f; });
                        case "save_serial_device_document": return new SaveSerialDeviceDocument(delegate {
                            ++context.Saves;
                            return context.FailSave ? 1 : 0;
                        });
                        case "save_root": return new SaveRoot(delegate {
                            context.RootDirty = 0;
                            if (context.AlterOther) Marshal.WriteInt32(Target, 16, 1);
                            return 1;
                        });
                        case "lifecycle_root_is_modified": return new LifecycleIsModified(delegate(IntPtr p) {
                            return context.Word(p, "document_dirty");
                        });
                        default: throw new InvalidOperationException(role);
                    }
                };
            }
        }

        private static Row Run(string field, object before, object after, int[] initial, Action<Context> arrange) {
            var ctx = new Context();
            var document = new StuDocument(ctx);
            var pointers = StuNativeProfile.Pointers;
            pointers.Clear();
            pointers[6000] = ctx.PeerChild;
            pointers[7000] = Target;
            pointers[7004] = new IntPtr(3400);
            pointers[8000] = new IntPtr(3000);
            pointers[8004] = new IntPtr(3100);
            Marshal.Copy(initial, 0, Target, initial.Length);
            arrange(ctx);
            var request = new Row { {"path", ctx.TopLevel ? new[] { "-Line" } : new[] { "bus", "-Line" }} };
            if (ctx.RequestedId.HasValue) request["native_id"] = ctx.RequestedId.Value;
            var result = new Row { {"ok", true}, {"read_only", true},
                {"op", field == null ? SerialDeviceReadAction : SerialDeviceEditAction} };
            if (field != null) {
                if (!request.ContainsKey("native_id")) request.Add("native_id", 42);
                request.Add("field", field);
                request.Add("before", before);
                request.Add("after", after);
            }
            document.ApplySerialDeviceAction((string)result["op"], request, result);
            var actual = new int[5];
            Marshal.Copy(Target, actual, 0, actual.Length);
            if (Object.Equals(result["write_attempted"], false)) {
                Require(initial.SequenceEqual(actual) && ctx.Saves == 0, "Unexpected mutation on preflight");
            } else {
                int index = Array.IndexOf(StuSerialParameters.Fields, field);
                Require(ctx.Compiles == 1 && ctx.Saves == 1 && actual[index] != initial[index], "Invalid transition");
                if (!ctx.AlterOther) {
                    actual[index] = initial[index];
                    Require(initial.SequenceEqual(actual), "Unrelated serial field changed");
                }
            }
            return result;
        }

        public static void Main() {
            Require(IntPtr.Size == 4, "Test must be x86");
            Target = Marshal.AllocHGlobal(20);
            try {
                var initial = new[] {32, 6, 1, 0, 0};
                Action<Context> none = delegate {};
                var results = new Row {
                    {"read", Run(null, null, null, initial, none)},
                    {"port", Run("port_number", 32, 257, initial, none)},
                    {"lowPort", Run("port_number", "COM32", "com1", initial, c => c.TopLevel = true)},
                    {"highPort", Run("port_number", 32, Int32.MaxValue, initial, none)},
                    {"badPort", Run("port_number", 32, 0, initial, none)},
                    {"selectId", Run(null, null, null, initial, c => {
                        c.TopLevel = true; c.Duplicate = true; c.RequestedId = 42;
                    })},
                    {"samePaths", Run("port_number", 32, 33, initial, c => c.Duplicate = true)},
                    {"manyChildren", Run("port_number", 32, 33, initial, c => {
                        c.ChildCount = 17;
                        for (int i = 2; i < c.ChildCount; ++i)
                            StuNativeProfile.Pointers[8000 + 4 * i] = new IntPtr(4000 + 4 * i);
                    })},
                    {"wrongId", Run("port_number", 32, 1, initial, c => c.RequestedId = 21)},
                    {"shortArray", Run(null, null, null, initial, c => c.ChildCount = 3)},
                    {"baud", Run("baud_rate", 9600, 115200, initial, none)},
                    {"data", Run("data_bits", 8, 7, initial, none)},
                    {"stop", Run("stop_bits", "1", "1.5", initial, none)},
                    {"parity", Run("parity", "none", "even", initial, none)},
                    {"empty", Run("baud_rate", 9600, 19200, initial, c => c.ChildCount = 0)},
                    {"unknown", Run(null, null, null, new[] {4, 81, 1, 0, 0}, none)},
                    {"unknownPeer", Run("port_number", 4, 5, new[] {4, 81, 1, 0, 0}, none)},
                    {"badCode", Run("baud_rate", 9600, 23456, initial, none)},
                    {"stale", Run("baud_rate", 19200, 9600, initial, none)},
                    {"swap", Run("baud_rate", 9600, 19200, initial, c => c.SwapChild = true)},
                    {"swapPeer", Run("baud_rate", 9600, 19200, initial, c => c.SwapPeer = true)},
                    {"checkFailed", Run("baud_rate", 9600, 19200, initial, c => c.FailCheck = true)},
                    {"dirty", Run("baud_rate", 9600, 19200, initial, c => c.RootDirty = 1)},
                    {"cycle", Run(null, null, null, initial, c => c.Cycle = true)},
                    {"duplicate", Run(null, null, null, initial, c => c.Duplicate = true)},
                    {"partial", Run("baud_rate", 9600, 19200, initial, c => c.FailSave = true)},
                    {"drift", Run("baud_rate", 9600, 19200, initial, c => c.AlterOther = true)}
                };
                var parameters = StuSerialParameters.Current();
                var options = parameters.Options();
                var transitions = new List<Row>();
                for (int i = 1; i < initial.Length; i++) {
                    string field = StuSerialParameters.Fields[i];
                    object current = parameters.Decode(i, initial[i]);
                    if (current == null) continue;
                    foreach (var option in (Row)options[field]) {
                        if (Object.Equals(current, option.Value)) continue;
                        var other = (int[])initial.Clone();
                        other[i] = Int32.Parse(option.Key);
                        transitions.Add(Run(field, current, option.Value, initial, none));
                        transitions.Add(Run(field, option.Value, current, other, none));
                    }
                }
                results["transitions"] = transitions;
                Console.WriteLine(new JavaScriptSerializer().Serialize(results));
            } finally {
                Marshal.FreeHGlobal(Target);
            }
        }
    }
}
