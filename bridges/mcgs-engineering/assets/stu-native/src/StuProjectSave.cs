using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string ProjectSaveAction = "project-save";

        private sealed partial class StuDocument {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void SaveDeviceModule(IntPtr modifiable);
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void SetDeviceModifiableFlag(IntPtr modifiable, byte dirty);

            internal void ApplyProjectSave(object rawOptions, Dictionary<string, object> result) {
                result["write_attempted"] = false;
                result["native_result_may_be_partial"] = false;
                result["device_module_saved"] = false;
                result["data_module_saved"] = false;
                result["project_saved"] = false;
                result["automatic_retry"] = false;
                result["operation_phase"] = "validate_preimage";
                try {
                    VerifyFeature(Abi, ProjectSaveAction);
                    var options = rawOptions == null ? new Dictionary<string, object>() : StuNativeProfile.Map(rawOptions);
                    foreach (string key in options.Keys)
                        Require(key == "save_device" || key == "save_data" || key == "force",
                            "Stu project-save accepts optional save_device, save_data and force.");
                    bool force = ReadBoolOption(options, "force", false);
                    bool forceDevice = force || ReadBoolOption(options, "save_device", false);
                    bool forceData = force || ReadBoolOption(options, "save_data", false);

                    PersistProject(forceDevice, forceData, true, force, result);
                    result["operation_phase"] = "complete";
                    bool anySaved = Object.Equals(result["device_module_saved"], true) ||
                                    Object.Equals(result["data_module_saved"], true) ||
                                    Object.Equals(result["project_saved"], true);
                    result["status"] = anySaved ? "project_saved" : "already_clean";
                } catch (InvalidOperationException error) {
                    FailPageWrite(result, error);
                }
            }

            private Dictionary<string, int> ReadVariableIdMap(IntPtr dataMgr) {
                var pointers = ReadVariablePointers(dataMgr);
                var map = new Dictionary<string, int>(pointers.Count, StringComparer.OrdinalIgnoreCase);
                for (int i = 0; i < pointers.Count; i++) {
                    var rec = ReadVariableRecord(pointers[i], i);
                    if (!map.ContainsKey(rec.Name)) map.Add(rec.Name, rec.Id);
                }
                return map;
            }

            private static List<Dictionary<string, object>> DiffVariableIdMaps(
                Dictionary<string, int> before, Dictionary<string, int> after) {
                var changes = new List<Dictionary<string, object>>();
                foreach (var kv in after) {
                    int prev;
                    if (before.TryGetValue(kv.Key, out prev) && prev != kv.Value) {
                        changes.Add(new Dictionary<string, object> {
                            {"name", kv.Key},
                            {"before_id", prev},
                            {"after_id", kv.Value}
                        });
                    }
                }
                return changes;
            }

            private void VerifyAllTagChannelObjIds(IntPtr devDoc, Dictionary<string, int> finalIds, bool strictNonZero) {
                var devices = EnumerateDevices(devDoc, true);
                foreach (var dev in devices) {
                    if (!dev.IsTagDevice) continue;
                    foreach (var ch in dev.Channels) {
                        if (String.IsNullOrEmpty(ch.VarName)) continue;
                        if (ch.ChIndex == -2 ||
                            String.Equals(ch.TagName, "\u901A\u8BAF\u72B6\u6001", StringComparison.Ordinal) ||
                            String.Equals(ch.TagName, "\u901A\u4FE1\u72B6\u6001", StringComparison.Ordinal))
                            continue;
                        int expectedId;
                        Require(finalIds.TryGetValue(ch.VarName, out expectedId),
                            "Post-save Stu device channel references missing variable: " + dev.Name + "/" + ch.TagName + " -> " + ch.VarName);
                        if (ch.ObjId == expectedId) continue;
                        if (!strictNonZero && ch.ObjId == 0) continue;
                        Require(false,
                            "Post-save Stu device channel obj_id mismatch: " + dev.Name + "/" + ch.TagName +
                            " -> " + ch.VarName + " has obj_id=" + ch.ObjId + ", expected ObjData id=" + expectedId + ".");
                    }
                }
            }

            private void PersistProject(bool forceDevice, bool forceData, bool saveRoot, bool forceRoot,
                Dictionary<string, object> result) {
                context.RequireProject();
                IntPtr devMgr = DeviceManager();
                IntPtr devDoc = DeviceDocument(devMgr);
                IntPtr devMod = IntPtr.Add(devMgr, Abi.Offset("device_manager_modifiable"));
                Abi.CheckTable(devMod, "device_modifiable");
                Abi.CheckSlot(devMod, "device_modifiable", 2, "device_save_data");
                Abi.CheckSlot(devMod, "device_modifiable", 3, "device_set_modified");
                Abi.CheckSlot(devDoc, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(devDoc, "lifecycle_device_document", 27, "device_doc_set_modified");
                Abi.CheckSlot(devDoc, "lifecycle_device_document", 83, "device_doc_save_data");

                IntPtr dataMgr = DataManager();
                IntPtr dataSvc = IntPtr.Add(dataMgr, Abi.Offset("data_manager_service"));
                Abi.CheckSlot(dataSvc, "data_service", 2, "save_data_module");
                Abi.CheckSlot(dataSvc, "data_service", 40, "set_data_module_dirty");
                Abi.CheckSlot(dataSvc, "data_service", 42, "prepare_data_save");

                Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(context.Root, "root", 27, "set_root_modified");
                Abi.CheckSlot(context.Root, "root", 34, "save_root");

                var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                var saveDevice = Abi.Bind<SaveDeviceModule>("device_save_data");
                var setDeviceMod = Abi.Bind<SetDeviceModifiableFlag>("device_set_modified");
                var setDataDirty = Abi.Bind<SetDeviceModifiableFlag>("set_data_module_dirty");
                var saveData = Abi.Bind<SaveDataModule>("save_data_module");
                var setRootMod = Abi.Bind<SetNativeFlag>("set_root_modified");
                var storeRoot = Abi.Bind<SaveRoot>("save_root");

                bool devDirtyBefore = isModified(devDoc) != 0;
                bool dataDirtyBefore = DataDirty(dataMgr) != 0;
                bool rootDirtyBefore = isModified(context.Root) != 0 || context.Word(context.Root, "document_dirty") != 0;
                result["device_dirty_before"] = devDirtyBefore;
                result["data_dirty_before"] = dataDirtyBefore;
                result["root_dirty_before"] = rootDirtyBefore;

                var beforeIds = ReadVariableIdMap(dataMgr);

                // 1. Save ObjData FIRST so any native ReassignAllVariableIDs (0x8039f0)
                //    runs BEFORE WndDevice is serialized.
                bool didData = false;
                if (forceData || dataDirtyBefore) {
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    result["operation_phase"] = "save_data_module";
                    if (!dataDirtyBefore) setDataDirty(dataSvc, 1);
                    bool moduleSaved = saveData(dataSvc);
                    result["native_data_module_save_return"] = moduleSaved;
                    Require(moduleSaved && DataDirty(dataMgr) == 0, "The original Stu real-time database did not save.");
                    didData = true;
                    result["data_module_saved"] = true;
                }

                // 2. If save_data_module compacted surviving ObjData IDs (e.g. after deleting a
                //    middle variable), re-run official F4 CompileProject() right now so every
                //    device channel ch.obj_id (and compiled bindings) re-resolves to the exact
                //    new ObjData IDs before WndDevice and Root are persisted.
                var afterDataIds = ReadVariableIdMap(dataMgr);
                var reindexed = DiffVariableIdMaps(beforeIds, afterDataIds);
                bool idsReindexed = reindexed.Count > 0;
                result["ids_reindexed"] = idsReindexed;
                result["reindexed_variable_count"] = reindexed.Count;
                result["post_save_compile_ran"] = false;
                if (idsReindexed) {
                    result["operation_phase"] = "recompile_after_id_reindex";
                    var compileReceipt = new Dictionary<string, object>();
                    CompileProject(context, compileReceipt);
                    bool compOk = Object.Equals(
                        compileReceipt.ContainsKey("native_compile_verified") ? compileReceipt["native_compile_verified"] : null,
                        true);
                    int compErrors = (compileReceipt.ContainsKey("errors") && compileReceipt["errors"] is int)
                        ? (int)compileReceipt["errors"]
                        : -1;
                    result["post_save_compile_ran"] = true;
                    result["post_save_compile_verified"] = compOk;
                    result["post_save_compile_errors"] = compErrors;
                    Require(compOk && compErrors == 0,
                        "Stu post-reindex F4 compile failed after ObjData ID compaction (errors=" + compErrors + ").");
                    forceDevice = true;
                }

                // 3. Save WndDevice SECOND with synced ch.obj_id values!
                bool didDev = false;
                if (forceDevice || devDirtyBefore || isModified(devDoc) != 0) {
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    result["operation_phase"] = "save_device_module";
                    setDeviceMod(devMod, 1);
                    Require(isModified(devDoc) == 1, "Stu did not mark the device document modified before saving.");
                    saveDevice(devMod);
                    if (isModified(devDoc) != 0) {
                        // When no device view is open, C0DocDev::SaveData persists WndDevice without clearing m_bModified.
                        setDeviceMod(devMod, 0);
                    }
                    Require(isModified(devDoc) == 0, "Stu device document remained modified after save.");
                    didDev = true;
                    result["device_module_saved"] = true;
                }

                // 4. Save Root THIRD (ObjData IDs are already canonical 0..N-1 so no further shift occurs).
                if (saveRoot && (forceRoot || didDev || didData || rootDirtyBefore)) {
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    result["operation_phase"] = "save_root";
                    setRootMod(context.Root, 1);
                    Require(context.Word(context.Root, "document_dirty") == 1, "Stu did not mark the original root modified.");
                    IntPtr filename = Marshal.StringToHGlobalUni(context.Project);
                    try {
                        int saved = storeRoot(context.Root, filename);
                        result["native_root_save_return"] = saved;
                        Require(saved == 1 && context.Word(context.Root, "document_dirty") == 0 && isModified(context.Root) == 0,
                            "The original Stu root did not save cleanly.");
                    } finally {
                        Marshal.FreeHGlobal(filename);
                    }
                    result["project_saved"] = true;
                }

                // 5. Hard post-save verification: no further ObjData ID shift AND every bound tag channel
                //    matches its exact ObjData native_id!
                result["operation_phase"] = "verify_post_save_identities";
                var finalIds = ReadVariableIdMap(dataMgr);
                Require(DiffVariableIdMaps(afterDataIds, finalIds).Count == 0,
                    "Stu ObjData IDs shifted unexpectedly during root save.");
                VerifyAllTagChannelObjIds(devDoc, finalIds, idsReindexed);
                result["channel_obj_ids_verified"] = true;

                result["device_dirty_after"] = isModified(devDoc) != 0;
                result["data_dirty_after"] = DataDirty(dataMgr) != 0;
                result["root_dirty_after"] = isModified(context.Root) != 0 || context.Word(context.Root, "document_dirty") != 0;
            }
        }
    }
}
