// Pure managed catalog policy. Evidence is supplied independently of the requested names.
// This module never accesses a process or a project file.
using System;
using System.Collections.Generic;
using System.Linq;
namespace McgsInternalBridge.StuDeletion {

public class Scalar { public string Name; public uint Id, Kind; }
public class Channel {
    public string Device, Tag, Target;
    public uint Id, Rw, Kind;
    public int Index;
    public bool Status { get { return Index == -2 || Tag=="通讯状态"; } }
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
    public bool SameSession, SameProject, ExactEngine, AllGuards, AllDevices, AllConsumers, Preimage, Fresh, DriverSynced;
    public HashSet<string> Editable = new HashSet<string>(StringComparer.Ordinal);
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
    static readonly HashSet<string> Protected = new HashSet<string>(
        new[]{"InputSTime","InputETime","InputUser1","InputUser2"},StringComparer.OrdinalIgnoreCase);
    public static bool IsSystem(string name) { return Protected.Contains(name); }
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
        if (!Protected.All(p=>i.Vars.Any(v=>v.Name==p))) return "incomplete_system_inventory";
        var groups=i.Channels.GroupBy(c=>c.Device).ToArray();
        if (groups.Length>0 && !Unique(groups.Select(g=>g.Key))) return "ambiguous_device";
        foreach(var group in groups) {
            if(!Unique(group.Select(c=>c.Tag)) || group.Count(c=>c.Status)>1) return "ambiguous_channels";
            int n=0;
            foreach(var c in group) {
                if(c.Status && (c.Index!=-2 || c.Tag!="通讯状态")) return "uncertain_status";
                if(!c.Status && c.Index!=n++) return "bad_index";
                if(c.Status && c.Target=="" && c.Id==uint.MaxValue) continue;
                Scalar v;
                if(Empty(c.Target) || !ids.TryGetValue(c.Id,out v) || c.Target!=v.Name || c.Kind!=v.Kind)
                    return "dangling_or_ambiguous_binding";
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
        if(w==null || !w.SameSession || !w.SameProject || !w.ExactEngine || !w.AllGuards ||
           w.Editable==null || w.Business==null || w.DeviceEdges==null || !w.AllDevices || !w.AllConsumers || !w.Preimage || !w.Fresh || !w.DriverSynced)
           return No("incomplete_witness");
        var error=InventoryError(i);
        if(error!=null) return No(error);
        var selected=new List<Channel>();
        var vars=new List<Scalar>();
        var refs=new List<EvidenceEdge>();
        if(!RowsMatch(i,w.DeviceRows)) return No("row_witness_incomplete");
        string fault=null;
        var byTarget=i.Channels.ToLookup(c=>c.Id);
        var targets=new Dictionary<uint,string>();
        var byName=i.Vars.ToDictionary(v=>v.Name);
        if(q.Tags!=null && q.Variables==null) {
            if(q.Tags.Length==0 || !Unique(q.Tags) || Empty(q.Device) || q.IncludeBindings)
                return No("invalid_channels");
            var tags=i.Channels.Where(x=>x.Device==q.Device).ToDictionary(c=>c.Tag);
            foreach(var tag in q.Tags) {
                Channel c;
                if(!tags.TryGetValue(tag,out c)) { fault="channel_identity_mismatch";continue; }
                if(c.Status || Protected.Contains(c.Target)) {fault="protected_channel"; continue;}
                selected.Add(c);
                targets[c.Id]=c.Target;
            }
        } else if(q.Variables!=null && q.Tags==null && q.Device==null) {
            if(q.Variables.Length==0 || q.Variables.Any(v=>v==null || v.Id==uint.MaxValue) ||
               !Unique(q.Variables.Select(v=>v.Name))) return No("invalid_variables");
            foreach(var a in q.Variables) {
                if(Protected.Contains(a.Name)) {fault="system_variable";continue;}
                Scalar v;
                if(!byName.TryGetValue(a.Name,out v) || (a.Id.HasValue && a.Id.Value!=v.Id)) {
                    fault="variable_identity_mismatch"; continue;
                }
                if(v.Kind<1 || v.Kind>3) {fault="not_scalar";continue;}
                targets[v.Id]=v.Name;
                vars.Add(v);
            }
        } else return No("ambiguous_request");
        var included=new HashSet<Channel>(selected);
        foreach(var kv in targets) {
            var bound=byTarget[kv.Key].ToArray();
            if(bound.Any(c=>c.Status || Protected.Contains(c.Target))) { fault="status_binding"; continue; }
            string[] edges, business;
            if(!w.Business.TryGetValue(kv.Key,out business) || business==null || business.Any(Empty)) {
                fault="unresolved_edges";
            } else foreach(var r in business)
                refs.Add(new EvidenceEdge{name=kv.Value,source=r,target=kv.Value});
            if(!w.DeviceEdges.TryGetValue(kv.Key,out edges) || edges==null || edges.Any(Empty)) {
                fault="unresolved_edges";continue;
            }
            var devices=new HashSet<string>(bound.Select(c=>c.Device));
            foreach(var edge in edges.Where(x=>!devices.Contains(x)))
                refs.Add(new EvidenceEdge{name=kv.Value,source="unknown_device:"+edge,target=kv.Value});
            if(devices.Except(edges).Any()) fault="device_edge_missing";
            foreach(var c in bound) {
                if(q.Tags!=null && included.Contains(c)) continue;
                if(!q.IncludeBindings || !w.Editable.Contains(c.Device))
                    refs.Add(new EvidenceEdge{name=kv.Value,source=c.Device+":"+c.Tag,target=kv.Value});
                else selected.Add(c);
            }
        }
        if(fault!=null || refs.Count>0)
            return new Decision { Code=fault??"external_references",External=refs.ToArray() };
        foreach(var group in selected.GroupBy(c=>c.Device)) {
            if(!w.Editable.Contains(group.Key)) return No("device_not_editable");
            int n=group.Count(), total=i.Channels.Count(c=>c.Device==group.Key);
            if(n<1 || n>=total) return No("unsafe_delete_count");
        }
        return new Decision {Code="model_candidate_only",Selected=selected.ToArray(),Scalars=vars.ToArray()};
    }
    public static bool SameSurvivors(Inventory expected,Inventory observed) {
        if(InventoryError(expected)!=null || InventoryError(observed)!=null || expected.Vars.Length!=observed.Vars.Length ||
           expected.Channels.Length!=observed.Channels.Length) return false;
        var ids=observed.Vars.ToDictionary(v=>v.Id);
        foreach(var v in expected.Vars) {
            Scalar x;
            if(!ids.TryGetValue(v.Id,out x) || x.Name!=v.Name || x.Kind!=v.Kind) return false;
        }
        return expected.Channels.Zip(observed.Channels,(c,d)=>c.Tag==d.Tag && c.Id==d.Id &&
            c.Device==d.Device && c.Index==d.Index && c.Target==d.Target && c.Rw==d.Rw &&
            c.Kind==d.Kind).All(x=>x);
    }
}
}
