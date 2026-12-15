using System;
using System.Collections;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string DataCreateBatchAction = "data-create-batch";

        private sealed partial class StuDocument {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr CreateNativeVariable(IntPtr service, IntPtr nameCString, int nativeType);

            private sealed class VariableCreateOutcome {
                internal VariableRecord Record;
                internal bool Created;
                internal bool CommentUpdated;
                internal bool UnitUpdated;

                internal Dictionary<string, object> Value() {
                    var map = Record.Value();
                    map["created"] = Created;
                    map["comment_updated"] = CommentUpdated;
                    map["unit_updated"] = UnitUpdated;
                    return map;
                }
            }

            internal void ApplyDataCreateBatch(object rawOptions, Dictionary<string, object> result) {
                result["write_attempted"] = false;
                result["native_result_may_be_partial"] = false;
                result["data_module_saved"] = false;
                result["project_saved"] = false;
                result["automatic_retry"] = false;
                result["operation_phase"] = "validate_preimage";
                var createdItems = new List<object>();
                result["records"] = createdItems;
                try {
                    VerifyFeature(Abi, DataCreateBatchAction);
                    var options = StuNativeProfile.Map(rawOptions);
                    foreach (string key in options.Keys)
                        Require(key == "variables" || key == "save" || key == "allow_dirty",
                            "Stu data-create-batch accepts variables, save and allow_dirty.");
                    Require(options.ContainsKey("variables"), "Stu data-create-batch requires a variables array.");
                    var rawList = options["variables"] as IEnumerable;
                    Require(rawList != null && !(options["variables"] is string), "Stu variables option must be an array.");

                    bool save = ReadBoolOption(options, "save", true);
                    bool allowDirty = ReadBoolOption(options, "allow_dirty", false);

                    var requests = new List<Dictionary<string, object>>();
                    var seenNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    foreach (object item in rawList) {
                        var spec = StuNativeProfile.Map(item);
                        string name = NativeEngineeringDeliveryLayout.Value(spec, "name");
                        Require(!String.IsNullOrWhiteSpace(name) && name.Length <= 256 &&
                            name.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0,
                            "Invalid Stu variable name: " + name);
                        Require(seenNames.Add(name), "Duplicate Stu variable name in batch: " + name);
                        Require(spec.ContainsKey("native_type"), "Variable spec missing native_type: " + name);
                        int nativeType = StuNativeProfile.Number(spec["native_type"]);
                        Require(nativeType == 1 || nativeType == 2 || nativeType == 3,
                            "Stu data-create-batch supports scalar native_type 1 (Bool), 2 (Numeric) or 3 (String): " + name);
                        if (spec.ContainsKey("comment") && spec["comment"] != null) {
                            string c = spec["comment"] as string;
                            Require(c != null && c.Length <= 32768 && c.IndexOf('\0') < 0, "Invalid comment for variable: " + name);
                        }
                        if (spec.ContainsKey("unit") && spec["unit"] != null) {
                            string u = spec["unit"] as string;
                            Require(u != null && u.Length <= 32768 && u.IndexOf('\0') < 0, "Invalid unit for variable: " + name);
                        }
                        requests.Add(spec);
                    }
                    Require(requests.Count > 0, "Stu data-create-batch requires at least one variable specification.");

                    IntPtr manager = DataManager();
                    IntPtr service = IntPtr.Add(manager, Abi.Offset("data_manager_service"));
                    Abi.CheckSlot(service, "data_service", 4, "data_create_variable");
                    Abi.CheckSlot(service, "data_service", 2, "save_data_module");
                    Abi.CheckSlot(service, "data_service", 40, "set_data_module_dirty");
                    Abi.CheckSlot(service, "data_service", 42, "prepare_data_save");
                    Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                    Abi.CheckSlot(context.Root, "root", 27, "set_root_modified");
                    Abi.CheckSlot(context.Root, "root", 34, "save_root");

                    var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                    if (!allowDirty) {
                        Require(isModified(context.Root) == 0 && DataDirty(manager) == 0,
                            "The current Stu project or real-time database has unsaved changes.");
                    }

                    var existingMap = BuildVariableLookup(manager);
                    var creator = Abi.Bind<CreateNativeVariable>("data_create_variable");
                    var setComment = Abi.Bind<SetVariableText>("set_data_comment");
                    var setUnit = Abi.Bind<SetVariableText>("set_data_unit");

                    // Pre-validate type conflicts before mutating anything
                    foreach (var spec in requests) {
                        string name = NativeEngineeringDeliveryLayout.Value(spec, "name");
                        int nativeType = StuNativeProfile.Number(spec["native_type"]);
                        VariableRecord existing;
                        if (existingMap.TryGetValue(name, out existing)) {
                            Require(existing.Kind == nativeType,
                                "Existing Stu variable '" + existing.Name + "' has native_type " + existing.Kind +
                                " which conflicts with requested native_type " + nativeType + ".");
                        }
                    }

                    result["operation_phase"] = "create_variables";
                    result["read_only"] = false;
                    result["write_attempted"] = true;

                    int createdCount = 0;
                    int reusedCount = 0;
                    bool anyMutated = false;

                    foreach (var spec in requests) {
                        string name = NativeEngineeringDeliveryLayout.Value(spec, "name");
                        int nativeType = StuNativeProfile.Number(spec["native_type"]);
                        string comment = spec.ContainsKey("comment") ? spec["comment"] as string : null;
                        string unit = spec.ContainsKey("unit") ? spec["unit"] as string : null;
                        var outcome = EnsureScalarVariable(manager, service, creator, setComment, setUnit,
                            existingMap, name, nativeType, comment, unit);
                        if (outcome.Created) { createdCount++; anyMutated = true; }
                        else reusedCount++;
                        if (outcome.CommentUpdated || outcome.UnitUpdated) anyMutated = true;
                        createdItems.Add(outcome.Value());
                    }

                    result["created_count"] = createdCount;
                    result["reused_count"] = reusedCount;
                    result["total_data_count"] = ReadVariablePointers(manager).Count;

                    if (save && (anyMutated || DataDirty(manager) != 0)) {
                        SaveVariableChanges(manager, service, result);
                    }

                    result["operation_phase"] = "complete";
                    result["status"] = anyMutated
                        ? (save ? "created_and_saved" : "created_unsaved")
                        : "all_reused";
                } catch (InvalidOperationException error) {
                    FailPageWrite(result, error);
                }
            }

            private Dictionary<string, VariableRecord> BuildVariableLookup(IntPtr manager) {
                var pointers = ReadVariablePointers(manager);
                var map = new Dictionary<string, VariableRecord>(pointers.Count, StringComparer.OrdinalIgnoreCase);
                for (int i = 0; i < pointers.Count; i++) {
                    var rec = ReadVariableRecord(pointers[i], i);
                    if (!map.ContainsKey(rec.Name)) map.Add(rec.Name, rec);
                }
                return map;
            }

            private VariableCreateOutcome EnsureScalarVariable(
                IntPtr manager,
                IntPtr service,
                CreateNativeVariable creator,
                SetVariableText setComment,
                SetVariableText setUnit,
                Dictionary<string, VariableRecord> cache,
                string name,
                int nativeType,
                string comment,
                string unit,
                bool preferVectorTail = false) {
                VariableRecord rec;
                bool created = false;
                if (cache.TryGetValue(name, out rec)) {
                    Require(rec.Kind == nativeType,
                        "Existing Stu variable '" + rec.Name + "' has native_type " + rec.Kind +
                        " which conflicts with requested native_type " + nativeType + ".");
                } else {
                    IntPtr objPtr;
                    using (var nativeName = new AuthoringPageString(Abi, name)) {
                        objPtr = creator(service, nativeName.Storage, nativeType);
                    }
                    Require(objPtr != IntPtr.Zero && Abi.IsTable(objPtr, "data_object"),
                        "Stu IVariableService::Create failed to create variable: " + name);
                    int idx = preferVectorTail ? VariableVectorTailIndex(manager, objPtr) : -1;
                    if (idx < 0) {
                        var pointers = ReadVariablePointers(manager);
                        for (int i = pointers.Count - 1; i >= 0; i--) {
                            if (pointers[i] == objPtr) { idx = i; break; }
                        }
                    }
                    Require(idx >= 0, "Newly created Stu variable was not found in the variable vector: " + name);
                    rec = ReadVariableRecord(objPtr, idx);
                    Require(String.Equals(rec.Name, name, StringComparison.OrdinalIgnoreCase) && rec.Kind == nativeType,
                        "Newly created Stu variable readback mismatch for: " + name);
                    cache[rec.Name] = rec;
                    created = true;
                }

                bool commentUpdated = false;
                bool unitUpdated = false;
                if (comment != null && setComment != null && rec.Comment != comment) {
                    IntPtr text = Marshal.StringToHGlobalUni(comment);
                    try { setComment(service, rec.Index, text); }
                    finally { Marshal.FreeHGlobal(text); }
                    rec = ReadVariableRecord(rec.Object, rec.Index);
                    cache[rec.Name] = rec;
                    commentUpdated = true;
                }
                if (unit != null && setUnit != null && rec.Unit != unit) {
                    IntPtr text = Marshal.StringToHGlobalUni(unit);
                    try { setUnit(service, rec.Index, text); }
                    finally { Marshal.FreeHGlobal(text); }
                    rec = ReadVariableRecord(rec.Object, rec.Index);
                    cache[rec.Name] = rec;
                    unitUpdated = true;
                }

                return new VariableCreateOutcome {
                    Record = rec,
                    Created = created,
                    CommentUpdated = commentUpdated,
                    UnitUpdated = unitUpdated
                };
            }

            private int VariableVectorTailIndex(IntPtr manager, IntPtr newObject) {
                IntPtr first = context.Ptr(manager, "data_vector_first");
                IntPtr last = context.Ptr(manager, "data_vector_end");
                IntPtr end = context.Ptr(manager, "data_vector_capacity");
                long firstAddress = unchecked((uint)first.ToInt32());
                long used = (long)unchecked((uint)last.ToInt32()) - firstAddress;
                long capacity = (long)unchecked((uint)end.ToInt32()) - firstAddress;
                if (first == IntPtr.Zero || used < IntPtr.Size || used > capacity ||
                    used > (long)MaxCatalogEntries * IntPtr.Size || used % IntPtr.Size != 0 ||
                    capacity % IntPtr.Size != 0 ||
                    StuNativeProfile.Pointer(last, -IntPtr.Size) != newObject ||
                    context.Ptr(manager, "data_vector_first") != first ||
                    context.Ptr(manager, "data_vector_end") != last ||
                    context.Ptr(manager, "data_vector_capacity") != end)
                    return -1;
                return (int)(used / IntPtr.Size) - 1;
            }
        }
    }
}
