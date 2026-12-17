using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;

namespace McgsInternalBridge.StuDeletion {
    // Shared request schema. The live dispatcher verifies per-action ABI
    // capabilities. A detached schema check cannot grant native access.
    public static class DeleteContract {
        public const string ChannelAction = "device-channel-delete";
        public const string DataAction = "data-delete-batch";
        public const string Unavailable = "stu_online_delete_unavailable";

        public static bool Recognizes(string op) { return op==ChannelAction || op==DataAction; }
        public static void Describe(Dictionary<string,object> features) {
            foreach(var op in new[]{ChannelAction,DataAction}) {
                // Preserve live capability evidence, including its diagnostic.
                if(features.ContainsKey(op)) continue;
                features[op]=new Dictionary<string,object> {
                    {"state","unavailable"},{"native_action_executed",false},{"reason",Unavailable}
                };
            }
        }

        private static bool Label(string s) {
            if(String.IsNullOrWhiteSpace(s) || s.Any(Char.IsControl)) return false;
            for(int n=0;n<s.Length;n++) if(Char.IsSurrogate(s[n])) {
                if(!Char.IsSurrogatePair(s,n)) return false;
                n++;
            }
            return true;
        }

        public static string Parse(string op, IDictionary<string,object> options, out Request value) {
            value=null;
            if(!Recognizes(op)) return "unknown_command";
            if(options==null) return "bad_fields";
            object v;
            foreach(var name in new[]{"save","force_referenced","delete_bound_channels"})
                if(options.TryGetValue(name,out v) && !(v is bool)) return "invalid_boolean";
            if(options.TryGetValue("force_referenced",out v) && (bool)v) return "force_referenced_not_supported_online";
            if(options.TryGetValue("save",out v) && (bool)v) return "compile_and_readback_required";
            bool tags=op==ChannelAction;
            string[] allowed=tags?new[]{"device","channels","save"}:
                new[]{"variables","save","delete_bound_channels","force_referenced"};
            if(options.Keys.Except(allowed).Any()) return "bad_fields";
            var q=new Request();
            if(tags) {
                if(!options.TryGetValue("device",out v)) return "bad_fields";
                q.Device=v as string;
                if(!Label(q.Device)) return "bad_name";
            } else q.IncludeBindings=options.TryGetValue("delete_bound_channels",out v) && (bool)v;
            if(!options.TryGetValue(tags?"channels":"variables",out v)) return "bad_fields";
            var targets=v as IList;
            if(targets==null || targets.Count==0) return "empty_or_invalid_list";
            var names=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var ids=new HashSet<uint>();
            var channels=new List<string>();
            var variables=new List<Select>();
            foreach(var target in targets) {
                if(tags) {
                    var name=target as string;
                    if(!Label(name)) return "bad_name";
                    if(!names.Add(name)) return "duplicate_target";
                    channels.Add(name);
                } else {
                    var item=target as IDictionary<string,object>;
                    if(item==null || item.Keys.Except(new[]{"name","native_id"}).Any() ||
                       !item.TryGetValue("name",out v)) return "bad_fields";
                    var s=new Select { Name=v as string };
                    if(!Label(s.Name)) return "bad_name";
                    if(Guard.IsSystem(s.Name)) return "system_variable";
                    if(!names.Add(s.Name)) return "duplicate_target";
                    if(item.TryGetValue("native_id",out v)) {
                        if(!(v is int || v is long || v is uint)) return "invalid_id";
                        long id=Convert.ToInt64(v);
                        if(id<0 || id>=uint.MaxValue) return "invalid_id";
                        if(!ids.Add((uint)id)) return "duplicate_target";
                        s.Id=(uint)id;
                    }
                    variables.Add(s);
                }
            }
            if(tags) q.Tags=channels.ToArray(); else q.Variables=variables.ToArray();
            value=q;
            return null;
        }

        public static Dictionary<string,object> Refuse(string op,Dictionary<string,object> request) {
            object options;
            request.TryGetValue("options",out options);
            Request ignored;
            string code=Parse(op,options as IDictionary<string,object>,out ignored);
            return new Dictionary<string,object> {
                {"op",op},{"family","stu"},{"ok",false},{"code",code??Unavailable},{"status","preflight_refused"},
                {"schema_valid",code==null},{"executable",false},{"read_only",true},
                {"native_action_executed",false},{"write_attempted",false},{"native_result_may_be_partial",false},
                {"saved",false},{"project_closed",false},{"project_reopened",false},{"automatic_retry",false}
            };
        }
    }
}
