using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string SerialDeviceReadAction = "device-serial-config-read";
        private const string SerialDeviceEditAction = "device-serial-config-edit";

        private static void VerifySerialDeviceFeature(StuNativeProfile abi, string action) {
            Require(action == SerialDeviceReadAction || action == SerialDeviceEditAction, "Unknown Stu serial device action.");
            abi.RequireFeature(SerialDeviceReadAction);
            if (action == SerialDeviceEditAction) {
                abi.RequireFeature(SerialDeviceEditAction);
                VerifyFeature(abi, "compile");
            }
        }

        private sealed partial class StuDocument {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate int SaveSerialDeviceDocument(IntPtr document, IntPtr database);

            private sealed class SerialDeviceRecord {
                internal IntPtr Manager, Document, Device;
                internal string[] Path;
                internal string Driver;
                internal int Id, BindingCount;
                internal int[] Codes;
                internal IntPtr[] Children;
                internal SerialBranch Branch;

                internal Dictionary<string, object> Value(StuSerialParameters parameters) {
                    var result = new Dictionary<string, object> {
                        {"path", Path}, {"name", Path[Path.Length - 1]}, {"driver_key", Driver},
                        {"native_class", "CDevHalComm"}, {"native_id", Id},
                        {"child_driver_count", Children.Length}, {"binding_count", BindingCount}
                    };
                    var codes = new Dictionary<string, int>();
                    var unknown = new List<string>();
                    for (int i = 0; i < Codes.Length; ++i) {
                        string field = StuSerialParameters.Fields[i];
                        codes[field] = Codes[i];
                        object semantic = parameters.Decode(i, Codes[i]);
                        if (semantic == null) unknown.Add(field);
                        result[field] = semantic;
                    }
                    result["native_codes"] = codes;
                    if (unknown.Count > 0) result["unresolved_fields"] = unknown;
                    return result;
                }
            }

            internal void ApplySerialDeviceAction(string action, object rawOptions, Dictionary<string, object> result) {
                bool editing = action == SerialDeviceEditAction;
                result["explicit_driver_runtime_calls"] = 0;
                result["operation_phase"] = "validate_preimage";
                result["write_attempted"] = result["native_result_may_be_partial"] = false;
                result["automatic_retry"] = false;
                if (editing) result["device_document_saved"] = result["project_saved"] = false;
                try {
                    VerifySerialDeviceFeature(Abi, action);
                    var options = StuNativeProfile.Map(rawOptions);
                    Require(options.ContainsKey("path") && (!editing || (options.ContainsKey("native_id") &&
                        options.ContainsKey("field") && options.ContainsKey("before") && options.ContainsKey("after"))),
                        "Stu serial edit requires the device path, native ID, field, before and after.");
                    var components = options["path"] as IList;
                    Require(components != null && components.Count > 0, "Missing Stu serial device path.");
                    var path = new string[components.Count];
                    for (int i = 0; i < path.Length; ++i) {
                        path[i] = components[i] as string;
                        Require(!String.IsNullOrWhiteSpace(path[i]) && path[i].IndexOf('\0') < 0, "Invalid device path component.");
                    }
                    int? requestedId = options.ContainsKey("native_id") ?
                        (int?)StuNativeProfile.Number(options["native_id"]) : null;
                    SerialDeviceRecord before = ReadSerialDevice(path, requestedId);
                    var parameters = StuSerialParameters.Current();
                    result["serial_options"] = parameters.Options();
                    result["record"] = before.Value(parameters);
                    result["device_document_dirty"] = context.Word(before.Document, "document_dirty") != 0;
                    result["project_dirty"] = context.Word(context.Root, "document_dirty") != 0;
                    if (editing) {
                        int index = Array.IndexOf(StuSerialParameters.Fields, options["field"] as string);
                        Require(index >= 0, "Unknown Stu serial field.");
                        int oldCode = parameters.Encode(index, options["before"]);
                        int newCode = parameters.Encode(index, options["after"]);
                        Require(before.Codes[index] == oldCode && oldCode != newCode,
                            "The serial device ID or parameter differs from the requested preimage.");
                        SaveSerialField(before, index, newCode, parameters, result);
                    }
                    result["operation_phase"] = "complete";
                    result["status"] = editing ? "serial_config_saved" : "serial_config_read";
                } catch (InvalidOperationException error) {
                    FailSerialWrite(result, error);
                } catch (KeyNotFoundException error) {
                    FailSerialWrite(result, new InvalidOperationException("Incomplete Stu serial device layout.", error));
                } catch (IOException error) {
                    FailSerialWrite(result, error);
                } catch (UnauthorizedAccessException error) {
                    FailSerialWrite(result, error);
                }
            }

            // Walk only the selected branch. Do not ask any child driver
            // to initialize, enumerate channels, or touch a serial port.
            private IntPtr[] SerialRoots(IntPtr list) {
                int count = context.Word(list, "serial_device_list_count");
                Require(count >= 0, "Invalid Stu device list size.");
                var roots = new List<IntPtr>();
                var seen = new HashSet<IntPtr>();
                IntPtr node = context.Ptr(list, "serial_device_list_head");
                IntPtr previous = IntPtr.Zero;
                while (node != IntPtr.Zero) {
                    Require(roots.Count < count && seen.Add(node) &&
                        context.Ptr(node, "serial_device_node_previous") == previous,
                        "Invalid or cyclic Stu device list.");
                    roots.Add(context.Ptr(node, "serial_device_node_object"));
                    previous = node;
                    node = context.Ptr(node, "serial_device_node_next");
                }
                Require(roots.Count == count && previous == context.Ptr(list, "serial_device_list_tail"),
                    "The Stu device list changed during enumeration.");
                return roots.ToArray();
            }

            private IntPtr[] SerialChildren(IntPtr device) {
                IntPtr array = IntPtr.Add(device, Abi.Offset("serial_device_children"));
                Abi.CheckTable(array, "serial_device_children");
                int count = context.Word(array, "serial_device_array_count");
                Require(count >= 0 && count <= Int32.MaxValue / IntPtr.Size, "Invalid Stu child array size.");
                if (count == 0) return new IntPtr[0];
                IntPtr data = context.Ptr(array, "pointer_array_data");
                Require(StuNativeProfile.Readable(data, count * IntPtr.Size, false), "Invalid Stu child array data.");
                var children = new List<IntPtr>();
                for (int i = 0; i < count; ++i)
                    children.Add(StuNativeProfile.Pointer(data, i * IntPtr.Size));
                Require(count == context.Word(array, "serial_device_array_count") &&
                    data == context.Ptr(array, "pointer_array_data"), "The Stu child array changed during enumeration.");
                return children.ToArray();
            }

            private sealed class SerialBranch {
                internal SerialBranch Parent;
                internal IntPtr Device;
                internal IntPtr[] Siblings;
                internal string Name;

                internal bool SameAs(SerialBranch other) {
                    for (var node = this; node != null; node = node.Parent) {
                        if (other == null || node.Device != other.Device ||
                            !node.Siblings.SequenceEqual(other.Siblings)) return false;
                        other = other.Parent;
                    }
                    return other == null;
                }
            }

            // A duplicate ancestor name need not imply a duplicate full path.
            // Keep only matching branches, then disambiguate the final device by ID.
            private SerialBranch SelectSerialBranch(IntPtr[] roots, string[] expected, int? requestedId) {
                var branches = new List<SerialBranch> { null };
                var seen = new HashSet<IntPtr>();
                for (int level = 0; level < expected.Length; ++level) {
                    var matches = new List<SerialBranch>();
                    foreach (var parent in branches) {
                        IntPtr owner = parent == null ? IntPtr.Zero : parent.Device;
                        IntPtr[] candidates = parent == null ? roots : SerialChildren(owner);
                        foreach (IntPtr candidate in candidates) {
                            if (candidate == IntPtr.Zero) continue;
                            bool isDevice;
                            Abi.TryReadDeviceRtti(candidate, out isDevice);
                            if (!isDevice) continue;
                            string name = context.Text(candidate, "serial_device_name");
                            if (!String.Equals(expected[level], name, StringComparison.OrdinalIgnoreCase)) continue;
                            if (level + 1 == expected.Length && requestedId.HasValue &&
                                context.Word(candidate, "serial_device_id") != requestedId.Value) continue;
                            Require(seen.Add(candidate) && context.Ptr(candidate, "serial_device_parent_object") == owner,
                                "The Stu serial device tree contains a cycle or its parent changed.");
                            matches.Add(new SerialBranch { Parent = parent, Device = candidate,
                                Name = name, Siblings = candidates });
                        }
                    }
                    Require(matches.Count != 0, "The selected Stu serial path or device ID was not found.");
                    branches = matches;
                }
                Require(branches.Count == 1, "Ambiguous Stu serial device path. Specify a unique native_id.");
                return branches[0];
            }

            private SerialDeviceRecord ReadSerialDevice(string[] expected, int? requestedId) {
                context.RequireProject();
                Abi.CheckTable(context.Ptr(context.Root, "root_window_model"), "root_window_model");
                IntPtr manager = Abi.Bind<GetModuleObject>("get_module_object")(1);
                Abi.CheckTable(manager, "serial_device_manager");
                Abi.CheckTable(IntPtr.Add(manager, Abi.Offset("serial_device_manager_service")), "serial_device_manager_service");
                Require(StuNativeProfile.ReadByte(manager, Abi.Offset("serial_device_manager_loaded")) == 1,
                    "The original Stu device module is not loaded.");
                IntPtr document = context.Ptr(manager, "serial_device_manager_document");
                Abi.CheckTable(document, "lifecycle_device_document");
                IntPtr list = IntPtr.Add(document, Abi.Offset("serial_device_document_list"));
                Abi.CheckTable(list, "serial_device_list");
                IntPtr[] roots = SerialRoots(list);
                SerialBranch branch = SelectSerialBranch(roots, expected, requestedId);
                IntPtr device = branch.Device;
                var path = new string[expected.Length];
                int depth = path.Length;
                for (var node = branch; node != null; node = node.Parent) path[--depth] = node.Name;
                Abi.CheckSlot(device, "serial_device_parent", 12, "serial_device_exchange");
                Abi.CheckSlot(device, "serial_device_parent", 14, "serial_device_editor");
                string driver = context.Text(device, "serial_device_driver");
                int id = context.Word(device, "serial_device_id");
                int bindings = context.Word(device, "serial_device_binding_count");
                Require(id >= 0 && bindings >= 0 && context.Ptr(device, "serial_device_owner") == document,
                    "Invalid Stu serial device identity or document owner.");
                IntPtr[] children = SerialChildren(device);
                var codes = new[] {
                    context.Word(device, "serial_device_port"), context.Word(device, "serial_device_baud"),
                    context.Word(device, "serial_device_data_bits"), context.Word(device, "serial_device_stop_bits"),
                    context.Word(device, "serial_device_parity")
                };
                Require(context.Ptr(manager, "serial_device_manager_document") == document &&
                    roots.SequenceEqual(SerialRoots(list)), "The original Stu serial owner changed during inspection.");
                return new SerialDeviceRecord { Manager = manager, Document = document, Device = device, Path = path,
                    Driver = driver, Id = id, Codes = codes, Children = children, Branch = branch, BindingCount = bindings };
            }

            private void SaveSerialField(SerialDeviceRecord before, int index, int newCode,
                    StuSerialParameters parameters, Dictionary<string, object> result) {
                IntPtr modifiedService = IntPtr.Add(before.Manager, Abi.Offset("serial_device_modified_service"));
                Abi.CheckSlot(modifiedService, "serial_device_modified_service", 3, "serial_device_mark_modified");
                Abi.CheckSlot(before.Document, "lifecycle_device_document", 83, "save_serial_device_document");
                Abi.CheckSlot(before.Document, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(before.Document, "lifecycle_device_document", 27, "set_root_modified");
                Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(context.Root, "root", 27, "set_root_modified");
                Abi.CheckSlot(context.Root, "root", 34, "save_root");
                var markDevice = Abi.Bind<SetNativeFlag>("serial_device_mark_modified");
                var markRoot = Abi.Bind<SetNativeFlag>("set_root_modified");
                var saveDevice = Abi.Bind<SaveSerialDeviceDocument>("save_serial_device_document");
                var saveRoot = Abi.Bind<SaveRoot>("save_root");
                var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                IntPtr frame = Abi.Bind<GetApplication>("get_main_frame")();
                Abi.CheckTable(frame, "frame");
                Require(frame == context.Ptr(context.App, "lifecycle_app_main_frame"),
                    "The current Stu application and original main frame differ.");
                result["clean_open_documents"] = VerifyOpenChildrenClean(Abi, frame, isModified, false);
                IntPtr path = Marshal.StringToHGlobalUni(context.Project);
                try {
                    RequireSerialIdentity(before, ReadSerialDevice(before.Path, before.Id), index, before.Codes[index]);
                    Require(context.Word(context.Root, "document_dirty") == 0 && context.Word(before.Document, "document_dirty") == 0 &&
                        isModified(context.Root) == 0 && isModified(before.Document) == 0,
                        "The Stu project and serial device document must be saved before the original configuration check.");

                    result["operation_phase"] = "original_check_before_serial_write";
                    var check = new Dictionary<string, object> { {"ok", true} };
                    result["original_check"] = check;
                    CompileProject(context, check);
                    object verified;
                    Require(check.TryGetValue("native_compile_verified", out verified) && Object.Equals(verified, true),
                        "The current Stu project did not pass the original configuration check.");
                    result["operation_phase"] = "revalidate_after_original_check";
                    context.RequireProject();
                    RequireSerialIdentity(before, ReadSerialDevice(before.Path, before.Id), index, before.Codes[index]);
                    Require(context.Word(context.Root, "root_compile_valid") == 1 &&
                        context.Word(context.Root, "document_dirty") == 0 && context.Word(before.Document, "document_dirty") == 0 &&
                        isModified(context.Root) == 0 && isModified(before.Document) == 0,
                        "The Stu project or serial device changed during the original configuration check.");
                    result["clean_open_documents"] = VerifyOpenChildrenClean(Abi, frame, isModified, false);

                    RequireSerialIdentity(before, ReadSerialDevice(before.Path, before.Id), index, before.Codes[index]);
                    result["previous_record"] = before.Value(parameters);
                    result["modified_field"] = StuSerialParameters.Fields[index];
                    result["operation_phase"] = "write_native_" + StuSerialParameters.Fields[index];
                    result["read_only"] = false;
                    result["write_attempted"] = true;
                    Marshal.WriteInt32(before.Device, Abi.Offset(StuSerialParameters.Roles[index]), newCode);
                    RequireSerialIdentity(before, ReadSerialDevice(before.Path, before.Id), index, newCode);

                    result["operation_phase"] = "save_device_document";
                    markRoot(context.Root, 1);
                    markDevice(modifiedService, 1);
                    Require(context.Word(before.Document, "document_dirty") == 1 &&
                        saveDevice(before.Document, IntPtr.Zero) == 0, "The original Stu serial device document did not save.");
                    markDevice(modifiedService, 0);
                    Require(context.Word(before.Document, "document_dirty") == 0 && isModified(before.Document) == 0,
                        "The original Stu serial device document remains dirty.");
                    result["device_document_saved"] = true;
                    result["device_document_dirty"] = false;

                    RequireSerialIdentity(before, ReadSerialDevice(before.Path, before.Id), index, newCode);
                    result["operation_phase"] = "save_root";
                    Require(saveRoot(context.Root, path) == 1 && context.Word(context.Root, "document_dirty") == 0 &&
                        isModified(context.Root) == 0, "The original Stu root project did not save.");
                    result["project_saved"] = true;
                    result["project_dirty"] = false;
                    result["operation_phase"] = "verify_saved";
                    SerialDeviceRecord saved = ReadSerialDevice(before.Path, before.Id);
                    RequireSerialIdentity(before, saved, index, newCode);
                    Require(context.Word(saved.Document, "document_dirty") == 0,
                        "Reading back the saved Stu serial device exposed an unsaved change.");
                    result["record"] = saved.Value(parameters);
                } finally {
                    Marshal.FreeHGlobal(path);
                }
            }

            private static void RequireSerialIdentity(SerialDeviceRecord before, SerialDeviceRecord actual,
                                                      int field, int expectedCode) {
                Require(before.Manager == actual.Manager && before.Document == actual.Document && before.Device == actual.Device &&
                    before.Path.SequenceEqual(actual.Path) && before.Driver == actual.Driver && before.Id == actual.Id &&
                    before.BindingCount == actual.BindingCount && before.Branch.SameAs(actual.Branch) &&
                    before.Children.SequenceEqual(actual.Children),
                    "The original Stu serial parent, peers or child bindings changed.");
                for (int i = 0; i < before.Codes.Length; ++i)
                    Require(actual.Codes[i] == (i == field ? expectedCode : before.Codes[i]),
                        "The original Stu serial configuration differs at " + StuSerialParameters.Fields[i] + ".");
            }

            private static void FailSerialWrite(Dictionary<string, object> result, Exception error) {
                result["ok"] = false;
                result["error"] = error.Message;
                bool partial = Object.Equals(result["write_attempted"], true);
                result["native_result_may_be_partial"] = partial;
                result["status"] = partial ? "native_operation_incomplete" : "precondition_rejected";
            }
        }
    }
}
