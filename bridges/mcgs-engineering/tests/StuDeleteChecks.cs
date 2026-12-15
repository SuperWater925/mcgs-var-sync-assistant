using System;
using System.Linq;
using System.Collections.Generic;
using System.Web.Script.Serialization;
using System.IO;
using McgsInternalBridge.StuDeletion;
public static class Tests {
    static List<string> names=new List<string>();
    static JavaScriptSerializer json=new JavaScriptSerializer { MaxJsonLength=64000000 };
    static void Check(string s,bool ok) {
        if(!ok) throw new Exception(s);
        names.Add(s);
    }
    static Request Data(params Channel[] cs) {
        return new Request {Variables=cs.Select(c=>new Select{Name=c.Target,Id=c.Id}).ToArray(),IncludeBindings=true};
    }
    static Request Tags(params Channel[] cs) {
        return new Request {Device=cs.Length>0?cs[0].Device:"设备0",Tags=cs.Select(c=>c.Tag).ToArray()};
    }
    static Witness Artificial(Inventory i) {
        var w=new Witness {SameSession=true,SameProject=true,ExactEngine=true,AllGuards=true,AllDevices=true,
            AllConsumers=true,Preimage=true,Fresh=true,DriverSynced=true};
        w.DeviceRows=i.Channels.GroupBy(c=>c.Device).Select(g=>new ObservedDevice{
            Device=g.Key,Complete=true,Total=g.Count(),Rows=g.Select(c=>Copy(c,c.Index)).ToArray()}).ToArray();
        var groups=i.Channels.ToLookup(c=>c.Id);
        foreach(var c in i.Channels) w.Editable.Add(c.Device);
        foreach(var v in i.Vars) {
            w.Business[v.Id]=new string[0];
            w.DeviceEdges[v.Id]=groups[v.Id].Select(c=>c.Device).Distinct().ToArray();
        }
        return w;
    }
    static Channel Copy(Channel c,int index) {
        return new Channel { Device=c.Device,Tag=c.Tag,Target=c.Target,Id=c.Id,Kind=c.Kind,Index=index,Rw=c.Rw };
    }
    // Construct expected values in a new, independent test fixture. No file or bridge operations.
    static Inventory Expected(Inventory i,Decision d,bool second) {
        var gone=new HashSet<Channel>(d.Selected);
        var ids=new HashSet<uint>(d.Scalars.Select(v=>v.Id));
        var list=new List<Channel>();
        foreach(var g in i.Channels.GroupBy(c=>c.Device)) {
            int n=0;
            foreach(var c in g.Where(c=>!gone.Contains(c))) list.Add(Copy(c,c.Status?-2:n++));
        }
        return new Inventory {Vars=i.Vars.Where(v=>!second || !ids.Contains(v.Id)).Select(v=>new Scalar { Id=v.Id, Name=v.Name, Kind=v.Kind }).ToArray(),Channels=list.ToArray()};
    }
    static bool Gate(Inventory i,Decision plan,Inventory middle,Witness fresh) {
        if(plan.Code!="model_candidate_only" || plan.Scalars.Length==0 ||
           !Guard.SameSurvivors(Expected(i,plan,false),middle) ||
           plan.Scalars.Any(v=>middle.Channels.Any(c=>c.Id==v.Id || c.Target==v.Name))) return false;
        var again=Guard.Review(middle,fresh,new Request { Variables=plan.Scalars.Select(v=>
            new Select {Name=v.Name,Id=v.Id}).ToArray() });
        return again.Code=="model_candidate_only" && again.Selected.Length==0 &&
               again.Scalars.Length==plan.Scalars.Length;
    }
    sealed class ModelReceipt {
        public bool ok, write_attempted, native_result_may_be_partial, saved;
        public Inventory snapshot;
        public EvidenceEdge[] external_references;
        public string code;
    }
    // Fault only in a detached in-memory test model. The public API never receives this receipt.
    static ModelReceipt SimulateFailure(Inventory before, Witness w, Request q, string scenario="scalar") {
        var plan=Guard.Review(before,w,q);
        var r=new ModelReceipt {ok=false,write_attempted=false,native_result_may_be_partial=false,
            saved=false,snapshot=before,external_references=plan.External,code=plan.Code};
        if(plan.Code!="model_candidate_only" || plan.Selected.Length==0 || plan.Scalars.Length==0) return r;
        r.write_attempted=true;
        r.snapshot=null;
        try {
            if(scenario=="unknown") throw new InvalidOperationException("readback_unknown");
            r.snapshot=Expected(before,plan,false);
            Witness witness=Artificial(r.snapshot);
            if(scenario=="stale") witness.Fresh=false;
            if(!Gate(before,plan,r.snapshot,witness)) throw new InvalidOperationException("readback_failed");
            throw new InvalidOperationException("fixture_before_scalar_step");
        }
        catch(InvalidOperationException ex) {
            r.native_result_may_be_partial=true;
            r.code=ex.Message;
            return r;
        }
    }
    static void Suite(string file) {
        var i=json.Deserialize<Inventory>(File.ReadAllText(file));
        string k=Path.GetFileNameWithoutExtension(file)+"/";
        var initial=json.Deserialize<Inventory>(File.ReadAllText(file));
        var w=Artificial(i);
        var users=i.Channels.Where(c=>!c.Status).ToArray();
        var status=i.Channels.Single(c=>c.Status);
        var first=users.First();
        var mid=users[users.Length/2];
        var last=users.Last();
        Check(k+"catalog",Guard.InventoryError(i)==null);
        Check(k+"offline_input_no_live_evidence",Guard.Review(i,new Witness(),Data(first)).Code=="incomplete_witness");
        Check(k+"protected_status",Guard.Review(i,w,Tags(status)).Code=="protected_channel");
        if(status.Target!="") Check(k+"protected_status_target",Guard.Review(i,w,Data(status)).Code=="status_binding");
        foreach(string n in new[]{"InputSTime","InputETime","InputUser1","InputUser2"})
            Check(k+n,Guard.Review(i,w,new Request{Variables=new[]{new Select{Name=n}}}).Code=="system_variable");
        var q=Data(first);
        q.Force=true;
        Check(k+"force",Guard.Review(i,w,q).Code=="force_referenced_not_supported_online");
        q.Force=false;q.Save=true;
        Check(k+"save",Guard.Review(i,w,q).Code=="compile_and_readback_required");
        q.Save=false;q.IncludeBindings=false;
        Check(k+"still_bound",Guard.Review(i,w,q).Code=="external_references");
        q=Data(mid); q.Variables[0].Id=first.Id;
        Check(k+"wrong_id",Guard.Review(i,w,q).Code=="variable_identity_mismatch");
        Check(k+"empty_channels",Guard.Review(i,w,Tags()).Code=="invalid_channels");
        Check(k+"empty_vars",Guard.Review(i,w,Data()).Code=="invalid_variables");
        Check(k+"duplicate_channels",Guard.Review(i,w,Tags(first,first)).Code=="invalid_channels");
        Check(k+"duplicate_vars",Guard.Review(i,w,Data(last,last)).Code=="invalid_variables");
        Check(k+"non_contiguous_tags",Guard.Review(i,w,Tags(first,mid,last)).Selected.Length==3);
        foreach(var x in new[]{first,mid,last}) {
            var plan=Guard.Review(i,w,Data(x));
            var m=Expected(i,plan,false);
            var post=Expected(i,plan,true);
            Check(k+"single_"+x.Index,plan.Selected.Length==1 && plan.Scalars.Length==1 &&
                Gate(i,plan,m,Artificial(m)) && Guard.InventoryError(post)==null &&
                post.Vars.Length==i.Vars.Length-1 && post.Channels.Length==i.Channels.Length-1);
        }
        var all=Guard.Review(i,w,Tags(users));
        var only=Expected(i,all,false);
        Check(k+"leave_status_only",all.Selected.Length==users.Length && only.Channels.Length==1 &&
            only.Channels[0].Status && only.Channels[0].Id==status.Id && only.Channels[0].Target==status.Target);
        var bare=new Inventory { Vars=i.Vars, Channels=users };
        Check(k+"no_status_full_clear_refused",Guard.Review(bare,Artificial(bare),Tags(users)).Code=="unsafe_delete_count");
        w.Business[mid.Id]=new[]{"WndUser:fixture","Prog:fixture","Recipe:fixture","Alarm:fixture"};
        var blocked=Guard.Review(i,w,Data(first,mid));
        Check(k+"external",blocked.Code=="external_references" && blocked.External.Length==4 && blocked.Selected.Length==0);
        var excluded=SimulateFailure(i,w,Data(first,mid));
        Check(k+"no_write",!excluded.write_attempted && !excluded.saved && !excluded.ok &&
            !excluded.native_result_may_be_partial && excluded.external_references.Length==4 && excluded.snapshot==i);
        var alsoBad=Data(mid,last); alsoBad.Variables[1].Id=first.Id;
        var earlier=Guard.Review(i,w,alsoBad);
        Check(k+"retains_references_on_mismatch",earlier.Code=="variable_identity_mismatch" && earlier.External.Length==4);
        var business=Guard.Review(i,w,Tags(mid));
        Check(k+"tag_external_detail",business.Code=="external_references" && business.External.Length==4 &&
            business.External.All(e=>e.name==mid.Target && e.target==mid.Target && !String.IsNullOrEmpty(e.source)));
        w.Business[mid.Id]=new string[0];
        w.AllDevices=false;
        Check(k+"opaque",Guard.Review(i,w,Data(mid)).Code=="incomplete_witness");
        w.AllDevices=true;w.DeviceEdges[mid.Id]=new[]{mid.Device,"unresolved"};
        Check(k+"hidden_edge",Guard.Review(i,w,Data(mid)).Code=="external_references");
        w.DeviceEdges[mid.Id]=new string[0];
        Check(k+"missing_edge",Guard.Review(i,w,Data(mid)).Code=="device_edge_missing");
        w.DeviceEdges[mid.Id]=new[]{mid.Device};
        var multi=Guard.Review(i,w,Data(first,mid,last));
        var middle=Expected(i,multi,false);
        var after=Expected(i,multi,true);
        var f=Artificial(middle);
        Check(k+"non_contiguous_vars",multi.Selected.Length==3 && multi.Scalars.Length==3 && Gate(i,multi,middle,f) &&
            Guard.InventoryError(after)==null && after.Vars.Length==i.Vars.Length-3 && after.Channels.Length==i.Channels.Length-3);
        Check(k+"retained_channel",!Gate(i,multi,i,w));
        f.DeviceEdges[mid.Id]=new[]{mid.Device};
        Check(k+"retained_edge",!Gate(i,multi,middle,f));
        f.DeviceEdges[mid.Id]=new string[0]; f.Fresh=false;
        Check(k+"stale_readback",!Gate(i,multi,middle,f));
        f.Fresh=true;f.DriverSynced=false;
        Check(k+"driver_unverified",!Gate(i,multi,middle,f));
        f.DriverSynced=true; f.Business[mid.Id]=new[]{"Prog:later"};
        Check(k+"late_consumer",!Gate(i,multi,middle,f));
        f.Business[mid.Id]=new string[0];
        var broken=Expected(i,multi,false);broken.Channels.Last().Rw^=1;
        Check(k+"rw_change",!Gate(i,multi,broken,f));
        var dangling=new Inventory { Vars=after.Vars, Channels=i.Channels };
        Check(k+"dangling",Guard.InventoryError(dangling)=="dangling_or_ambiguous_binding");
        Check(k+"simulated_scalar_stage_failure",Gate(i,multi,middle,f) &&
            middle.Vars.Length==i.Vars.Length && Guard.InventoryError(middle)==null &&
            multi.Scalars.All(v=>middle.Vars.Any(t=>v.Id==t.Id && v.Name==t.Name && v.Kind==t.Kind && v!=t)));
        var result=SimulateFailure(i,w,Data(first,mid,last));
        Check(k+"managed_fault_receipt",!result.ok && result.write_attempted && !result.saved &&
            result.native_result_may_be_partial && result.code=="fixture_before_scalar_step" &&
            Guard.SameSurvivors(middle,result.snapshot) && Guard.InventoryError(result.snapshot)==null);
        var tampered=Expected(i,multi,false);
        tampered.Channels.Last().Id=first.Id;
        Check(k+"id_mismatch",!Gate(i,multi,tampered,f));
        foreach(var member in typeof(Witness).GetFields().Where(p=>p.FieldType==typeof(bool))) {
            member.SetValue(w,false);
            Check(k+"requires_"+member.Name,Guard.Review(i,w,Data(first)).Code=="incomplete_witness");
            member.SetValue(w,true);
        }
        var other=Copy(first,users.Length);other.Tag="duplicate_binding";
        var shared=new Inventory { Vars=i.Vars,Channels=i.Channels.Concat(new[]{other}).ToArray() };
        var splan=Guard.Review(shared,Artificial(shared),Data(first));
        Check(k+"shared_same_device",splan.Selected.Length==2 && splan.Scalars.Length==1);
        var sw1=Artificial(shared);
        Check(k+"shared_omitted_same_device",Guard.Review(i,sw1,Data(first)).Code=="row_witness_incomplete");
        Check(k+"shared_tag_uncovered",Guard.Review(shared,sw1,Tags(first)).Code=="external_references");
        Check(k+"shared_tag_covered",Guard.Review(shared,sw1,Tags(first,other)).Selected.Length==2);
        var unexpanded=Artificial(i);unexpanded.DeviceRows[0].Complete=false;
        Check(k+"unexpanded_device",Guard.Review(i,unexpanded,Data(first)).Code=="row_witness_incomplete");
        var uncertain=Artificial(i); uncertain.DeviceRows=uncertain.DeviceRows.Concat(uncertain.DeviceRows).ToArray();
        Check(k+"duplicate_device_identity",Guard.Review(i,uncertain,Tags(first)).Code=="row_witness_incomplete");
        var badCount=Artificial(i);badCount.DeviceRows[0].Total++;
        Check(k+"bad_device_count",Guard.Review(i,badCount,Tags(first)).Code=="row_witness_incomplete");
        var alteredRow=Artificial(i);alteredRow.DeviceRows[0].Rows.Last().Rw^=1;
        Check(k+"device_row_tampered",Guard.Review(i,alteredRow,Tags(first)).Code=="row_witness_incomplete");
        var sharedStatus=Copy(first,-2);sharedStatus.Tag="通讯状态";
        var combined=new Inventory { Vars=i.Vars, Channels=new[]{sharedStatus}.Concat(users).ToArray() };
        Check(k+"protected_alias_in_tag_request",Guard.Review(combined,Artificial(combined),Tags(first)).Code=="status_binding");
        Check(k+"protected_alias_in_data_request",Guard.Review(combined,Artificial(combined),Data(first)).Code=="status_binding");
        var unknown=SimulateFailure(i,w,Data(first),"unknown");
        Check(k+"snapshot_missing_no_claim",unknown.code=="readback_unknown" && !unknown.ok && unknown.snapshot==null &&
            unknown.write_attempted && unknown.native_result_may_be_partial && !unknown.saved);
        var stale=SimulateFailure(i,w,Data(first),"stale");
        Check(k+"stale_snapshot_blocks",stale.code=="readback_failed" && !stale.ok && stale.write_attempted &&
            stale.native_result_may_be_partial && !stale.saved && stale.snapshot.Vars.Length==i.Vars.Length);
        var survivor=Expected(i,multi,false);
        var kept=survivor.Vars.Single(t=>t.Id==mid.Id);
        kept.Name="changed_after_snapshot";
        Check(k+"unbound_survivor_rename",!Gate(i,multi,survivor,Artificial(survivor)) && mid.Target!=kept.Name);
        var drift=Expected(i,multi,true);
        drift.Vars.First(t=>t.Id==0).Id=5000000;
        Check(k+"final_survivor_id_change",!Guard.SameSurvivors(after,drift));
        var second=Copy(first,0); second.Device="other";
        var state=Copy(status,-2); state.Device="other";
        var both=new Inventory { Vars=i.Vars,Channels=shared.Channels.Concat(new[]{state,second}).ToArray() };
        var sw=Artificial(both);sw.Editable.Remove("other");
        Check(k+"shared_read_only",Guard.Review(both,sw,Data(first)).Code=="external_references");
        sw.Editable.Add("other");
        var bp=Guard.Review(both,sw,Data(first));
        var bm=Expected(both,bp,false);
        Check(k+"shared_across_devices",bp.Selected.Length==3 && bp.Scalars.Length==1 && Gate(both,bp,bm,Artificial(bm)));
        Check(k+"fixture_unchanged",Guard.SameSurvivors(initial,i) && initial.Vars.Select(v=>v.Id).SequenceEqual(i.Vars.Select(v=>v.Id)));
    }

