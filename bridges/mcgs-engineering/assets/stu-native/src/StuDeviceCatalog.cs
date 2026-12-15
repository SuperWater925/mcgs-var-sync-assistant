using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string DeviceCatalogAction = "device-catalog";

        private sealed partial class StuDocument {
            private sealed class ChannelRecord {
                internal IntPtr Info;
                internal int VectorIndex, ChIndex, VarType, ObjId, DataType, RwDir, LegacyRwDir;
                internal string TagName, VarName, ExtraName, Comment;

                internal Dictionary<string, object> Value() {
                    return new Dictionary<string, object> {
                        {"vector_index", VectorIndex},
                        {"ch_index", ChIndex},
                        {"tag_name", TagName},
                        {"var_name", VarName},
                        {"extra_name", ExtraName},
                        {"var_type", VarType},
                        {"data_type", DataType},
                        {"rw_dir", RwDir},
                        {"comment", Comment}
                    };
                }
            }

            private sealed class DeviceRecord {
                internal IntPtr Pointer, DocPointer, HelperPointer, DataTagPointer, UiModuleHandle, WrapperPointer;
                internal string Name, Model, ParentName, NativeClass, UiPath;
                internal bool IsTagDevice, InitializedFlag, ColdLoaded;
                internal int HelperInitError, Depth;
                internal byte ModifiedFlag, HelperModifiedFlag, DataModifiedFlag, DataNotifyModel;
                internal List<ChannelRecord> Channels = new List<ChannelRecord>();

                internal Dictionary<string, object> Value(bool includeChannels) {
                    var row = new Dictionary<string, object> {
                        {"name", Name},
                        {"model", Model},
                        {"parent_name", ParentName},
                        {"depth", Depth},
                        {"native_class", NativeClass},
                        {"is_tag_device", IsTagDevice},
                        {"modified", ModifiedFlag != 0},
                        {"has_doc_owner", DocPointer != IntPtr.Zero}
                    };
                    if (IsTagDevice) {
                        row["ui_path"] = UiPath;
                        row["initialized_flag"] = InitializedFlag;
                        row["cold_loaded"] = ColdLoaded;
                        row["helper_init_error"] = HelperInitError;
                        row["helper_modified"] = HelperModifiedFlag != 0;
                        row["data_modified"] = DataModifiedFlag != 0;
                        row["data_notify_model"] = DataNotifyModel != 0;
                        row["ui_module_loaded"] = UiModuleHandle != IntPtr.Zero;
                        if (UiModuleHandle != IntPtr.Zero)
                            row["ui_module_base"] = "0x" + unchecked((uint)UiModuleHandle.ToInt32()).ToString("x8", CultureInfo.InvariantCulture);
                        row["channel_count"] = Channels.Count;
                        int boundCount = 0;
                        foreach (var ch in Channels)
                            if (!String.IsNullOrEmpty(ch.VarName)) boundCount++;
                        row["bound_channel_count"] = boundCount;
                        if (includeChannels) {
                            var list = new List<object>(Channels.Count);
                            foreach (var ch in Channels) list.Add(ch.Value());
                            row["channels"] = list;
                        }
                    }
                    return row;
                }
            }

            internal void ReadDeviceCatalog(object rawOptions, Dictionary<string, object> result) {
                try {
                    Abi.RequireFeature(DeviceCatalogAction);
                    var options = rawOptions == null ? new Dictionary<string, object>() : StuNativeProfile.Map(rawOptions);
                    foreach (string key in options.Keys)
                        Require(key == "device" || key == "include_channels",
                            "Stu device-catalog accepts optional device and include_channels options.");
                    string deviceFilter = options.ContainsKey("device") && options["device"] != null
                        ? NativeEngineeringDeliveryLayout.Value(options, "device")
                        : String.Empty;
                    bool includeChannels = !options.ContainsKey("include_channels") || ReadBoolOption(options, "include_channels", true);

                    IntPtr manager = DeviceManager();
                    IntPtr devDoc = DeviceDocument(manager);
                    var all = EnumerateDevices(devDoc, includeChannels);
                    var output = new List<object>();
                    foreach (var dev in all) {
                        if (deviceFilter.Length == 0 || String.Equals(dev.Name, deviceFilter, StringComparison.Ordinal))
                            output.Add(dev.Value(includeChannels));
                    }
                    if (deviceFilter.Length > 0 && output.Count == 0)
                        throw new InvalidOperationException("Requested Stu device was not found: " + deviceFilter);

                    result["device_count"] = output.Count;
                    result["total_device_count"] = all.Count;
                    result["device_doc_dirty"] = StuNativeProfile.Word(devDoc, Abi.Offset("document_dirty"));
                    result["devices"] = output;
                } catch (InvalidOperationException error) {
                    result["ok"] = false;
                    result["status"] = "native_read_rejected";
                    result["error"] = error.Message;
                }
            }

            private IntPtr DeviceManager() {
                context.RequireProject();
                Abi.CheckTable(context.Ptr(context.Root, "root_window_model"), "root_window_model");
                IntPtr manager = Abi.Bind<GetModuleObject>("get_module_object")(1);
                Abi.CheckTable(manager, "device_manager");
                Abi.CheckTable(IntPtr.Add(manager, Abi.Offset("device_manager_service")), "device_service");
                return manager;
            }

            private IntPtr DeviceDocument(IntPtr manager) {
                IntPtr service = IntPtr.Add(manager, Abi.Offset("device_manager_service"));
                Abi.CheckSlot(service, "device_service", 4, "device_get_doc");
                IntPtr doc = Abi.Bind<NativePointer>("device_get_doc")(service);
                Require(doc != IntPtr.Zero, "The current Stu device document is unavailable.");
                Abi.CheckTable(doc, "lifecycle_device_document");
                return doc;
            }

            private List<DeviceRecord> EnumerateDevices(IntPtr devDoc, bool readChannels) {
                IntPtr list = IntPtr.Add(devDoc, Abi.Offset("device_doc_list"));
                IntPtr node = StuNativeProfile.Pointer(list, Abi.Offset("oblist_head"));
                var visitedNodes = new HashSet<IntPtr>();
                var visitedDevices = new HashSet<IntPtr>();
                var devices = new List<DeviceRecord>();
                int nextOff = Abi.Offset("oblist_node_next");
                int dataOff = Abi.Offset("oblist_node_data");
                while (node != IntPtr.Zero) {
                    Require(visitedNodes.Count < 4096 && visitedNodes.Add(node),
                        "The original Stu device list has an invalid or cyclic structure.");
                    IntPtr devPtr = StuNativeProfile.Pointer(node, dataOff);
                    node = StuNativeProfile.Pointer(node, nextOff);
                    if (devPtr != IntPtr.Zero)
                        CollectDeviceSubtree(devPtr, String.Empty, 0, readChannels, visitedDevices, devices);
                }
                return devices;
            }

            private void CollectDeviceSubtree(IntPtr devPtr, string parentName, int depth, bool readChannels,
                HashSet<IntPtr> visited, List<DeviceRecord> output) {
                Require(depth <= 16 && visited.Count < 4096 && visited.Add(devPtr),
                    "The original Stu device hierarchy is cyclic or exceeds depth limit.");
                bool isDevObj;
                string rtti = Abi.TryReadDeviceRtti(devPtr, out isDevObj);
                Require(isDevObj, "An entry in the Stu device tree does not inherit from CDevObj: " + rtti);

                var rec = new DeviceRecord {
                    Pointer = devPtr,
                    Name = context.Text(devPtr, "dev_obj_name"),
                    Model = context.Text(devPtr, "dev_obj_model"),
                    ParentName = parentName,
                    Depth = depth,
                    NativeClass = rtti,
                    DocPointer = context.Ptr(devPtr, "dev_obj_doc"),
                    ModifiedFlag = StuNativeProfile.ReadByte(devPtr, Abi.Offset("dev_obj_modified")),
                    IsTagDevice = Abi.IsTable(devPtr, "device_dll_tag")
                };

                if (rec.IsTagDevice) {
                    Abi.CheckTable(devPtr, "device_dll_tag");
                    Abi.CheckSlot(devPtr, "device_dll_tag", 34, "device_dll_tag_kind");
                    rec.UiPath = context.Text(devPtr, "device_dll_tag_ui_path");
                    rec.InitializedFlag = StuNativeProfile.ReadByte(devPtr, Abi.Offset("device_dll_tag_initialized")) != 0;
                    rec.HelperPointer = context.Ptr(devPtr, "device_dll_tag_helper");
                    rec.DataTagPointer = context.Ptr(devPtr, "device_dll_tag_data");
                    if (rec.HelperPointer != IntPtr.Zero) {
                        Abi.CheckTable(rec.HelperPointer, "device_dll_tag_helper");
                        rec.UiModuleHandle = context.Ptr(rec.HelperPointer, "device_helper_module");
                        rec.HelperInitError = context.Word(rec.HelperPointer, "device_helper_init_err");
                        rec.HelperModifiedFlag = StuNativeProfile.ReadByte(rec.HelperPointer, Abi.Offset("device_helper_modified"));
                        rec.WrapperPointer = context.Ptr(rec.HelperPointer, "device_helper_wrapper");
                        rec.ColdLoaded = rec.WrapperPointer != IntPtr.Zero;
                    }
                    if (rec.DataTagPointer != IntPtr.Zero) {
                        Abi.CheckTable(rec.DataTagPointer, "device_data_tag");
                        rec.DataNotifyModel = StuNativeProfile.ReadByte(rec.DataTagPointer, Abi.Offset("device_data_notify_model"));
                        rec.DataModifiedFlag = StuNativeProfile.ReadByte(rec.DataTagPointer, Abi.Offset("device_data_modified"));
                        if (readChannels)
                            rec.Channels = ReadDeviceChannels(rec.DataTagPointer,
                                String.Equals(Path.GetFileName(rec.UiPath), S7PlusDriverName, StringComparison.OrdinalIgnoreCase));
                    }
                }
                output.Add(rec);

                IntPtr childrenArray = IntPtr.Add(devPtr, Abi.Offset("dev_obj_children"));
                IntPtr data = StuNativeProfile.Pointer(childrenArray, Abi.Offset("pointer_array_data"));
                int count = StuNativeProfile.Word(childrenArray, Abi.Offset("pointer_array_count"));
                Require(count >= 0 && count <= 4096 && (count == 0 || data != IntPtr.Zero),
                    "The original Stu device child array has an invalid layout.");
                for (int i = 0; i < count; i++) {
                    IntPtr child = StuNativeProfile.Pointer(data, i * IntPtr.Size);
                    if (child != IntPtr.Zero)
                        CollectDeviceSubtree(child, rec.Name, depth + 1, readChannels, visited, output);
                }
            }

            private List<ChannelRecord> ReadDeviceChannels(IntPtr dataTagPtr, bool s7plus = false) {
                Abi.CheckTable(dataTagPtr, "device_data_tag");
                if (s7plus) Abi.RequireFeature("device-s7plus-persisted-direction");
                IntPtr first = context.Ptr(dataTagPtr, "device_data_channels_first");
                IntPtr last = context.Ptr(dataTagPtr, "device_data_channels_last");
                IntPtr end = context.Ptr(dataTagPtr, "device_data_channels_end");
                long firstAddr = unchecked((uint)first.ToInt32());
                long used = (long)unchecked((uint)last.ToInt32()) - firstAddr;
                long reserved = (long)unchecked((uint)end.ToInt32()) - firstAddr;
                Require(used >= 0 && reserved >= used && reserved <= Int32.MaxValue &&
                    used % 8 == 0 && reserved % 8 == 0 &&
                    (first != IntPtr.Zero || (last == IntPtr.Zero && end == IntPtr.Zero)),
                    "The original Stu device channel vector has an invalid layout.");
                int count = (int)(used / 8);
                Require(count <= MaxCatalogEntries, "The original Stu device channel count exceeds the safety limit.");

                var channels = new List<ChannelRecord>(count);
                bool checkedFirst = false;
                for (int i = 0; i < count; i++) {
                    IntPtr chlPtr = StuNativeProfile.Pointer(first, i * 8);
                    if (chlPtr == IntPtr.Zero) continue;
                    if (!checkedFirst) {
                        Abi.CheckTable(chlPtr, "chl_info_tag");
                        Abi.CheckSlot(chlPtr, "chl_info_tag", 13, "chl_info_get_obj_id");
                        if (s7plus) Abi.CheckSlot(chlPtr, "chl_info_tag", 16, "chl_info_get_s7plus_rw_dir");
                        checkedFirst = true;
                    } else {
                        Require(Abi.IsTable(chlPtr, "chl_info_tag"),
                            "An original Stu tag channel has an unexpected native class.");
                    }
                    channels.Add(new ChannelRecord {
                        Info = chlPtr,
                        VectorIndex = i,
                        ChIndex = context.Word(chlPtr, "chl_info_ch_index"),
                        TagName = context.Text(chlPtr, "chl_info_tag_name"),
                        VarName = context.Text(chlPtr, "chl_info_var_name"),
                        ExtraName = context.Text(chlPtr, "chl_info_extra_name"),
                        VarType = context.Word(chlPtr, "chl_info_var_type"),
                        ObjId = context.Word(chlPtr, "chl_info_obj_id"),
                        DataType = context.Word(chlPtr, "chl_info_data_type"),
                        RwDir = context.Word(chlPtr, s7plus ? "chl_info_s7plus_rw_dir" : "chl_info_rw_dir"),
                        LegacyRwDir = context.Word(chlPtr, "chl_info_rw_dir"),
                        Comment = context.Text(chlPtr, "chl_info_comment")
                    });
                }
                Require(context.Ptr(dataTagPtr, "device_data_channels_first") == first &&
                    context.Ptr(dataTagPtr, "device_data_channels_last") == last,
                    "The original Stu device channel vector changed during the read.");
                return channels;
            }

            private static bool ReadBoolOption(Dictionary<string, object> options, string key, bool defaultValue) {
                object raw;
                if (!options.TryGetValue(key, out raw) || raw == null) return defaultValue;
                if (raw is bool) return (bool)raw;
                throw new InvalidOperationException("Option '" + key + "' must be a boolean.");
            }
        }
    }
}
