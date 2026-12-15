// Batch operations for a detached catalog. Nothing in this type opens or saves an MCS.
// A computed catalog must never be substituted for the editor's own readback.
using System;
using System.Collections.Generic;
using System.Linq;

namespace McgsInternalBridge.StuDeletion {
    public sealed class CatalogResult {
        public string Code { get; internal set; }
        public bool Completed { get; internal set; }
        public bool CatalogChanged { get; internal set; }
        public bool Partial { get; internal set; }
        public bool ReadbackComplete { get; internal set; }
        public bool NativeActionExecuted { get { return false; } }
        public bool Saved { get { return false; } }
        public Inventory Current { get; internal set; }
        public EvidenceEdge[] ExternalReferences { get; internal set; }
        public int ChannelsRemoved { get; internal set; }
        public int ScalarsRemoved { get; internal set; }
    }

    public sealed class ManagedCatalog {
        private readonly object gate=new object();
        private Inventory current;
        private bool busy;
        private bool stopped;

        private static Scalar Copy(Scalar s) {
            return new Scalar { Id=s.Id, Name=s.Name, Kind=s.Kind };
        }

        private static Channel Copy(Channel c, int index) {
            return new Channel { Device=c.Device, Tag=c.Tag, Index=index, Target=c.Target,
                Id=c.Id, Rw=c.Rw, Kind=c.Kind };
        }

        private static Inventory Snapshot(Inventory i) {
            return new Inventory {
                Vars=i.Vars.Select(Copy).ToArray(),
                Channels=i.Channels.Select(c=>Copy(c,c.Index)).ToArray()
            };
        }

        public ManagedCatalog(Inventory original) {
            string fault=Guard.InventoryError(original);
            if(fault!=null) throw new ArgumentException(fault);
            current=Snapshot(original);
        }

        public Inventory Read() { lock(gate) { return Snapshot(current); } }

        private static Inventory WithoutChannels(Inventory before, Decision plan) {
            var removed=new HashSet<Channel>(plan.Selected);
            var next=new Dictionary<string,int>(StringComparer.Ordinal);
            var rows=new List<Channel>();
            foreach(var c in before.Channels) {
                if(removed.Contains(c)) continue;
                if(c.Status) { rows.Add(Copy(c,c.Index)); continue; }
                int n;
                next.TryGetValue(c.Device,out n);
                rows.Add(Copy(c,n));
                next[c.Device]=n+1;
            }
            return new Inventory { Vars=before.Vars.Select(Copy).ToArray(), Channels=rows.ToArray() };
        }

        private static Inventory WithoutScalars(Inventory middle, Decision plan) {
            var ids=new HashSet<uint>(plan.Scalars.Select(v=>v.Id));
            var names=new HashSet<string>(plan.Scalars.Select(v=>v.Name),StringComparer.OrdinalIgnoreCase);
            if(middle.Channels.Any(c=>ids.Contains(c.Id) || names.Contains(c.Target)))
                throw new InvalidOperationException("remaining_device_binding");
            return new Inventory {
                Vars=middle.Vars.Where(v=>!ids.Contains(v.Id)).Select(Copy).ToArray(),
                Channels=middle.Channels.Select(c=>Copy(c,c.Index)).ToArray()
            };
        }

        private static bool Known(Witness w, Inventory i) {
            return w!=null && w.AllConsumers && w.AllDevices && w.SameSession && w.SameProject &&
                w.ExactEngine && w.AllGuards && w.Preimage && w.Fresh && w.DriverSynced &&
                w.Business!=null && w.DeviceEdges!=null && w.Editable!=null && Guard.RowsMatch(i,w.DeviceRows);
        }

        private static bool SameEdges(string[] a,string[] b) {
            return a!=null && b!=null && a.Length==b.Length &&
                a.OrderBy(x=>x,StringComparer.Ordinal).SequenceEqual(b.OrderBy(x=>x,StringComparer.Ordinal));
        }