    static Dictionary<string,object> Options(string op, object body) {
        return new Dictionary<string,object> { {"op",op},{"options",body} };
    }
    static void DispatchCheck(string label,string op,object options,string expected) {
        var data=DeleteContract.Refuse(op,Options(op,options));
        Check("dispatch/"+label,Object.Equals(data["code"],expected) &&
            Object.Equals(data["schema_valid"],expected==DeleteContract.Unavailable) &&
            new[]{"ok","executable","native_action_executed","saved","project_closed","project_reopened",
                "write_attempted","native_result_may_be_partial","automatic_retry"}.All(s=>Object.Equals(false,data[s])));
    }
    static void Requests() {
        const string tags=DeleteContract.ChannelAction, data=DeleteContract.DataAction;
        var rows=new Dictionary<string,object>{{"channels",new[]{"a","b"}},{"device","设备0"}};
        var sel=new Dictionary<string,object>{{"name","V"},{"native_id",22}};
        var vars=new Dictionary<string,object>{{"variables",new object[]{sel}},{"delete_bound_channels",true}};
        var features=new Dictionary<string,object>();
        DeleteContract.Describe(features);
        foreach(string op in new[]{tags,data}) {
            var f=(Dictionary<string,object>)features[op];
            Check("unavailable/"+op,(string)f["state"]=="unavailable" && !(bool)f["native_action_executed"]);
        }
        Check("commands/no_broad_match",!DeleteContract.Recognizes("compile") && !DeleteContract.Recognizes("") &&
            !DeleteContract.Recognizes(null) && !DeleteContract.Recognizes("device-channel-delete-all"));
        DispatchCheck("channel_valid",tags,rows,DeleteContract.Unavailable);
        DispatchCheck("vars_valid",data,vars,DeleteContract.Unavailable);
        vars["force_referenced"]=true;
        DispatchCheck("force",data,vars,"force_referenced_not_supported_online");
        vars["force_referenced"]=1;
        DispatchCheck("strict_bool",data,vars,"invalid_boolean");
        vars.Remove("force_referenced");
        vars["save"]=true;
        DispatchCheck("save",data,vars,"compile_and_readback_required");
        vars.Remove("save");
        foreach(string n in new[]{"InputSTime","InputETime","InputUser1","InputUser2"}) {
            sel["name"]=n;
            DispatchCheck(n,data,vars,"system_variable");
        }
        sel["name"]="x";
        sel["native_id"]=false; DispatchCheck("bool_id",data,vars,"invalid_id");
        sel["native_id"]=4294967295L; DispatchCheck("sentinel",data,vars,"invalid_id");
        sel["native_id"]=123;
        vars["variables"]=new object[]{sel,sel};DispatchCheck("dupe",data,vars,"duplicate_target");
        vars["variables"]=new object[0];DispatchCheck("empty",data,vars,"empty_or_invalid_list");
        rows["channels"]=new[]{"通讯状态"};DispatchCheck("status",tags,rows,"protected_channel");
        rows["channels"]=new[]{"a","A"};DispatchCheck("dupe_tag",tags,rows,"duplicate_target");
        rows["channels"]=new[]{"bad\0name"};DispatchCheck("nul",tags,rows,"bad_name");
        rows["unknown"]=true; DispatchCheck("extra",tags,rows,"bad_fields");
        DispatchCheck("missing",tags,null,"bad_fields");
    }
    static void ManagedTests(string file) {
        var i=json.Deserialize<Inventory>(File.ReadAllText(file));
        string k=Path.GetFileNameWithoutExtension(file)+"/managed/";
        var users=i.Channels.Where(c=>!c.Status).ToArray();
        var status=i.Channels.Single(c=>c.Status);
        var first=users.First(); var last=users.Last(); var mid=users[users.Length/2];
        var three=new[]{first,mid,last};
        var combos=new[]{new[]{first},new[]{mid},new[]{last},three,users};
        int label=0;
        foreach(var requested in combos) {
            var ids=new HashSet<uint>(requested.Select(c=>c.Id));
            var specs=new Dictionary<string,object> {
                {"variables", requested.Select(c=>new Dictionary<string,object>{{"name",c.Target},{"native_id",(long)c.Id}}).ToArray()},
                {"delete_bound_channels",true} };
            Request q;
            Check(k+"parse_"+label,DeleteContract.Parse(DeleteContract.DataAction,specs,out q)==null);
            var db=new ManagedCatalog(i);
            var r=db.Apply(q,Artificial);
            var got=db.Read();
            var expectedUsers=users.Where(c=>!ids.Contains(c.Id)).ToArray();
            Check(k+"apply_"+label,r.Completed && r.CatalogChanged && !r.Partial && !r.NativeActionExecuted &&
                !r.Saved && r.ReadbackComplete && r.Code=="managed_catalog_only" &&
                r.ChannelsRemoved==requested.Length && r.ScalarsRemoved==ids.Count);
            Check(k+"stable_"+label,Guard.InventoryError(got)==null && Guard.SameSurvivors(r.Current,got) &&
                got.Vars.Select(v=>v.Id).SequenceEqual(i.Vars.Where(v=>!ids.Contains(v.Id)).Select(v=>v.Id)) &&
                got.Channels.Where(c=>!c.Status).Select(c=>c.Tag).SequenceEqual(expectedUsers.Select(c=>c.Tag)) &&
                got.Channels.Count(c=>c.Status && c.Id==status.Id && c.Target==status.Target && c.Index==-2)==1);
            r.Current.Vars[0].Name="not the stored catalog";
            Check(k+"result_isolated_"+label,db.Read().Vars[0].Name==i.Vars[0].Name);
            var only=new ManagedCatalog(i).Apply(Tags(requested),Artificial);
            Check(k+"tag_only_"+label,only.Completed && only.ChannelsRemoved==requested.Length &&
                only.ScalarsRemoved==0 && only.Current.Vars.Length==i.Vars.Length);
            label++;
        }
        var noWrite=new ManagedCatalog(i);
        var guarded=noWrite.Apply(Data(mid),v=>{
            var w=Artificial(v); w.Business[mid.Id]=new[]{"Prog:fixture","Alarm:fixture"};return w;
        });
        Check(k+"business",!guarded.Completed && !guarded.CatalogChanged && guarded.ExternalReferences.Length==2 &&
            Guard.SameSurvivors(i,noWrite.Read()));
        var wrong=Data(first);wrong.Variables[0].Id=last.Id;
        Check(k+"identity",noWrite.Apply(wrong,Artificial).Code=="variable_identity_mismatch");
        var forced=Data(mid);forced.Force=true;
        Check(k+"forced",noWrite.Apply(forced,Artificial).Code=="force_referenced_not_supported_online");
        Check(k+"status",noWrite.Apply(Tags(status),Artificial).Code=="protected_channel");
        Check(k+"empty",noWrite.Apply(Tags(),Artificial).Code=="invalid_channels");
        Check(k+"missing_readback",!noWrite.Apply(Data(mid),null).CatalogChanged);
        var s=Copy(first,users.Length);s.Tag="extra";
        var alt=Copy(first,0);alt.Device="aux";
        var state=Copy(status,-2);state.Device="aux";
        var shared=new Inventory { Vars=i.Vars, Channels=i.Channels.Concat(new[]{s,state,alt}).ToArray() };
        var share=new ManagedCatalog(shared).Apply(Data(first),Artificial);
        Check(k+"shared",share.Completed && share.ScalarsRemoved==1 && share.ChannelsRemoved==3 &&
            share.Current.Channels.Count(c=>c.Status)==2 && !share.Current.Channels.Any(c=>c.Id==first.Id));
        int count=0;
        var partial=new ManagedCatalog(i);
        var interrupted=partial.Apply(Data(three),v=>{
            if(++count==2) throw new InvalidOperationException("synthetic_observation_failure");
            return Artificial(v);
        });
        Check(k+"fault_after_channels",!interrupted.Completed && interrupted.Partial && interrupted.ChannelsRemoved==3 &&
            interrupted.ScalarsRemoved==0 && !interrupted.Saved && !interrupted.NativeActionExecuted &&
            !interrupted.ReadbackComplete && Guard.InventoryError(interrupted.Current)==null &&
            three.All(c=>interrupted.Current.Vars.Any(v=>v.Id==c.Id) && !interrupted.Current.Channels.Any(x=>x.Id==c.Id)));
        Check(k+"partial_retry_blocked",partial.Apply(Data(first),Artificial).Code=="partial_previous_batch");
        int stale=0;
        var refused=new ManagedCatalog(i).Apply(Data(first),v=>{
            var w=Artificial(v);if(++stale==2) w.DeviceEdges[first.Id]=new[]{first.Device};return w;
        });
        Check(k+"edge_remains",!refused.Completed && refused.Partial && refused.ScalarsRemoved==0);
        int late=0;
        var changed=new ManagedCatalog(i).Apply(Data(mid),v=>{
            var w=Artificial(v);if(++late==2) w.Business[mid.Id]=new[]{"Recipe:fixture"};return w;
        });
        Check(k+"new_consumer",!changed.Completed && changed.Partial && changed.ScalarsRemoved==0);
        var tagOnly=new ManagedCatalog(i);
        tagOnly.Apply(Tags(first),Artificial);
        var single=Data(first);single.IncludeBindings=false;
        var loose=tagOnly.Apply(single,Artificial);
        Check(k+"unbound_scalar",loose.Completed && loose.ScalarsRemoved==1 && loose.ChannelsRemoved==0);
        Check(k+"unchanged_input",Guard.SameSurvivors(json.Deserialize<Inventory>(File.ReadAllText(file)),i));
    }
    public static void Main(string[] args) {
        if(IntPtr.Size!=4) throw new Exception("x86 expected");
        Requests();
        foreach(var f in args) { Suite(f); ManagedTests(f); }
        Console.WriteLine(json.Serialize(new {x86=true, passed=names.Count, cases=names}));
    }
}
