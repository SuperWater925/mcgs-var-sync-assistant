// Pure managed catalog policy. Evidence is supplied independently of the requested names.
// This module never accesses a process or a project file.
using System;
using System.Collections.Generic;
using System.Linq;
namespace McgsInternalBridge.StuDeletion {

public class Scalar { public string Name; public uint Id, Kind; public bool IsSystem; }
public class Channel {
    public string Device, Tag, Target;
    public uint Id, Rw, Kind;
    public int Index;
    public bool Status { get { return Guard.IsStatusSlot(Index); } }
    public bool Bound { get { return !String.IsNullOrEmpty(Target); } }
}
public class Inventory {
    public Scalar[] Vars;
    public Channel[] Channels;
}
public class ObservedDevice {
    public string Device;
    public int Total;
    public bool Complete;
    public Channel[] Rows;
}
public class EvidenceEdge { public string name, source, target; }
public class Witness {
    public ObservedDevice[] DeviceRows;
    // Legacy input, not an approval list. Live capabilities are verified per action.
    public bool ExactEngine;
    public bool SameSession, SameProject, AllGuards, AllDevices, AllConsumers, Preimage, Fresh, DriverSynced;
    public HashSet<string> Editable = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
    public Dictionary<uint, string[]> Business = new Dictionary<uint, string[]>();
    public Dictionary<uint, string[]> DeviceEdges = new Dictionary<uint, string[]>();
}
public class Select { public string Name; public uint? Id; }
public class Request {
    public string Device;
    public string[] Tags;
    public Select[] Variables;
    public bool Force, Save, IncludeBindings;
}
public class Decision {
    public string Code;
    public EvidenceEdge[] External = new EvidenceEdge[0];
    public Channel[] Selected = new Channel[0];
    public Scalar[] Scalars = new Scalar[0];
    public bool CanRunNative { get { return false; } }
}
public static class Guard {
    public static bool IsStatusSlot(int index) { return index == -2; }
    public static bool IsSystem(string name) {
        return name!=null && name.StartsWith("$",StringComparison.Ordinal);
    }

    // A channel can be unbound while its native object ID still has the
    // host's initialization value. A named binding may legitimately use ID 0.
    static bool ValidBinding(Channel c, Dictionary<uint,Scalar> ids) {
        if(!c.Bound) return c.Target=="" && (c.Id==uint.MaxValue || c.Id==0);
        Scalar v;
        return ids.TryGetValue(c.Id,out v) && String.Equals(c.Target,v.Name,StringComparison.OrdinalIgnoreCase) &&
            (c.Kind==v.Kind || (c.Status && (c.Kind==1 || c.Kind==2) && (v.Kind==1 || v.Kind==2)));
    }