        private static bool SurvivorsConsistent(Inventory i, Witness prior, Witness latest) {
            if(!Known(latest,i) || Guard.InventoryError(i)!=null) return false;
            var group=i.Channels.Where(c=>c.Target!="").ToLookup(c=>c.Id);
            var remaining=new HashSet<uint>(i.Vars.Select(v=>v.Id));
            if(latest.Business.Keys.Concat(latest.DeviceEdges.Keys).Any(id=>!remaining.Contains(id))) return false;
            foreach(var v in i.Vars) {
                string[] oldConsumers, consumers, devices;
                if(!prior.Business.TryGetValue(v.Id,out oldConsumers) ||
                   !latest.Business.TryGetValue(v.Id,out consumers) || !SameEdges(oldConsumers,consumers) ||
                   !latest.DeviceEdges.TryGetValue(v.Id,out devices) ||
                   !SameEdges(devices,group[v.Id].Select(c=>c.Device).Distinct().ToArray())) return false;
            }
            return true;
        }

        // observe supplies a fresh catalog witness, never a caller-controlled request property.
        // The lock serializes only this detached instance. It is not an editor transaction.
        public CatalogResult Apply(Request query, Func<Inventory,Witness> observe) {
            lock(gate) {
                if(busy || stopped || observe==null) return new CatalogResult {
                    Code=stopped?"partial_previous_batch":"observation_unavailable",
                    Current=Snapshot(current),ExternalReferences=new EvidenceEdge[0]};
                busy=true;
                var result=new CatalogResult { Code="preflight_failed",ExternalReferences=new EvidenceEdge[0] };
                try {
                    var before=Snapshot(current);
                    var proof=observe(Snapshot(before));
                    var plan=Guard.Review(before,proof,query);
                    result.Code=plan.Code;
                    result.ExternalReferences=plan.External;
                    if(plan.Code!="model_candidate_only") return result;
                    if(!SurvivorsConsistent(before,proof,proof)) {
                        result.Code="incomplete_initial_graph";return result;
                    }
                    var originalEdges=proof.Business.ToDictionary(pair=>pair.Key,pair=>pair.Value.ToArray());
                    var frozen=new Witness { Business=originalEdges };
                    if(plan.Selected.Length>0) {
                        var next=WithoutChannels(before,plan);
                        if(Guard.InventoryError(next)!=null ||
                           next.Channels.Length+plan.Selected.Length!=before.Channels.Length) {
                            result.Code="channel_projection_failed";return result;
                        }
                        current=next;
                        result.CatalogChanged=true;
                        result.ChannelsRemoved=plan.Selected.Length;
                    }
                    result.Code="channel_readback_failed";
                    var middle=Snapshot(current);
                    var fresh=observe(Snapshot(middle));
                    if(!SurvivorsConsistent(middle,frozen,fresh)) return result;
                    if(plan.Scalars.Length>0) {
                        var second=Guard.Review(middle,fresh,new Request {
                            Variables=plan.Scalars.Select(v=>new Select {Name=v.Name,Id=v.Id}).ToArray()
                        });
                        if(second.Code!="model_candidate_only" || second.Selected.Length!=0 ||
                            second.Scalars.Length!=plan.Scalars.Length) {
                            result.Code=second.Code=="model_candidate_only"?"remaining_device_binding":second.Code;
                            result.ExternalReferences=second.External;
                            return result;
                        }
                        var final=WithoutScalars(middle,plan);
                        if(Guard.InventoryError(final)!=null || final.Vars.Length+plan.Scalars.Length!=before.Vars.Length) {
                            result.Code="scalar_projection_failed";return result;
                        }
                        current=final;
                        result.ScalarsRemoved=plan.Scalars.Length;
                        result.CatalogChanged=true;
                        result.Code="scalar_readback_failed";
                        var last=observe(Snapshot(current));
                        if(!SurvivorsConsistent(current,frozen,last)) return result;
                    }
                    result.Code="managed_catalog_only";
                    result.Completed=true;
                    result.ReadbackComplete=true;
                    return result;
                } catch(Exception) {
                    result.Code="observation_or_model_failed";
                    return result;
                } finally {
                    result.Partial=result.CatalogChanged && !result.Completed;
                    stopped=result.Partial;
                    result.Current=Snapshot(current);
                    busy=false;
                }
            }
        }
    }
}
