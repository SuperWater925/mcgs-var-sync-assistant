using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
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
                internal int VectorIndex, ChIndex, VarType, DataType, RwDir;
                internal string TagName, VarName;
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
                return ch.ChIndex == -2 || String.Equals(ch.TagName, "通讯状态", StringComparison.Ordinal);
            }

            private static bool IsEditableDeviceEdgeSource(string source, string deviceName) {
                if (String.IsNullOrEmpty(source) || String.IsNullOrEmpty(deviceName)) return false;
                string exact = "MCGS.设备窗口." + deviceName;
                if (String.Equals(source, exact, StringComparison.OrdinalIgnoreCase)) return true;
                if (source.StartsWith("MCGS.设备窗口.", StringComparison.OrdinalIgnoreCase) &&
                    source.EndsWith("." + deviceName, StringComparison.OrdinalIgnoreCase)) return true;
                return false;
            }

            private static bool IsAnyDeviceEdgeSource(string source) {
                return !String.IsNullOrEmpty(source) &&
                    source.StartsWith("MCGS.设备窗口.", StringComparison.OrdinalIgnoreCase);
            }

            private static Dictionary<string, object> ChannelReceipt(string deviceName, ChannelRecord ch) {
                return new Dictionary<string, object> {
                    {"device", deviceName},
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
                    VectorIndex = ch.VectorIndex,
                    ChIndex = ch.ChIndex,
                    VarType = ch.VarType,
                    DataType = ch.DataType,
                    RwDir = ch.RwDir,
                    TagName = ch.TagName,
                    VarName = ch.VarName
                };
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

            private static bool IsS7PlusDevice(DeviceRecord dev) {
                return dev != null && !String.IsNullOrEmpty(dev.UiPath) &&
                    String.Equals(Path.GetFileName(dev.UiPath), S7PlusDriverName, StringComparison.OrdinalIgnoreCase);
            }

            private static void RejectDelete(Dictionary<string, object> result, string code, string message) {
                result["ok"] = false;
                result["code"] = code;
                result["status"] = "preflight_refused";
                result["error"] = message;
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
                    string parseError = StuDeletion.DeleteContract.Parse(action, options, out req);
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
                    var varPointers = ReadVariablePointers(dataMgr);
                    var varRecords = new List<VariableRecord>(varPointers.Count);
                    var varByName = new Dictionary<string, VariableRecord>(varPointers.Count, StringComparer.OrdinalIgnoreCase);
                    var varByPtr = new Dictionary<IntPtr, VariableRecord>(varPointers.Count);
                    for (int i = 0; i < varPointers.Count; i++) {
                        var rec = ReadVariableRecord(varPointers[i], i);
                        varRecords.Add(rec);
                        if (!varByName.ContainsKey(rec.Name)) varByName.Add(rec.Name, rec);
                        varByPtr[rec.Object] = rec;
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

                    // Build editable device lookup
                    var editableByName = new Dictionary<string, DeviceRecord>(StringComparer.Ordinal);
                    var ambiguousEditable = new HashSet<string>(StringComparer.Ordinal);
                    var nonTagDevices = new List<DeviceRecord>();
                    foreach (var dev in allDevices) {
                        if (dev.IsTagDevice && dev.DataTagPointer != IntPtr.Zero && dev.HelperPointer != IntPtr.Zero) {
                            if (editableByName.ContainsKey(dev.Name)) ambiguousEditable.Add(dev.Name);
                            else editableByName.Add(dev.Name, dev);
                        } else if (dev.Depth > 0) {
                            nonTagDevices.Add(dev);
                        }
                    }

                    var channelsByDevice = new Dictionary<string, List<ChannelRecord>>(StringComparer.Ordinal);
                    var targetVariables = new List<VariableRecord>();
                    var targetVarPaths = new Dictionary<int, string>();
                    var incomingReceipt = new List<object>();
                    var externalRefs = new List<object>();

                    if (isChannelOnly) {
                        if (ambiguousEditable.Contains(req.Device)) {
                            RejectDelete(result, "ambiguous_device", "Target Stu device name is ambiguous: " + req.Device);
                            return;
                        }
                        DeviceRecord targetDev;
                        if (!editableByName.TryGetValue(req.Device, out targetDev)) {
                            RejectDelete(result, "device_not_editable",
                                "Target Stu device was not found or is not an editable tag device: " + req.Device);
                            return;
                        }
                        var byTag = new Dictionary<string, List<ChannelRecord>>(StringComparer.Ordinal);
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
                            if (IsStatusChannel(ch) || StuDeletion.Guard.IsSystem(ch.VarName ?? String.Empty)) {
                                RejectDelete(result, "protected_channel",
                                    "Cannot delete protected status or system channel: " + ch.TagName);
                                return;
                            }
                            selected.Add(ch);
                        }
                        bool hasStatusRow = targetDev.Channels.Any(IsStatusChannel);
                        if (selected.Count < 1 || (hasStatusRow && selected.Count >= targetDev.Channels.Count) ||
                            selected.Count > targetDev.Channels.Count) {
                            RejectDelete(result, "unsafe_delete_count",
                                "Refusing channel delete count " + selected.Count + " of " + targetDev.Channels.Count +
                                " on " + targetDev.Name + ".");
                            return;
                        }
                        channelsByDevice[targetDev.Name] = selected;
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
                            if (sel.Id.HasValue && (uint)rec.Id != sel.Id.Value) {
                                RejectDelete(result, "variable_identity_mismatch",
                                    "Stu variable '" + rec.Name + "' native_id is " + rec.Id + ", expected " + sel.Id.Value + ".");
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
                            var incoming = IncomingEdges(refGraph, varPath);
                            foreach (var edge in incoming) {
                                incomingReceipt.Add(new Dictionary<string, object> {
                                    {"source", edge.Source},
                                    {"target", edge.Target}
                                });
                            }

                            var boundDevices = new HashSet<string>(StringComparer.Ordinal);
                            foreach (var dev in allDevices) {
                                if (String.Equals(rec.Name, dev.Name + "_通讯状态", StringComparison.OrdinalIgnoreCase)) {
                                    RejectDelete(result, "status_binding",
                                        "Cannot delete device communication-status variable: " + rec.Name);
                                    return;
                                }
                                if (!dev.IsTagDevice) continue;
                                foreach (var ch in dev.Channels) {
                                    if (!String.Equals(ch.VarName, rec.Name, StringComparison.OrdinalIgnoreCase)) continue;
                                    if (IsStatusChannel(ch)) {
                                        RejectDelete(result, "status_binding",
                                            "Cannot delete variable bound to protected status channel: " + rec.Name);
                                        return;
                                    }
                                    if (!editableByName.ContainsKey(dev.Name) || ambiguousEditable.Contains(dev.Name)) {
                                        externalRefs.Add(new Dictionary<string, object> {
                                            {"name", rec.Name},
                                            {"source", "uneditable_device:" + dev.Name + ":" + ch.TagName},
                                            {"target", varPath}
                                        });
                                        continue;
                                    }
                                    boundDevices.Add(dev.Name);
                                    if (!req.IncludeBindings) {
                                        externalRefs.Add(new Dictionary<string, object> {
                                            {"name", rec.Name},
                                            {"source", dev.Name + ":" + ch.TagName},
                                            {"target", varPath}
                                        });
                                    } else if (selectedChannelPtrs.Add(ch.Info)) {
                                        List<ChannelRecord> devList;
                                        if (!channelsByDevice.TryGetValue(dev.Name, out devList)) {
                                            devList = new List<ChannelRecord>();
                                            channelsByDevice.Add(dev.Name, devList);
                                        }
                                        devList.Add(ch);
                                    }
                                }
                            }

                            // Check every registered incoming edge
                            foreach (var edge in incoming) {
                                bool coveredByEditableDevice = false;
                                if (req.IncludeBindings) {
                                    foreach (string devName in boundDevices) {
                                        if (IsEditableDeviceEdgeSource(edge.Source, devName)) {
                                            coveredByEditableDevice = true;
                                            break;
                                        }
                                    }
                                }
                                if (!coveredByEditableDevice) {
                                    externalRefs.Add(new Dictionary<string, object> {
                                        {"name", rec.Name},
                                        {"source", edge.Source},
                                        {"target", edge.Target}
                                    });
                                }
                            }

                            // If native presence reports a reference when graph had 0 incoming edges, refuse conservatively
                            if (refState.Status != 0 && incoming.Count == 0) {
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

                        // Check delete-count guard on every affected device BEFORE any mutation
                        foreach (var pair in channelsByDevice) {
                            DeviceRecord dev = editableByName[pair.Key];
                            bool hasStatusRow = dev.Channels.Any(IsStatusChannel);
                            if (pair.Value.Count < 1 || (hasStatusRow && pair.Value.Count >= dev.Channels.Count) ||
                                pair.Value.Count > dev.Channels.Count) {
                                RejectDelete(result, "unsafe_delete_count",
                                    "Refusing channel delete count " + pair.Value.Count + " of " + dev.Channels.Count +
                                    " on " + dev.Name + ".");
                                return;
                            }
                        }
                    }

                    // Upfront slot verification on every affected device before mutating anything
                    var deviceSnapshots = new Dictionary<string, List<ChannelSnapshot>>(StringComparer.Ordinal);
                    var notifyModelByDevice = new Dictionary<string, object>(StringComparer.Ordinal);
                    foreach (var pair in channelsByDevice) {
                        DeviceRecord dev = editableByName[pair.Key];
                        Abi.CheckSlot(dev.Pointer, "device_dll_tag", 27, "dev_obj_refresh_view");
                        Abi.CheckSlot(dev.Pointer, "device_dll_tag", 37, "dev_obj_set_modified");
                        Abi.CheckSlot(dev.HelperPointer, "device_dll_tag_helper", 30, "device_helper_set_modified");
                        Abi.CheckSlot(dev.DataTagPointer, "device_data_tag", 27, "device_data_delete_channels");
                        Abi.CheckSlot(dev.DataTagPointer, "device_data_tag", 48, "device_data_sync_channels");
                        var snaps = new List<ChannelSnapshot>(dev.Channels.Count);
                        foreach (var ch in dev.Channels) snaps.Add(SnapshotChannel(ch));
                        deviceSnapshots[dev.Name] = snaps;
                        notifyModelByDevice[dev.Name] = dev.DataNotifyModel != 0;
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
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    result["native_action_executed"] = true;

                    // Phase 1: Delete device channels (always before deleting scalars!)
                    if (channelsByDevice.Count > 0) {
                        result["operation_phase"] = "delete_device_channels";
                        foreach (var pair in channelsByDevice) {
                            DeviceRecord dev = editableByName[pair.Key];
                            var toDelete = pair.Value;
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
                            var afterChannels = ReadDeviceChannels(dev.DataTagPointer, IsS7PlusDevice(dev));
                            var beforeSnaps = deviceSnapshots[dev.Name];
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
                                Require(act.Info == exp.Info &&
                                    String.Equals(act.TagName, exp.TagName, StringComparison.Ordinal) &&
                                    String.Equals(act.VarName, exp.VarName, StringComparison.Ordinal) &&
                                    act.VarType == exp.VarType && act.DataType == exp.DataType && act.RwDir == exp.RwDir,
                                    "Surviving channel identity changed after delete on " + dev.Name + " at index " + i + ": " + exp.TagName);
                                if (exp.ChIndex == -2 || String.Equals(exp.TagName, "通讯状态", StringComparison.Ordinal)) {
                                    Require(act.ChIndex == -2, "Protected status channel ch_index changed after delete on " + dev.Name);
                                }
                            }

                            // Unregister ObjectModel device->variable reference edges for any variable
                            // that no longer has ANY remaining channel on this device.
                            var remainingVarNamesOnDev = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var act in afterChannels) {
                                if (!String.IsNullOrEmpty(act.VarName)) remainingVarNamesOnDev.Add(act.VarName);
                            }
                            var clearedVarNamesOnDev = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                            foreach (var ch in toDelete) {
                                if (!String.IsNullOrEmpty(ch.VarName) && !remainingVarNamesOnDev.Contains(ch.VarName))
                                    clearedVarNamesOnDev.Add(ch.VarName);
                            }
                            if (clearedVarNamesOnDev.Count > 0) {
                                var currentGraph = ReadReferenceGraph();
                                foreach (string clearedVar in clearedVarNamesOnDev) {
                                    VariableRecord varRec;
                                    string targetPath = varByName.TryGetValue(clearedVar, out varRec)
                                        ? ReferencePath(varRec.Object)
                                        : ("MCGS.数据对象." + clearedVar);
                                    foreach (var edge in currentGraph) {
                                        if (IsEditableDeviceEdgeSource(edge.Source, dev.Name) &&
                                            UnderReferencePath(edge.Target, targetPath)) {
                                            using (var srcStr = new AuthoringPageString(Abi, edge.Source))
                                            using (var dstStr = new AuthoringPageString(Abi, edge.Target)) {
                                                unregisterEdgeFn(refModel, srcStr.Storage, dstStr.Storage);
                                            }
                                        }
                                    }
                                }
                            }

                            foreach (var ch in toDelete) removedChannels.Add(ChannelReceipt(dev.Name, ch));
                        }
                        result["survivor_channel_identity_verified"] = true;
                    } else {
                        result["survivor_channel_identity_verified"] = true;
                    }

                    // Phase 2: Delete scalar variables (only for data-delete-batch)
                    if (!isChannelOnly) {
                        result["operation_phase"] = "verify_zero_device_edges_before_scalar_delete";
                        var midDevices = EnumerateDevices(devDoc, true);
                        var targetNameSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        foreach (var rec in targetVariables) targetNameSet.Add(rec.Name);

                        var remainingBindings = new List<object>();
                        foreach (var dev in midDevices) {
                            if (!dev.IsTagDevice) continue;
                            foreach (var ch in dev.Channels) {
                                if (!String.IsNullOrEmpty(ch.VarName) && targetNameSet.Contains(ch.VarName)) {
                                    remainingBindings.Add(ChannelReceipt(dev.Name, ch));
                                }
                            }
                        }
                        Require(remainingBindings.Count == 0,
                            "Target variable still has bound device channels after channel delete (" + remainingBindings.Count + ").");

                        var midGraph = ReadReferenceGraph();
                        var remainingEdges = new List<object>();
                        foreach (var rec in targetVariables) {
                            string varPath = targetVarPaths[rec.Id];
                            var midIncoming = IncomingEdges(midGraph, varPath);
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
                        Require(afterViewPtrs.Count == survivingVarSnapshots.Count,
                            "Stu variable view count mismatch after delete: expected " + survivingVarSnapshots.Count + ", got " + afterViewPtrs.Count);

                        var afterById = new Dictionary<int, VariableRecord>(afterPtrs.Count);
                        var afterNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                        for (int i = 0; i < afterPtrs.Count; i++) {
                            var rec = ReadVariableRecord(afterPtrs[i], i);
                            Require(!targetIdSet.Contains(rec.Id) && !targetNameSet.Contains(rec.Name),
                                "Deleted Stu variable still present after delete: " + rec.Name);
                            afterById[rec.Id] = rec;
                            afterNames.Add(rec.Name);
                        }
                        foreach (var exp in survivingVarSnapshots) {
                            VariableRecord act;
                            Require(afterById.TryGetValue(exp.Id, out act) &&
                                act.Object == exp.Object &&
                                act.Kind == exp.Kind &&
                                act.Name == exp.Name &&
                                act.Comment == exp.Comment &&
                                act.Unit == exp.Unit &&
                                act.Initial == exp.Initial,
                                "Surviving Stu variable identity/metadata changed after delete: " + exp.Name + " (id=" + exp.Id + ")");
                        }
                        result["survivor_ids_verified"] = true;

                        // Confirm zero dangling channel bindings across all tag devices
                        var dangling = new List<object>();
                        var finalDevices = EnumerateDevices(devDoc, true);
                        foreach (var dev in finalDevices) {
                            if (!dev.IsTagDevice) continue;
                            foreach (var ch in dev.Channels) {
                                if (!String.IsNullOrEmpty(ch.VarName) && !afterNames.Contains(ch.VarName)) {
                                    dangling.Add(ChannelReceipt(dev.Name, ch));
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
                        result["survivor_ids_verified"] = true;
                        result["remaining_device_edges"] = 0;
                    }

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