    // Register/unregister only an exact owner path. In particular, a screen
    // or a sibling with the same leaf name does not own a device binding.
    public static bool DeviceSource(string source, string[] path, bool uniqueLeaf) {
        if(String.IsNullOrEmpty(source) || path==null || path.Length==0 || path.Any(Empty)) return false;
        var parts=source.Split('.');
        for(int i=0;i<Math.Min(2,parts.Length-1);i++) {
            string scope=parts[i].Replace(" ","").Replace("_","").ToLowerInvariant();
            if(scope!="设备窗口" && scope!="設備窗口" && scope!="devicewindow" &&
               scope!="devices" && scope!="device") continue;
            string tail=String.Join(".",parts.Skip(i+1));
            return String.Equals(tail,String.Join(".",path),StringComparison.OrdinalIgnoreCase) ||
                (uniqueLeaf && String.Equals(tail,path[path.Length-1],StringComparison.OrdinalIgnoreCase));
        }
        return false;
    }
    // A graph stores one owner edge for any number of bindings on the
    // same device. Only the last detached binding releases that edge.
    public static bool PreservesReferences(IEnumerable<string> before, IEnumerable<string> removed,
                                           IEnumerable<string> after) {
        var kept=new HashSet<string>(before,StringComparer.OrdinalIgnoreCase);
        kept.ExceptWith(removed);
        var observed=new HashSet<string>(after,StringComparer.OrdinalIgnoreCase);
        return kept.IsSubsetOf(observed) && !observed.Overlaps(removed);
    }
    // The editor can display a filtered variable view. Preserve all visible
    // survivors and reject any dangling or duplicated entry after refresh.
    public static bool ValidView<T>(IEnumerable<T> before, IEnumerable<T> survivors, IEnumerable<T> after) {
        var live=new HashSet<T>(survivors);
        var visible=new HashSet<T>();
        foreach(var item in after) if(!live.Contains(item) || !visible.Add(item)) return false;
        return before.All(item=>!live.Contains(item) || visible.Contains(item));
    }
    static Decision No(string code) { return new Decision { Code=code }; }
    static bool Empty(string s) {return String.IsNullOrWhiteSpace(s) || s.Any(Char.IsControl);}
    static bool Unique(IEnumerable<string> keys) {
        var set = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        return keys.All(x=>!Empty(x) && set.Add(x));
    }
    public static string InventoryError(Inventory i) {
        if (i==null || i.Vars==null || i.Channels==null ||
            i.Vars.Any(v=>v==null || v.Id==uint.MaxValue) || i.Channels.Any(c=>c==null || Empty(c.Device)) ||
            i.Vars.Select(v=>v.Id).Distinct().Count()!=i.Vars.Length || !Unique(i.Vars.Select(v=>v.Name)))
            return "invalid_inventory";
        var ids=i.Vars.ToDictionary(v=>v.Id);
        var groups=i.Channels.GroupBy(c=>c.Device).ToArray();
        if(!Unique(groups.Select(g=>g.Key))) return "ambiguous_device";
        foreach(var group in groups) {
            var indices=new HashSet<int>();
            foreach(var c in group) {
                if(!indices.Add(c.Index) || (c.Index<0 && !c.Status)) return "bad_index";
                if(!ValidBinding(c,ids)) return "dangling_or_ambiguous_binding";
            }
        }
        return null;
    }
    public static bool RowsMatch(Inventory i, ObservedDevice[] evidence) {
        if (evidence==null || evidence.Any(e=>e==null || !e.Complete || e.Rows==null || e.Rows.Length!=e.Total) ||
            !Unique(evidence.Select(e=>e.Device))) return false;
        var groups=i.Channels.ToLookup(c=>c.Device);
        if(groups.Count!=evidence.Count(d=>d.Total>0)) return false;
        foreach(var d in evidence) {
            if(d.Total==0) continue;
            if(!groups.Contains(d.Device)) return false;
            var all=groups[d.Device].ToArray();
            if(all.Length!=d.Total || !all.Zip(d.Rows,(x,y)=>y!=null && y.Device==x.Device &&
                y.Tag==x.Tag && y.Index==x.Index && y.Id==x.Id && y.Kind==x.Kind &&
                y.Target==x.Target && y.Rw==x.Rw).All(x=>x)) return false;
        }
        return true;
    }
    public static Decision Review(Inventory i,Witness w,Request q) {
        if(q==null) return No("invalid_request");
        if(q.Force) return No("force_referenced_not_supported_online");
        if(q.Save) return No("compile_and_readback_required");
        if(w==null || !w.SameSession || !w.SameProject || !w.AllGuards ||
           w.Editable==null || w.Business==null || w.DeviceEdges==null || !w.AllDevices || !w.AllConsumers || !w.Preimage || !w.Fresh || !w.DriverSynced)
           return No("incomplete_witness");
        var error=InventoryError(i);
        if(error!=null) return No(error);
        var selected=new List<Channel>();
        var vars=new List<Scalar>();
        var refs=new List<EvidenceEdge>();
        if(!RowsMatch(i,w.DeviceRows)) return No("row_witness_incomplete");
        string fault=null;
        var byTarget=i.Channels.Where(c=>c.Bound).ToLookup(c=>c.Id);
        var targets=new Dictionary<uint,string>();
        var byName=i.Vars.ToDictionary(v=>v.Name,StringComparer.OrdinalIgnoreCase);
        var protectedIds=new HashSet<uint>(i.Vars.Where(v=>v.IsSystem || IsSystem(v.Name)).Select(v=>v.Id));
        if(q.Tags!=null && q.Variables==null) {
            if(q.Tags.Length==0 || !Unique(q.Tags) || Empty(q.Device) || q.IncludeBindings)
                return No("invalid_channels");
            var tags=i.Channels.Where(x=>String.Equals(x.Device,q.Device,StringComparison.OrdinalIgnoreCase))
                .ToLookup(c=>c.Tag,StringComparer.OrdinalIgnoreCase);
            foreach(var tag in q.Tags) {
                var hits=tags[tag].ToArray();
                if(hits.Length!=1) { fault="channel_identity_mismatch";continue; }
                var c=hits[0];
                if(c.Status || (c.Bound && protectedIds.Contains(c.Id))) {fault="protected_channel"; continue;}
                if(c.Bound && byTarget[c.Id].Any(x=>x.Status)) {fault="status_binding";continue;}
                // Detach leaves the scalar and every other consumer in place.
                // Business references block scalar removal, not a channel rebind.
                selected.Add(c);
            }
        } else if(q.Variables!=null && q.Tags==null && q.Device==null) {
            if(q.Variables.Length==0 || q.Variables.Any(v=>v==null || v.Id==uint.MaxValue) ||
               !Unique(q.Variables.Select(v=>v.Name))) return No("invalid_variables");
            foreach(var a in q.Variables) {
                if(IsSystem(a.Name)) {fault="system_variable";continue;}
                Scalar v;
                if(!byName.TryGetValue(a.Name,out v) || (a.Id.HasValue && a.Id.Value!=v.Id)) {
                    fault="variable_identity_mismatch"; continue;
                }
                if(v.IsSystem) {fault="system_variable";continue;}
                if(v.Kind<1 || v.Kind>3) {fault="not_scalar";continue;}
                targets[v.Id]=v.Name;
                vars.Add(v);
            }
        } else return No("ambiguous_request");
        foreach(var kv in targets) {
            var bound=byTarget[kv.Key].ToArray();
            if(bound.Any(c=>c.Status)) { fault="status_binding"; continue; }
            string[] edges, business;
            if(!w.Business.TryGetValue(kv.Key,out business) || business==null || business.Any(Empty)) {
                fault="unresolved_edges";
            } else foreach(var r in business)
                refs.Add(new EvidenceEdge{name=kv.Value,source=r,target=kv.Value});
            if(!w.DeviceEdges.TryGetValue(kv.Key,out edges) || edges==null || edges.Any(Empty)) {
                fault="unresolved_edges";continue;
            }
            var devices=new HashSet<string>(bound.Select(c=>c.Device),StringComparer.OrdinalIgnoreCase);
            foreach(var edge in edges.Where(x=>!devices.Contains(x)))
                refs.Add(new EvidenceEdge{name=kv.Value,source="unknown_device:"+edge,target=kv.Value});
            if(devices.Except(edges,StringComparer.OrdinalIgnoreCase).Any()) fault="device_edge_missing";
            foreach(var c in bound) {
                if(!q.IncludeBindings || !w.Editable.Contains(c.Device))
                    refs.Add(new EvidenceEdge{name=kv.Value,source=c.Device+":"+c.Tag,target=kv.Value});
                else selected.Add(c);
            }
        }
        if(fault!=null || refs.Count>0)
            return new Decision { Code=fault??"external_references",External=refs.ToArray() };
        foreach(var group in selected.GroupBy(c=>c.Device)) {
            if(!w.Editable.Contains(group.Key)) return No("device_not_editable");
        }
        return new Decision {Code="model_candidate_only",Selected=selected.ToArray(),Scalars=vars.ToArray()};
    }
    public static bool SameSurvivors(Inventory expected,Inventory observed) {
        if(InventoryError(expected)!=null || InventoryError(observed)!=null || expected.Vars.Length!=observed.Vars.Length ||
           expected.Channels.Length!=observed.Channels.Length) return false;
        var ids=observed.Vars.ToDictionary(v=>v.Id);
        foreach(var v in expected.Vars) {
            Scalar x;
            if(!ids.TryGetValue(v.Id,out x) || x.Name!=v.Name || x.Kind!=v.Kind || x.IsSystem!=v.IsSystem) return false;
        }
        return expected.Channels.Zip(observed.Channels,(c,d)=>c.Tag==d.Tag && c.Id==d.Id &&
            c.Device==d.Device && c.Index==d.Index && c.Target==d.Target && c.Rw==d.Rw &&
            c.Kind==d.Kind).All(x=>x);
    }
}
}
