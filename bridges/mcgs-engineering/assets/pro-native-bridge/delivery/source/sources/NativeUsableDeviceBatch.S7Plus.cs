using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using Row = System.Collections.Generic.Dictionary<string, object>;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        internal sealed class StatusSlots {
            readonly HashSet<int> ids = new HashSet<int>();
            readonly HashSet<string> names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            readonly List<Tuple<IntPtr,string,int>> bindings = new List<Tuple<IntPtr,string,int>>();
            internal void Add(IntPtr owner, string name, int id) {
                bindings.Add(Tuple.Create(owner,name,id));
                Protect(name,id);
            }
            void Protect(string name, int id) {
                if (!String.IsNullOrEmpty(name)) names.Add(StuS7PlusCaseFold.Fold(name));
                if (id != -1) ids.Add(id);
            }
            internal int IncludeSaved(string project, string storage, IEnumerable<S7PlusVariable> variables) {
                var live = new Dictionary<int,string>();
                if (variables != null)
                    foreach (var variable in variables) live.Add(variable.Id,variable.Name);
                return SavedDeviceWindows.Read(project,storage,delegate(string name,int id) {
                    if (id == -1 && name.Length == 0) return;
                    NativeMemory.Require(id != -1, "Unresolved Pro status slot in saved window.");
                    if (variables != null) {
                        string actual;
                        NativeMemory.Require(live.TryGetValue(id,out actual) && !String.IsNullOrEmpty(actual) &&
                            (name.Length == 0 || String.Equals(name,actual,StringComparison.OrdinalIgnoreCase)),
                            "Saved Pro status binding differs from the live variable catalog.");
                        Protect(actual,id);
                    }
                    Protect(name,id);
                });
            }
            internal void RequirePlan(S7Plan plan, IList<S7Channel> current, int next) {
                foreach (var channel in plan.Added) RequireBusiness(channel.Variable,channel.Id);
                foreach (var item in plan.Created) RequireBusiness(item.Variable,checked(next++));
                foreach (var change in plan.Rebind) {
                    var old = current[change.Key];
                    RequireBusiness(old.Variable,old.Id);
                    RequireBusiness(change.Value.Variable,change.Value.Id);
                }
            }
            internal void RequireBusiness(string name, int id) {
                NativeMemory.Require(!names.Contains(StuS7PlusCaseFold.Fold(name ?? "")) && !ids.Contains(id),
                    "Cannot reuse, rebind or edit a Pro device status variable.");
            }
            internal bool Same(StatusSlots other) {
                if (bindings.Count != other.bindings.Count) return false;
                for (int i=0;i<bindings.Count;i++)
                    if (!bindings[i].Equals(other.bindings[i])) return false;
                return true;
            }
        }

        internal static StatusSlots DeviceStatusSlots(NativeEngine engine, NativeContext context) {
            var slots = new StatusSlots();
            S7Target(new Api(engine,context),null,slots);
            string project = NativeEngineeringProjectScope.ExpectedProjectPath;
            slots.IncludeSaved(project,NativeMemory.Hash(project),null);
            return slots;
        }

        static IntPtr S7Target(Api api, S7Options options, StatusSlots slots) {
            var pending = new Stack<KeyValuePair<IntPtr,List<string>>>();
            foreach (IntPtr root in api.Devices())
                pending.Push(new KeyValuePair<IntPtr,List<string>>(root, new List<string>()));
            IntPtr found = IntPtr.Zero;
            string matchedName = null;
            var seen = new HashSet<IntPtr>();
            while (pending.Count > 0) {
                var pair = pending.Pop();
                IntPtr p = pair.Key;
                NativeMemory.Require(seen.Add(p), "Duplicate Pro device ownership.");
                api.Table(p, "DeviceComplete");
                var path = new List<string>(pair.Value);
                string name = CString(NativeMemory.Add(p,0x28),256);
                path.Add(name);
                int count = NativeMemory.I32(p,0x54);
                IntPtr children = NativeMemory.Ptr(p,0x50);
                NativeMemory.Require(count >= 0 && count <= NativeMemory.I32(p,0x58), "Device child count differs.");
                NativeDynamicCollections.ValidateBuffer(children,count,4,"S7Plus device children");
                for (int i = 0; i < count; ++i) {
                    IntPtr child = NativeMemory.Ptr(children,checked(i*4));
                    NativeMemory.Require(child != IntPtr.Zero && NativeMemory.Ptr(child,0x0c) == NativeMemory.Add(p,4) &&
                        NativeMemory.Ptr(child,0x9c) == api.Document, "Inconsistent device tree.");
                    pending.Push(new KeyValuePair<IntPtr,List<string>>(child,path));
                }
                if (count != 0) continue;
                IntPtr status = NativeMemory.Add(p,0xd8);
                slots.Add(p,CString(NativeMemory.Add(status,4),65536),NativeMemory.I32(status,0x10));
                if (options == null || !options.MatchesDevice(path, CString(NativeMemory.Add(p,0x118),65536))) continue;
                NativeMemory.Require(found == IntPtr.Zero, "Ambiguous S7Plus device. Specify the full device path.");
                matchedName = name;
                found = p;
            }
            if (options == null) return IntPtr.Zero;
            NativeMemory.Require(found != IntPtr.Zero, "Missing S7Plus device.");
            options.MatchedDevice = matchedName;
            return found;
        }

        static string S7ChannelHash(IList<S7Channel> rows) {
            using (var stream = new MemoryStream())
            using (var writer = new BinaryWriter(stream, new UTF8Encoding(false,true))) {
                foreach (var channel in rows) {
                    writer.Write(channel.Tag);
                    writer.Write(channel.Variable);
                    writer.Write(channel.Kind);
                    writer.Write(channel.Id);
                    writer.Write(channel.Third);
                    writer.Write(channel.Fourth);
                    writer.Write(channel.Query);
                    writer.Write(channel.Enabled);
                }
                return Hash(stream.ToArray());
            }
        }

        sealed class S7Operation {
            readonly Api api;
            readonly IntPtr device;
            readonly S7Host original;
            readonly S7PlusData data;
            readonly StatusSlots statusSlots = new StatusSlots();
            readonly Row action, report;
            readonly S7Options options;
            readonly S7Payload payload;
            readonly string storage, channelHash, payloadHash;
            ProS7Native.DetachedResult source;
            S7Plan plan;
            byte[] replacement;
            bool changed;
            int savedWindows;

            internal S7Operation(NativeEngine e, NativeContext c, string project, Row request, bool writing) {
                NativeMemory.Require(Path.GetFullPath(project).Equals(NativeUsableEditPermit.Fixture,
                    StringComparison.OrdinalIgnoreCase), "Pro S7Plus project identity differs.");
                action = request;
                options = new S7Options(request,writing);
                storage = NativeMemory.Hash(project);
                api = new Api(e,c);
                device = S7Target(api,options,statusSlots);
                original = new S7Host(e,c,device);
                channelHash = S7ChannelHash(original.Channels);
                payloadHash = Hash(original.Blob);
                data = new S7PlusData(e,c,project);
                if (original.Blob.Length != 0 || original.Channels.Count != 0)
                    payload = new S7Payload(original.Blob,original.Channels);
                if (payload != null && payload.InferredCpu)
                    payload.VerifyCache(original.UiPath,original.Channels);
                report = new Row {
                    {"abi_profile_sha256",AbiProfileSha},{"device",options.MatchedDevice},{"uid",original.UiPath},
                    {"module_id",1},{"ok",true},{"read_only",true},{"write_attempted",false},
                    {"saved",false},{"tree_published",false},{"bindings_verified",false},
                    {"native_result_may_be_partial",false},{"host_location",original.Evidence},
                    {"storage_sha256",storage},{"device_address",NativeMemory.Hex(device)},
                    {"configuration_sha256",payloadHash},{"channels_sha256",channelHash},
                    {"channels_before_count",original.Channels.Count},{"variables_before_count",data.Variables.Count},
                    {"next_variable_id",data.NextId},{"channel_count",original.Channels.Count},
                    {"apply_available",false},{"operation_phase","preimage"},{"status","device_preimage"}
                };
                report["frontend_fingerprint"] = original.FrontendFingerprint;
                report["status_variable_name"] = original.StatusBinding.Variable;
                report["status_variable_id"] = unchecked((uint)original.StatusBinding.Id);
            }

            internal Row Preimage() { return report; }

            bool SameTarget() {
                var current = new StatusSlots();
                return S7Target(api,options,current) == device && statusSlots.Same(current);
            }

            void CheckStore() {
                DriverProperties.DeviceTree.CheckStore(api,device,original.UiPath,payloadHash);
                report["store_preflight"] = ProS7Driver.StoreIdentity(original.UiPath,payloadHash,(string)report["driver_path"]);
            }

            void VerifyStable() {
                api.Current();
                NativeMemory.Require(SameTarget() && storage == NativeMemory.Hash(NativeUsableEditPermit.Fixture),
                    "Device or MCP changed after planning.");
                var now = new S7Host(api.Engine,api.Context,device);
                NativeMemory.Require(now.UiPath == original.UiPath && now.CanPublish == original.CanPublish &&
                    now.Warm == original.Warm && now.FrontendFingerprint == original.FrontendFingerprint &&
                    Hash(now.Blob) == payloadHash && S7ChannelHash(now.Channels) == channelHash,
                    "Device state changed after planning.");
            }

            internal Row Probe() {
                var rows = new List<Row>();
                if (original.Channels.Count == 0) ProS7Driver.Read(original.UiPath,null,null,null,report);
                else {
                    var symbols = ProS7Driver.ProbeChannels(original.UiPath,payload.Inner,report);
                    for (int i = 0; i < original.Channels.Count; ++i) {
                        var channel = original.Channels[i];
                        int scalar = payload.Indices[i];
                        var dto = symbols[scalar];
                        NativeMemory.Require(dto.Path == channel.Tag && dto.NativeType == channel.Kind &&
                            !String.IsNullOrEmpty(dto.ProjectKey),
                            "Native S7Plus DTO disagrees with SChlInfo.");
                        rows.Add(new Row {{"tag_name",channel.Tag},{"project_key",dto.ProjectKey},{"var_name",channel.Variable},{"var_type",channel.Kind},
                            {"var_id",unchecked((uint)channel.Id)},{"vector_index",i},{"ch_index",i},
                            {"scalar_index",scalar},{"data_type",dto.DataType},{"rw_dir",dto.RwDir}});
                    }
                }
                CheckStore();
                report["channels"] = rows;
                report["status"] = "driver_probed";
                report["operation_phase"] = "complete";
                VerifyStable();
                data.ValidateBefore();
                return report;
            }

            void ExportCache() {
                if (options.Output == null) return;
                ProS7Source.SaveNew(options.Output,source.Cache);
                report["cache_out"] = options.Output;
                report["cache_out_sha256"] = report["cache_sha256"];
            }

            internal Row Plan(bool write) {
                if (!options.HasSource) return Probe();
                source = ProS7Driver.Read(original.UiPath,options.Project,options.Cache,null,report,payload == null ? null : payload.Tree);
                plan = new S7Plan(options,source.Channels,original.Channels,data.Variables.Values);
                if (write) {
                    NativeMemory.Require(plan.Valid, "Missing complete nonempty S7Plus selection.");
                    // Read the engine-bound path and the independently hashed operation preimage.
                    // No selector, client-provided proof or loaded document can waive this check.
                    savedWindows = statusSlots.IncludeSaved(NativeUsableEditPermit.Fixture,storage,data.Variables.Values);
                    report["verified_status_windows"] = savedWindows;
                }
                statusSlots.RequirePlan(plan,original.Channels,data.NextId);
                CheckStore();
                if (plan.Valid && original.Channels.Count != 0) {
                    var probe = new Row();
                    var prior = ProS7Driver.ProbeChannels(original.UiPath,payload.Inner,probe);
                    plan.RequireCompatibleExisting(original.Channels,payload.Indices,prior,source.Channels);
                }
                report["root_aliases"] = source.RootAliases;
                var selectedRoots = new List<string>();
                var seenRoots = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var row in plan.Rows) {
                    string owner = (string)row["project_key"];
                    NativeMemory.Require(!String.IsNullOrEmpty(owner) && source.RootAliases.ContainsKey(owner),
                        "Missing native Pro S7Plus PLC owner.");
                    if (seenRoots.Add(owner)) selectedRoots.Add(owner);
                }
                if (plan.Rows.Count == 0 && source.RootAliases.Count == 1) selectedRoots.AddRange(source.RootAliases.Keys);
                report["selected_project_keys"] = selectedRoots;
                if (selectedRoots.Count == 1) report["live_project_key"] = selectedRoots[0];
                report["tags_count"] = plan.Tags;
                report["blocks_count"] = plan.Blocks;
                report["udts_skipped"] = plan.UdtsSkipped;
                report["empty_skipped"] = source.EmptySkipped;
                report["channels"] = plan.Rows;
                report["requested_count"] = plan.Requested;
                report["selected_count"] = plan.Rows.Count;
                report["planned_channels_added"] = plan.Added.Count;
                report["planned_variables_created"] = plan.Created.Count;
                report["planned_rebindings"] = plan.Rebind.Count;
                report["existing_channels_preserved"] = original.Channels.Count;
                report["selected_existing_bindings_preserved"] = plan.Preserved;
                report["naming_conflicts"] = plan.Conflicts;
                report["unsupported_types"] = plan.Unsupported;
                report["status"] = "planned";
                string reason = null;
                if (!plan.Valid) reason = "Empty selection, unresolved conflicts or unsupported type/direction.";
                else if (payload == null) reason = "An initialized Pro G2 configuration is required.";
                else if (original.Channels.Count > 0 && !source.RootAliases.ContainsKey(payload.Cpu)) reason = "PLC identity changed.";
                else {
                    replacement = payload.Build(source,plan.Final);
                    changed = Hash(replacement) != payloadHash || plan.Added.Count != 0 || plan.Rebind.Count != 0;
                    if (changed && !original.CanPublish) reason = original.BlockReason ?? "Driver state cannot be published.";
                    if (changed && reason == null) {
                        try { data.PrepareWrite(plan.Created.Count); }
                        catch (Exception error) { reason = error.Message; }
                    }
                }
                report["apply_available"] = reason == null;
                report["apply_unavailable_reason"] = reason;
                report["changed"] = changed;
                report["operation_phase"] = "complete";
                VerifyStable();
                data.ValidateBefore();
                if (!write && plan.Requested > 0) ExportCache();
                return report;
            }

            void Validate() {
                NativeMemory.Require(savedWindows > 0 && plan != null && plan.Valid,
                    "Pro S7Plus import lacks verified saved device windows or selected channels.");
                VerifyStable();
                data.ValidateBefore();
                statusSlots.RequirePlan(plan,original.Channels,data.NextId);
                if (options.Cache != null)
                    NativeMemory.Require(NativeMemory.Hash(options.Cache) == (string)report["cache_sha256"],
                        "Cache source changed after preparation.");
            }

            void VerifyResult() {
                var actual = new S7Host(api.Engine,api.Context,device);
                if (changed && original.Warm)
                    NativeMemory.Require(actual.Warm && actual.CanPublish, actual.BlockReason ?? "G2 frontend lost after refresh.");
                NativeMemory.Require(SameTarget() && actual.UiPath == original.UiPath &&
                    Hash(actual.Blob) == Hash(replacement) && actual.Channels.Count == plan.Final.Count &&
                    S7ChannelHash(actual.Channels) == S7ChannelHash(plan.Final), "Pro S7Plus readback differs.");
                var decoded = new S7Payload(actual.Blob,actual.Channels);
                int bound = 0;
                foreach (var row in actual.Channels) {
                    if (row.Variable.Length == 0) {
                        NativeMemory.Require(row.Id == -1,"Invalid unbound Pro channel.");
                        continue;
                    }
                    S7PlusVariable variable;
                    NativeMemory.Require(data.Variables.TryGetValue(row.Variable,out variable) && variable.Name == row.Variable &&
                        variable.Id == row.Id && variable.Kind == row.Kind, "Pro ObjData binding differs: " + row.Tag);
                    ++bound;
                }
                report["verified_scalar_indices"] = decoded.Indices.Count;
                report["channels_after_count"] = actual.Channels.Count;
                report["bound_channels_after_count"] = bound;
                report["variables_after_count"] = data.Variables.Count;
                report["bindings_verified"] = true;
                report["configuration_after_sha256"] = Hash(actual.Blob);
            }

            Row Apply(NativeUsableEditPermit.Lease lease) {
                try { return ApplyCore(lease); }
                catch (Exception error) {
                    report["ok"] = false;
                    report["status"] = "import_failed";
                    report["write_attempted"] = NativeOperationTrace.MutationAttempted;
                    report["native_result_may_be_partial"] = NativeOperationTrace.MutationAttempted;
                    error.Data["s7plus_import_receipt"] = report;
                    throw;
                }
            }

            Row ApplyCore(NativeUsableEditPermit.Lease lease) {
                Validate();
                lease.BeginApply(action);
                lease.RequireApplying(action);
                report["operation_phase"] = "export_cache";
                ExportCache();
                report["read_only"] = false;
                report["batch_size"] = options.Batch;
                report["variables_created"] = 0;
                report["channels_added"] = 0;
                if (changed) {
                    report["operation_phase"] = "verify_frontend";
                    Validate();
                    original.PrepareFrontend(replacement,plan.Final);
                    Validate();
                    report["operation_phase"] = "create_variables";
                    data.BeginWrite();
                    int made = 0;
                    var createdIds = new Dictionary<string,int>(StringComparer.Ordinal);
                    foreach (var item in plan.Created) {
                        item.Id = data.Create(item.Variable,item.Kind);
                        createdIds.Add(item.Variable,item.Id);
                        report["variables_created"] = ++made;
                    }
                    foreach (var row in plan.Final) {
                        int shared;
                        if (row.Id == -1 && row.Variable.Length != 0 && createdIds.TryGetValue(row.Variable,out shared))
                            row.Id = shared;
                    }
                    report["operation_phase"] = "publish";
                    NativeOperationTrace.BeforeMutation("pro-s7plus-publish");
                    original.PublishWithModule(replacement,plan.Added,options.Batch,plan.Rebind);
                    if (original.Warm) replacement = original.PublishedBlob;
                    report["tree_published"] = true;
                    report["channels_added"] = plan.Added.Count;
                    report["operation_phase"] = "refresh";
                    data.Finish();
                }
                report["write_attempted"] = changed;
                report["channel_count"] = plan.Final.Count;
                report["operation_phase"] = "readback";
                VerifyResult();
                lease.CompleteApply(action);
                report["status"] = "imported_unsaved";
                report["operation_phase"] = "complete";
                return report;
            }

            internal NativeEngineeringBatch.Unit Prepare() {
                try {
                    var before = Map(action["before"]);
                    foreach (var key in new[]{"device","uid","device_address","storage_sha256","configuration_sha256",
                        "channels_sha256","channels_before_count","variables_before_count","next_variable_id","frontend_fingerprint"})
                        NativeMemory.Require(before.ContainsKey(key) && Object.Equals(before[key],report[key]),
                            "S7Plus preimage changed: " + key);
                    Plan(true);
                    NativeMemory.Require(Object.Equals(report["apply_available"],true), Convert.ToString(report["apply_unavailable_reason"]));
                }
                catch (Exception error) {
                    report["ok"] = false;
                    report["status"] = "preparation_failed";
                    report["apply_available"] = false;
                    report["apply_unavailable_reason"] = error.Message;
                    error.Data["s7plus_import_receipt"] = report;
                    throw;
                }
                return new NativeEngineeringBatch.Unit {Kind=S7PlusImportKind,Validate=Validate,Apply=Apply,NoOp=!changed};
            }
        }

        internal static Row S7PlusRead(NativeEngine engine, NativeContext context, string project, Row action) {
            if (Object.Equals(action["kind"],S7PlusImportKind)) {
                // Reject empty direct edits before the preimage can touch a device or driver.
                new S7Options(action,true);
                var identity = new Row {{"target",action["target"]}};
                return new S7Operation(engine,context,project,identity,false).Preimage();
            }
            return new S7Operation(engine,context,project,action,false).Plan(false);
        }

        internal static NativeEngineeringBatch.Unit S7PlusPrepare(NativeEngine engine, NativeContext context,
            string project, Row action) {
            NativeMemory.Require(Object.Equals(action["abi_profile_sha256"],AbiProfileSha),
                "Pro S7Plus ABI profile differs.");
            return new S7Operation(engine,context,project,action,true).Prepare();
        }
    }
}
