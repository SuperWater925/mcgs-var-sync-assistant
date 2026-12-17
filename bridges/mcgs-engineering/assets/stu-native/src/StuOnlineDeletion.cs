using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string DeviceChannelDeleteAction = "device-channel-delete";
        private const string DataDeleteBatchAction = "data-delete-batch";

        private sealed partial class StuDocument {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool DeleteDeviceChannelsFn(IntPtr dataTag, IntPtr vectorHeader);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool DeleteDataIndicesFn(IntPtr dataService, IntPtr vectorHeader);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void UnregisterReferenceEdgeFn(IntPtr model, IntPtr sourceCString, IntPtr targetCString);

            private sealed class ChannelSnapshot {
                internal IntPtr Info;
                internal int VectorIndex, ChIndex, VarType, ObjId, DataType, RwDir, LegacyRwDir;
                internal string TagName, VarName, ExtraName, Comment;
            }

            private sealed class VariableSnapshot {
                internal IntPtr Object;
                internal int Id, Kind;
                internal string Name, Comment, Unit, Initial;
            }

            private List<IntPtr> ReadVariableViewPointers(IntPtr manager) {
                IntPtr start = context.Ptr(manager, "data_view_vector_first");
                IntPtr end = context.Ptr(manager, "data_view_vector_end");
                IntPtr capacity = context.Ptr(manager, "data_view_vector_capacity");
                long firstAddress = unchecked((uint)start.ToInt32());
                long used = (long)unchecked((uint)end.ToInt32()) - firstAddress;
                long reserved = (long)unchecked((uint)capacity.ToInt32()) - firstAddress;
                Require(used >= 0 && reserved >= used && reserved <= Int32.MaxValue && used % IntPtr.Size == 0 &&
                    reserved % IntPtr.Size == 0 && (start != IntPtr.Zero || (end == IntPtr.Zero && capacity == IntPtr.Zero)),
                    "The original Stu variable view vector has an invalid layout.");
                int count = (int)(used / IntPtr.Size);
                var objects = new List<IntPtr>(count);
                var unique = new HashSet<IntPtr>();
                for (int i = 0; i < count; i++) {
                    IntPtr pointer = StuNativeProfile.Pointer(start, i * IntPtr.Size);
                    Require(pointer != IntPtr.Zero && Abi.IsTable(pointer, "data_object"),
                        "An original Stu variable view entry has an unsupported object type.");
                    Require(unique.Add(pointer), "The original Stu variable view vector repeats an object.");
                    objects.Add(pointer);
                }
                Require(context.Ptr(manager, "data_view_vector_first") == start &&
                    context.Ptr(manager, "data_view_vector_end") == end &&
                    context.Ptr(manager, "data_view_vector_capacity") == capacity,
                    "The original Stu variable view vector changed during the read.");
                return objects;
            }

            private static bool IsStatusChannel(ChannelRecord ch) {
                return StuDeletion.Guard.IsStatusSlot(ch.ChIndex);
            }

            private static bool EditableTag(DeviceRecord dev) {
                return dev.IsTagDevice && dev.DataTagPointer != IntPtr.Zero && dev.HelperPointer != IntPtr.Zero;
            }

            private static HashSet<string> ScalarReleases(DeviceRecord device, List<ChannelRecord> selected,
                Dictionary<string, VariableRecord> variables, HashSet<int> ambiguousIds,
                IEnumerable<ReferenceEdge> ownerEdges, Func<IntPtr, string> readPath) {
                var deleting = new HashSet<ChannelRecord>(selected);
                var cleared = new Dictionary<int, VariableRecord>();
                var names = new HashSet<string>(StuNameComparer.Instance);
                foreach (var ch in selected) {
                    if (String.IsNullOrEmpty(ch.VarName)) {
                        Require(ch.ObjId <= 0, "Unresolved Stu object ID on an unnamed channel.");
                        continue;
                    }
                    VariableRecord v;
                    Require(variables.TryGetValue(ch.VarName, out v) && !v.Ambiguous && !ambiguousIds.Contains(v.Id) &&
                        v.Kind >= 1 && v.Kind <= 3 && ch.VarType == v.Kind && (ch.ObjId == 0 || ch.ObjId == v.Id),
                        "Unproven Stu scalar channel identity: " + ch.TagName);
                    cleared[v.Id] = v;
                    names.Add(v.Name);
                }
                foreach (var ch in device.Channels) {
                    if (deleting.Contains(ch)) continue;
                    VariableRecord v;
                    if (names.Contains(ch.VarName)) {
                        v = variables[ch.VarName];
                        Require(ch.ObjId == 0 || ch.ObjId == v.Id, "Conflicting surviving Stu channel ID.");
                        cleared.Remove(v.Id);
                    } else if (ch.ObjId != 0 && cleared.ContainsKey(ch.ObjId)) {
                        throw new InvalidOperationException("Conflicting surviving Stu channel name.");
                    }
                }
                var paths = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var v in cleared.Values) {
                    string path = readPath(v.Object);
                    Require(!String.IsNullOrEmpty(path) &&
                        (ScalarPath(path, v.Name) || path.EndsWith("." + v.Name, StringComparison.OrdinalIgnoreCase))
                        && paths.Add(path), "Missing or ambiguous Stu scalar path.");
                }
                return new HashSet<string>(ownerEdges.Where(edge => paths.Contains(edge.Target))
                    .Select(edge => edge.Key), StringComparer.OrdinalIgnoreCase);
            }

            private static void VerifyVariableSurvivor(VariableSnapshot before, VariableRecord actual) {
                Require(actual.Object == before.Object && actual.Id == before.Id && actual.Kind == before.Kind &&
                    actual.Name == before.Name && actual.Comment == before.Comment && actual.Unit == before.Unit &&
                    actual.Initial == before.Initial,
                    "Surviving Stu variable identity/metadata changed after delete: " + before.Name);
            }

            private static Dictionary<string, object> ChannelReceipt(DeviceRecord device, ChannelRecord ch) {
                return new Dictionary<string, object> {
                    {"device", device.Name}, {"full_path", device.FullPath},
                    {"tag_name", ch.TagName},
                    {"ch_index", ch.ChIndex},
                    {"vector_index", ch.VectorIndex},
                    {"var_name", ch.VarName}
                };
            }

            private static Dictionary<string, object> VariableReceipt(VariableRecord rec) {
                return new Dictionary<string, object> {
                    {"name", rec.Name},
                    {"native_id", rec.Id},
                    {"native_type", rec.Kind}
                };
            }

            private static ChannelSnapshot SnapshotChannel(ChannelRecord ch) {
                return new ChannelSnapshot {
                    Info = ch.Info,
                    VectorIndex = ch.VectorIndex, ObjId = ch.ObjId, ExtraName = ch.ExtraName,
                    Comment = ch.Comment, LegacyRwDir = ch.LegacyRwDir,
                    ChIndex = ch.ChIndex,
                    VarType = ch.VarType,
                    DataType = ch.DataType,
                    RwDir = ch.RwDir,
                    TagName = ch.TagName,
                    VarName = ch.VarName
                };
            }

            private static bool SameDeleteChannel(ChannelSnapshot before, ChannelRecord current) {
                return current.Info == before.Info && current.TagName == before.TagName &&
                    current.VarName == before.VarName && current.VarType == before.VarType &&
                    current.DataType == before.DataType && current.RwDir == before.RwDir &&
                    current.ObjId == before.ObjId && current.LegacyRwDir == before.LegacyRwDir &&
                    current.ExtraName == before.ExtraName && current.Comment == before.Comment &&
                    StuDeletion.Guard.IsStatusSlot(before.ChIndex) == IsStatusChannel(current);
            }

            private static VariableSnapshot SnapshotVariable(VariableRecord rec) {
                return new VariableSnapshot {
                    Object = rec.Object,
                    Id = rec.Id,
                    Kind = rec.Kind,
                    Name = rec.Name,
                    Comment = rec.Comment,
                    Unit = rec.Unit,
                    Initial = rec.Initial
                };
            }

            private static void RejectDelete(Dictionary<string, object> result, string code, string message) {
                result["ok"] = false;
                result["code"] = code;
                result["status"] = "preflight_refused";
                result["error"] = message;
            }

            private static string ReadDeleteRequest(string action, IDictionary<string, object> options,
                out StuDeletion.Request req, out DeviceSelector selector) {
                // The shared delete contract validates the operation and leaf. Keep the
                // optional path separate and require every segment on the same native row.
                selector = null;
                object path = null;
                if (action == DeviceChannelDeleteAction && options != null && options.TryGetValue("full_path", out path)) {
                    if (!(path is System.Collections.IList)) {
                        req = null;
                        return "bad_fields";
                    }
                    options = new Dictionary<string, object>(options);
                    options.Remove("full_path");
                }
                string error = StuDeletion.DeleteContract.Parse(action, options, out req);
                if (error == null && req != null && action == DeviceChannelDeleteAction) {
                    var target = new Dictionary<string, object> { {"device", req.Device} };
                    if (path != null) target.Add("full_path", path);
                    selector = DeviceSelector.Read(target);
                }
                return error;
            }

            internal void ApplyOnlineDelete(string action, object rawOptions, Dictionary<string, object> result) {
                var timer = Stopwatch.StartNew();
                bool isChannelOnly = action == DeviceChannelDeleteAction;
                result["write_attempted"] = false;
                result["native_action_executed"] = false;
                result["native_result_may_be_partial"] = false;
                result["read_only"] = true;
                result["saved"] = false;
                result["project_closed"] = false;
                result["project_reopened"] = false;
                result["automatic_retry"] = false;
                result["operation_phase"] = "validate_preimage";
                result["registered_incoming_edges"] = new List<object>();
                result["external_references"] = new List<object>();
                result["removed_channels"] = new List<object>();
                result["removed_variables"] = new List<object>();
                result["remaining_device_edges"] = 0;
                result["dangling_bindings"] = new List<object>();
                result["survivor_ids_verified"] = false;
                result["survivor_channel_identity_verified"] = false;
                result["device_module_dirty"] = false;
                result["data_module_dirty"] = false;

                try {
                    VerifyFeature(Abi, action);
                    var options = rawOptions as IDictionary<string, object>;
                    StuDeletion.Request req;
                    DeviceSelector selector;
                    string parseError = ReadDeleteRequest(action, options, out req, out selector);
                    if (parseError != null || req == null) {
                        RejectDelete(result, parseError ?? "bad_fields",
                            "Stu online delete request failed schema validation: " + (parseError ?? "bad_fields"));
                        return;
                    }

                    IntPtr devMgr = DeviceManager();
                    IntPtr devDoc = DeviceDocument(devMgr);
                    IntPtr devMod = IntPtr.Add(devMgr, Abi.Offset("device_manager_modifiable"));
                    IntPtr refModel = ReferenceModel();
                    Abi.CheckTable(devMod, "device_modifiable");
                    Abi.CheckSlot(devMod, "device_modifiable", 3, "device_set_modified");
                    Abi.CheckSlot(devDoc, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                    Abi.CheckSlot(refModel, "root_window_model", 11, "reference_model_unregister_edge");
                    Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                    Abi.CheckSlot(context.Root, "root", 27, "set_root_modified");

                    IntPtr dataMgr = DataManager();
                    IntPtr dataSvc = IntPtr.Add(dataMgr, Abi.Offset("data_manager_service"));
                    if (!isChannelOnly) {
                        Abi.CheckSlot(dataSvc, "data_service", 8, "data_delete_indices");
                        Abi.CheckSlot(dataSvc, "data_service", 11, "data_refresh_after_rename");
                        Abi.CheckSlot(dataSvc, "data_service", 40, "set_data_module_dirty");
                    }

                    var allDevices = EnumerateDevices(devDoc, true);
                    var statusSlots = StatusSlots.Collect(allDevices);
                    var varPointers = ReadVariablePointers(dataMgr);
                    var varRecords = new List<VariableRecord>(varPointers.Count);
                    var varByName = new Dictionary<string, VariableRecord>(varPointers.Count, StuNameComparer.Instance);
                    var variableIds = new HashSet<int>();
                    var ambiguousIds = new HashSet<int>();
                    for (int i = 0; i < varPointers.Count; i++) {
                        var rec = ReadVariableRecord(varPointers[i], i);
                        varRecords.Add(rec);
                        if (!varByName.ContainsKey(rec.Name)) varByName.Add(rec.Name, rec);
                        else varByName[rec.Name].Ambiguous = true;
                        if (!variableIds.Add(rec.Id)) ambiguousIds.Add(rec.Id);
                    }

                    var viewPointers = isChannelOnly ? null : ReadVariableViewPointers(dataMgr);
                    var viewIndexByPtr = new Dictionary<IntPtr, int>();
                    if (!isChannelOnly) {
                        for (int i = 0; i < viewPointers.Count; i++)
                            viewIndexByPtr[viewPointers[i]] = i;
                        result["data_vector_count_before"] = varPointers.Count;
                        result["data_view_vector_count_before"] = viewPointers.Count;
                    }

                    var refGraph = ReadReferenceGraph();

                    // Keep native device identities throughout. A repeated leaf name
                    // under different parents is not a reason to merge two batches.
                    var leaves = allDevices.ToLookup(dev => dev.Name, StuNameComparer.Instance);
                    var paths = allDevices.ToLookup(dev => String.Join(".", dev.FullPath), StuNameComparer.Instance);
                    Func<string, DeviceRecord, bool> ownsEdge = (source, dev) =>
                        paths[String.Join(".", dev.FullPath)].Count() == 1 &&
                        StuDeletion.Guard.DeviceSource(source, dev.FullPath, leaves[dev.Name].Count() == 1);
                    var channelsByDevice = new Dictionary<DeviceRecord, List<ChannelRecord>>();
                    var targetVariables = new List<VariableRecord>();
                    var targetVarPaths = new Dictionary<int, string>();
                    var incomingReceipt = new List<object>();
                    var externalRefs = new List<object>();

                    if (isChannelOnly) {
                        var candidates = allDevices.Where(dev => dev.IsTagDevice && selector.Matches(dev)).ToArray();
                        if (candidates.Length > 1) {
                            RejectDelete(result, "ambiguous_device", "Specify the parent path for Stu device " + req.Device);
                            return;
                        }
                        if (candidates.Length == 0 || !EditableTag(candidates[0])) {
                            RejectDelete(result, "device_not_editable",
                                "Target Stu device was not found or is not an editable tag device: " + req.Device);
                            return;
                        }
                        DeviceRecord targetDev = candidates[0];
                        WriteDeviceIdentity(result, targetDev);
                        var byTag = new Dictionary<string, List<ChannelRecord>>(StuNameComparer.Instance);
                        foreach (var ch in targetDev.Channels) {
                            List<ChannelRecord> list;
                            if (!byTag.TryGetValue(ch.TagName, out list)) {
                                list = new List<ChannelRecord>();
                                byTag.Add(ch.TagName, list);
                            }
                            list.Add(ch);
                        }
                        var selected = new List<ChannelRecord>(req.Tags.Length);
                        foreach (string tag in req.Tags) {
                            List<ChannelRecord> hits;
                            if (!byTag.TryGetValue(tag, out hits) || hits.Count != 1) {
                                RejectDelete(result, "channel_identity_mismatch",
                                    "Target channel is absent or ambiguous on " + targetDev.Name + ": " + tag);
                                return;
                            }
                            var ch = hits[0];
                            VariableRecord bound = null;
                            bool hasBinding = !String.IsNullOrEmpty(ch.VarName);
                            if (hasBinding) varByName.TryGetValue(ch.VarName, out bound);
                            if (IsStatusChannel(ch) || (hasBinding && statusSlots.Protects(ch.VarName, ch.ObjId)) ||
                                (bound != null && (bound.IsSystem || statusSlots.Protects(bound.Name, bound.Id)))) {
                                RejectDelete(result, "protected_channel",
                                    "Cannot delete protected status or system channel: " + ch.TagName);
                                return;
                            }
                            if (bound != null && (bound.Ambiguous || ambiguousIds.Contains(bound.Id) || (ch.ObjId != 0 && ch.ObjId != bound.Id))) {
                                RejectDelete(result, "variable_identity_mismatch", "Ambiguous channel binding: " + ch.TagName);
                                return;
                            }
                            selected.Add(ch);
                        }
                        channelsByDevice[targetDev] = selected;
                    } else {
                        // data-delete-batch
                        var seenIds = new HashSet<int>();
                        foreach (var sel in req.Variables) {
                            if (StuDeletion.Guard.IsSystem(sel.Name)) {
                                RejectDelete(result, "system_variable", "Cannot delete protected Stu system variable: " + sel.Name);
                                return;
                            }
                            VariableRecord rec;
                            if (!varByName.TryGetValue(sel.Name, out rec)) {
                                RejectDelete(result, "variable_identity_mismatch", "Stu variable was not found: " + sel.Name);
                                return;
                            }
                            if (rec.IsSystem || statusSlots.Protects(rec.Name, rec.Id)) {
                                RejectDelete(result, "status_binding", "Cannot delete a protected device status binding: " + rec.Name);
                                return;
                            }
                            if (rec.Ambiguous || ambiguousIds.Contains(rec.Id) || (sel.Id.HasValue && (uint)rec.Id != sel.Id.Value)) {
                                RejectDelete(result, "variable_identity_mismatch",
                                    "Stu variable name or native ID is ambiguous or changed: " + rec.Name);
                                return;
                            }
                            if (rec.Kind < 1 || rec.Kind > 3) {
                                RejectDelete(result, "not_scalar",
                                    "Only scalar Stu variables (native_type 1..3) can be deleted online: " + rec.Name);
                                return;
                            }
                            if (!seenIds.Add(rec.Id)) {
                                RejectDelete(result, "duplicate_target", "Duplicate target variable identity: " + rec.Name);
                                return;
                            }
                            if (!viewIndexByPtr.ContainsKey(rec.Object)) {
                                RejectDelete(result, "view_vector_filtered",
                                    "Stu variable is absent from the active variable view vector (check RTDB filter): " + rec.Name);
                                return;
                            }
                            targetVariables.Add(rec);
                        }

                        // Enumerate all channels bound to target variables across all editable devices,
                        // and inspect registered references for every target variable.
                        var selectedChannelPtrs = new HashSet<IntPtr>();
                        foreach (var rec in targetVariables) {
                            string varPath = ReferencePath(rec.Object);
                            targetVarPaths[rec.Id] = varPath;
                            var refState = ReadReference(varPath);
                            var incoming = ScalarIncomingEdges(refGraph, varPath);
                            foreach (var edge in incoming) {
                                incomingReceipt.Add(new Dictionary<string, object> {
                                    {"source", edge.Source},
                                    {"target", edge.Target}
                                });
                            }

                            var boundDevices = new HashSet<DeviceRecord>();
                            foreach (var dev in allDevices) {
                                foreach (var ch in dev.Channels) {
                                    if (String.IsNullOrEmpty(ch.VarName)) {
                                        if (ch.ObjId <= 0 || ch.ObjId != rec.Id) continue;
                                        RejectDelete(result, "variable_identity_mismatch",
                                            "A channel still refers to the target ID without a name: " + ch.TagName);
                                        return;
                                    }
                                    bool sameName = StuNameComparer.Instance.Equals(ch.VarName, rec.Name);
                                    if (ch.ObjId != 0 && (ch.ObjId == rec.Id) != sameName) {
                                        RejectDelete(result, "variable_identity_mismatch",
                                            "The channel's native variable ID and name do not agree: " + ch.TagName);
                                        return;
                                    }
                                    if (!sameName) continue;
                                    if (IsStatusChannel(ch)) {
                                        RejectDelete(result, "status_binding",
                                            "Cannot delete variable bound to protected status channel: " + rec.Name);
                                        return;
                                    }
                                    if (!EditableTag(dev)) {
                                        externalRefs.Add(new Dictionary<string, object> {
                                            {"name", rec.Name},
                                            {"source", "uneditable_device:" + dev.Name + ":" + ch.TagName},
                                            {"target", varPath}
                                        });
                                        continue;
                                    }
                                    boundDevices.Add(dev);
                                    if (!req.IncludeBindings) {
                                        externalRefs.Add(new Dictionary<string, object> {
                                            {"name", rec.Name},
                                            {"source", dev.Name + ":" + ch.TagName},
                                            {"target", varPath}
                                        });
                                    } else if (selectedChannelPtrs.Add(ch.Info)) {
                                        List<ChannelRecord> devList;
                                        if (!channelsByDevice.TryGetValue(dev, out devList)) {
                                            devList = new List<ChannelRecord>();
                                            channelsByDevice.Add(dev, devList);
                                        }
                                        devList.Add(ch);
                                    }
                                }
                            }

                            // Check every registered incoming edge
                            foreach (var edge in incoming) {
                                if (!req.IncludeBindings || !boundDevices.Any(dev => ownsEdge(edge.Source, dev))) {
                                    externalRefs.Add(new Dictionary<string, object> {
                                        {"name", rec.Name},
                                        {"source", edge.Source},
                                        {"target", edge.Target}
                                    });
                                }
                            }

                            // A separate native consumer missing from the graph is
                            // not explained by another, known device edge.
                            if (refState.Status != 0 && !incoming.Any(edge =>
                                StuNameComparer.Instance.Equals(edge.Source, refState.First))) {
                                externalRefs.Add(new Dictionary<string, object> {
                                    {"name", rec.Name},
                                    {"source", String.IsNullOrEmpty(refState.First) ? "unresolved_native_reference" : refState.First},
                                    {"target", varPath}
                                });
                            }
                        }

                        result["registered_incoming_edges"] = incomingReceipt;
                        result["external_references"] = externalRefs;
                        if (externalRefs.Count > 0) {
                            RejectDelete(result, "external_references",
                                "Refused deleting Stu variables with active references or unrequested bindings (" + externalRefs.Count + ").");
                            return;
                        }
                    }

                    // Verify all target vectors before performing the first action.
                    var deviceSnapshots = new Dictionary<DeviceRecord, List<ChannelSnapshot>>();
                    var notifyModelByDevice = new Dictionary<string, object>(StringComparer.Ordinal);
                    var releases = new Dictionary<DeviceRecord, HashSet<string>>();
                    var allowedRemovals = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    foreach (var pair in channelsByDevice) {
                        DeviceRecord dev = pair.Key;
                        Abi.CheckSlot(dev.Pointer, "device_dll_tag", 27, "dev_obj_refresh_view");
                        Abi.CheckSlot(dev.Pointer, "device_dll_tag", 37, "dev_obj_set_modified");
                        Abi.CheckSlot(dev.HelperPointer, "device_dll_tag_helper", 30, "device_helper_set_modified");
                        Abi.CheckSlot(dev.DataTagPointer, "device_data_tag", 27, "device_data_delete_channels");
                        Abi.CheckSlot(dev.DataTagPointer, "device_data_tag", 48, "device_data_sync_channels");
                        var snaps = new List<ChannelSnapshot>(dev.Channels.Count);
                        foreach (var ch in dev.Channels) snaps.Add(SnapshotChannel(ch));
                        Require(pair.Value.Count != 0 && pair.Value.All(ch => !IsStatusChannel(ch)) &&
                            pair.Value.Select(ch => ch.Info).Distinct().Count() == pair.Value.Count &&
                            pair.Value.Select(ch => ch.VectorIndex).Distinct().Count() == pair.Value.Count,
                            "The selected Stu channels do not have distinct non-status identities.");
                        deviceSnapshots[dev] = snaps;

                        // Determine which registered owner links may disappear before
                        // any native write. Other devices, remaining bindings on this
                        // device and business consumers must retain their references.
                        var release = ScalarReleases(dev, pair.Value, varByName, ambiguousIds,
                            refGraph.Where(edge => ownsEdge(edge.Source, dev)), ReferencePath);
                        releases.Add(dev, release);
                        allowedRemovals.UnionWith(release);
                        string key = leaves[dev.Name].Count() == 1 ? dev.Name : String.Join("/", dev.FullPath);
                        notifyModelByDevice[key] = dev.DataNotifyModel != 0;
                    }
                    result["data_notify_model_by_device"] = notifyModelByDevice;

                    var survivingVarSnapshots = new List<VariableSnapshot>();
                    var targetIdSet = new HashSet<int>();
                    foreach (var rec in targetVariables) targetIdSet.Add(rec.Id);
                    foreach (var rec in varRecords) {
                        if (!targetIdSet.Contains(rec.Id)) survivingVarSnapshots.Add(SnapshotVariable(rec));
                    }

                    // === BEGIN NATIVE MUTATION (single UI-thread dispatch, channels first, save=false) ===
                    var deleteChannelsFn = Abi.Bind<DeleteDeviceChannelsFn>("device_data_delete_channels");
                    var unregisterEdgeFn = Abi.Bind<UnregisterReferenceEdgeFn>("reference_model_unregister_edge");
                    var setHelperMod = Abi.Bind<SetByteFlag>("device_helper_set_modified");
                    var setDevObjMod = Abi.Bind<SetByteFlag>("dev_obj_set_modified");
                    var setDevMod = Abi.Bind<SetDeviceModifiableFlag>("device_set_modified");
                    var refreshDevView = Abi.Bind<RefreshDeviceView>("dev_obj_refresh_view");
                    var setRootMod = Abi.Bind<SetNativeFlag>("set_root_modified");
                    var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");

                    var removedChannels = new List<object>();
                    var removedVariables = new List<object>();
                    result["removed_channels"] = removedChannels;
                    result["removed_variables"] = removedVariables;

                    // Phase 1: Delete device channels (always before deleting scalars!)
                    if (channelsByDevice.Count > 0) {
                        result["operation_phase"] = "delete_device_channels";
                        foreach (var pair in channelsByDevice) {
                            DeviceRecord dev = pair.Key;
                            var toDelete = pair.Value;
                            // A preceding device update may have refreshed native vectors.
                            // Recheck the actual deletion indices immediately before use.
                            var beforeSnaps = deviceSnapshots[dev];
                            var current = ReadDeviceChannels(dev.DataTagPointer, MatchesS7PlusDriver(dev.UiPath));
                            Require(current.Count == beforeSnaps.Count && beforeSnaps.Zip(current, (snap, row) =>
                                snap.VectorIndex == row.VectorIndex && snap.ChIndex == row.ChIndex &&
                                SameDeleteChannel(snap, row)).All(matches => matches),
                                "The target device changed before channel deletion: " + dev.Name);
                            var deletePtrs = new HashSet<IntPtr>();
                            var vectorIndices = new List<int>(toDelete.Count);
                            foreach (var ch in toDelete) {
                                deletePtrs.Add(ch.Info);
                                vectorIndices.Add(ch.VectorIndex);
                            }
                            vectorIndices.Sort();
                            bool hasStatusRow = dev.Channels.Any(IsStatusChannel);
                            Require(vectorIndices.Count >= 1 && vectorIndices.Count <= dev.Channels.Count &&
                                (!hasStatusRow || vectorIndices.Count < dev.Channels.Count),
                                "Internal guard refused unsafe channel deletion count on " + dev.Name);

                            bool ok;
                            using (var vec = new NativeUInt32Vector(vectorIndices)) {
                                result["read_only"] = false;
                                result["write_attempted"] = result["native_action_executed"] = true;
                                ok = deleteChannelsFn(dev.DataTagPointer, vec.Header);
                            }
                            Require(ok, "CDeviceDataTag::DeleteChannels returned false on " + dev.Name);

                            // Mark device hierarchy dirty and refresh view
                            setHelperMod(dev.HelperPointer, 1);
                            setDevObjMod(dev.Pointer, 1);
                            setDevMod(devMod, 1);
                            setRootMod(context.Root, 1);
                            if (dev.DocPointer != IntPtr.Zero) refreshDevView(dev.Pointer);

                            // Verify channel survivors immediately
                            var afterChannels = ReadDeviceChannels(dev.DataTagPointer, MatchesS7PlusDriver(dev.UiPath));
                            var expectedSurvivors = new List<ChannelSnapshot>();
                            foreach (var snap in beforeSnaps) {
                                if (!deletePtrs.Contains(snap.Info)) expectedSurvivors.Add(snap);
                            }
                            Require(afterChannels.Count == expectedSurvivors.Count,
                                "Channel count mismatch after delete on " + dev.Name + ": expected " +
                                expectedSurvivors.Count + ", got " + afterChannels.Count);
                            for (int i = 0; i < expectedSurvivors.Count; i++) {
                                var exp = expectedSurvivors[i];
                                var act = afterChannels[i];
                                Require(SameDeleteChannel(exp, act),
                                    "Surviving channel identity changed after delete on " + dev.Name + " at index " + i + ": " + exp.TagName);
                            }

                            var release = releases[dev];
                            if (release.Count != 0) {
                                foreach (var edge in ReadReferenceGraph().Where(e => release.Contains(e.Key))) {
                                    using (var srcStr = new AuthoringPageString(Abi, edge.Source))
                                    using (var dstStr = new AuthoringPageString(Abi, edge.Target)) {
                                        unregisterEdgeFn(refModel, srcStr.Storage, dstStr.Storage);
                                    }
                                }
                            }

                            foreach (var ch in toDelete) removedChannels.Add(ChannelReceipt(dev, ch));
                        }
                        Require(StuDeletion.Guard.PreservesReferences(refGraph.Select(edge => edge.Key), allowedRemovals,
                            ReadReferenceGraph().Select(edge => edge.Key)),
                            "Stu channel removal changed references outside the requested bindings or left a device edge.");
                    }
                    result["survivor_channel_identity_verified"] = true;

                    // Phase 2: Delete scalar variables (only for data-delete-batch)
                    if (!isChannelOnly) {
                        result["operation_phase"] = "verify_zero_device_edges_before_scalar_delete";
                        var midDevices = EnumerateDevices(devDoc, true);
                        var targetNameSet = new HashSet<string>(StuNameComparer.Instance);
                        foreach (var rec in targetVariables) targetNameSet.Add(rec.Name);

                        var remainingBindings = new List<object>();
                        foreach (var dev in midDevices) {
                            if (!dev.IsTagDevice) continue;
                            foreach (var ch in dev.Channels) {
                                if ((ch.ObjId > 0 && targetIdSet.Contains(ch.ObjId)) ||
                                    (!String.IsNullOrEmpty(ch.VarName) && targetNameSet.Contains(ch.VarName))) {
                                    remainingBindings.Add(ChannelReceipt(dev, ch));
                                }
                            }
                        }
                        Require(remainingBindings.Count == 0,
                            "Target variable still has bound device channels after channel delete (" + remainingBindings.Count + ").");

                        var midGraph = ReadReferenceGraph();
                        var remainingEdges = new List<object>();
                        foreach (var rec in targetVariables) {
                            string varPath = targetVarPaths[rec.Id];
                            var midIncoming = ScalarIncomingEdges(midGraph, varPath);
                            foreach (var edge in midIncoming) {
                                remainingEdges.Add(new Dictionary<string, object> {
                                    {"name", rec.Name},
                                    {"source", edge.Source},
                                    {"target", edge.Target}
                                });
                            }
                        }
                        result["remaining_device_edges"] = remainingEdges.Count;
                        if (remainingEdges.Count > 0) {
                            result["remaining_edges_detail"] = remainingEdges;
                            throw new InvalidOperationException(
                                "Registered reference edges still remain after channel delete (" + remainingEdges.Count +
                                "); scalar delete aborted with zero dangling channels and unsaved disk.");
                        }

                        // Re-verify exact indices in data_view_vector (manager + 0x88) right before calling DataDeleteIndices
                        result["operation_phase"] = "delete_scalar_variables";
                        var liveViewPtrs = ReadVariableViewPointers(dataMgr);
                        var liveViewMap = new Dictionary<IntPtr, int>(liveViewPtrs.Count);
                        for (int i = 0; i < liveViewPtrs.Count; i++) liveViewMap[liveViewPtrs[i]] = i;

                        var deleteViewIndices = new List<int>(targetVariables.Count);
                        foreach (var rec in targetVariables) {
                            int viewIdx;
                            Require(liveViewMap.TryGetValue(rec.Object, out viewIdx),
                                "Target Stu variable disappeared from variable view vector before delete: " + rec.Name);
                            Require(Abi.IsTable(rec.Object, "data_object") &&
                                context.Word(rec.Object, "data_native_id") == rec.Id &&
                                context.Text(rec.Object, "data_name") == rec.Name,
                                "Target Stu variable identity drifted before delete: " + rec.Name);
                            deleteViewIndices.Add(viewIdx);
                        }

                        var deleteDataFn = Abi.Bind<DeleteDataIndicesFn>("data_delete_indices");
                        var setDataDirty = Abi.Bind<SetDeviceModifiableFlag>("set_data_module_dirty");
                        var refreshData = Abi.Bind<NativeVoid>("data_refresh_after_rename");

                        bool dataOk;
                        using (var vec = new NativeUInt32Vector(deleteViewIndices)) {
                            result["read_only"] = false;
                            result["write_attempted"] = result["native_action_executed"] = true;
                            dataOk = deleteDataFn(dataSvc, vec.Header);
                        }
                        Require(dataOk, "VariableObjectManager::DataDeleteIndices returned false.");
                        if (DataDirty(dataMgr) == 0) setDataDirty(dataSvc, 1);
                        setRootMod(context.Root, 1);
                        refreshData(dataSvc);

                        // Readback and verify ALL surviving variables and zero dangling bindings
                        result["operation_phase"] = "verify_scalar_survivors";
                        var afterPtrs = ReadVariablePointers(dataMgr);
                        var afterViewPtrs = ReadVariableViewPointers(dataMgr);
                        Require(afterPtrs.Count == survivingVarSnapshots.Count,
                            "Stu variable count mismatch after delete: expected " + survivingVarSnapshots.Count + ", got " + afterPtrs.Count);
                        // A filtered view need not include every surviving scalar.
                        Require(StuDeletion.Guard.ValidView(liveViewPtrs, afterPtrs, afterViewPtrs),
                            "The Stu variable view lost a visible survivor or contains a deleted or unknown variable.");

                        var afterByObject = new Dictionary<IntPtr, VariableRecord>(afterPtrs.Count);
                        var afterNames = new HashSet<string>(StuNameComparer.Instance);
                        for (int i = 0; i < afterPtrs.Count; i++) {
                            var rec = ReadVariableRecord(afterPtrs[i], i);
                            Require(!targetIdSet.Contains(rec.Id) && !targetNameSet.Contains(rec.Name),
                                "Deleted Stu variable still present after delete: " + rec.Name);
                            afterByObject[rec.Object] = rec;
                            afterNames.Add(rec.Name);
                        }
                        foreach (var exp in survivingVarSnapshots) {
                            VariableRecord act;
                            Require(afterByObject.TryGetValue(exp.Object, out act), "A surviving Stu variable disappeared.");
                            VerifyVariableSurvivor(exp, act);
                        }
                        result["survivor_ids_verified"] = true;

                        // Confirm zero dangling channel bindings across all tag devices
                        var dangling = new List<object>();
                        var finalDevices = EnumerateDevices(devDoc, true);
                        foreach (var dev in finalDevices) {
                            if (!dev.IsTagDevice) continue;
                            foreach (var ch in dev.Channels) {
                                if ((ch.ObjId > 0 && targetIdSet.Contains(ch.ObjId)) ||
                                    (!String.IsNullOrEmpty(ch.VarName) && !afterNames.Contains(ch.VarName))) {
                                    dangling.Add(ChannelReceipt(dev, ch));
                                }
                            }
                        }
                        result["dangling_bindings"] = dangling;
                        Require(dangling.Count == 0, "Dangling channel bindings detected after delete (" + dangling.Count + ").");

                        foreach (var rec in targetVariables) removedVariables.Add(VariableReceipt(rec));
                        result["total_data_count_after"] = afterPtrs.Count;
                    } else {
                        // Channel-only delete: verify all variables untouched
                        var afterPtrs = ReadVariablePointers(dataMgr);
                        Require(afterPtrs.Count == varRecords.Count, "Channel-only delete unexpectedly altered variable count.");
                        var survivors = survivingVarSnapshots.ToDictionary(rec => rec.Object);
                        for (int i = 0; i < afterPtrs.Count; ++i) {
                            VariableSnapshot before;
                            Require(survivors.TryGetValue(afterPtrs[i], out before) && survivors.Remove(afterPtrs[i]),
                                "Channel-only delete replaced a variable object.");
                            VerifyVariableSurvivor(before, ReadVariableRecord(afterPtrs[i], i));
                        }
                        result["survivor_ids_verified"] = true;
                        result["remaining_device_edges"] = 0;
                    }

                    // Data deletion can update the graph again after channel release.
                    // An independent dotted scalar must survive both operations.
                    if (!isChannelOnly)
                        Require(StuDeletion.Guard.PreservesReferences(refGraph.Select(edge => edge.Key), allowedRemovals,
                            ReadReferenceGraph().Select(edge => edge.Key)),
                            "Stu scalar deletion changed references outside the requested bindings.");
                    result["device_module_dirty"] = isModified(devDoc) != 0;
                    result["data_module_dirty"] = DataDirty(dataMgr) != 0;
                    result["root_module_dirty"] = isModified(context.Root) != 0 || context.Word(context.Root, "document_dirty") != 0;
                    result["native_result_may_be_partial"] = false;
                    result["operation_phase"] = "complete";
                    result["status"] = "deleted_unsaved";
                } catch (InvalidOperationException error) {
                    FailPageWrite(result, error);
                } finally {
                    timer.Stop();
                    result["elapsed_ms"] = Math.Round(timer.Elapsed.TotalMilliseconds, 3);
                }
            }
        }
    }
}
