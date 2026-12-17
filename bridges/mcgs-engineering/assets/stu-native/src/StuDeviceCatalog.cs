using System;
using System.Collections.Generic;
using System.Globalization;
using System.Collections;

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
                internal string[] FullPath;
                internal bool IsTagDevice, InitializedFlag, ColdLoaded;
                internal int HelperInitError, Depth;
                internal byte ModifiedFlag, HelperModifiedFlag, DataModifiedFlag, DataNotifyModel;
                internal List<ChannelRecord> Channels = new List<ChannelRecord>();

                internal void SetParent(DeviceRecord parent) {
                    Depth = parent == null ? 0 : parent.FullPath.Length;
                    ParentName = parent == null ? String.Empty : parent.Name;
                    FullPath = new string[Depth + 1];
                    if (parent != null) Array.Copy(parent.FullPath, FullPath, Depth);
                    FullPath[Depth] = Name;
                }

                internal Dictionary<string, object> Value(bool includeChannels) {
                    var row = new Dictionary<string, object> {
                        {"name", Name},
                        {"model", Model},
                        {"parent_name", ParentName},
                        {"full_path", FullPath},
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
                            // Kept separate from stable channel metadata because a
                            // verified data save may compact the ObjData IDs.
                            row["channel_obj_ids"] = Channels.ConvertAll(ch => ch.ObjId);
                        }
                    }
                    return row;
                }
            }

            // A leaf selector can match several catalog rows. Only an unambiguous match
            // can be used for import. Array selectors preserve punctuation in path segments.
            private sealed class DeviceSelector {
                internal string Device;
                private string[] fullPath, parentPath;

                internal static DeviceSelector Read(Dictionary<string, object> options) {
                    var selector = new DeviceSelector();
                    object raw;
                    if (options.TryGetValue("device", out raw) && raw != null) {
                        if (raw is string) {
                            selector.Device = (string)raw;
                            Require(selector.Device.Length == 0 || ValidPart(selector.Device), "Invalid Stu device name.");
                        } else selector.fullPath = Parts(raw, false);
                    }
                    foreach (string key in new[] { "full_path", "device_path", "parent_path" }) {
                        if (!options.TryGetValue(key, out raw) || raw == null) continue;
                        if (key == "parent_path") selector.parentPath = Parts(raw, true);
                        else {
                            var path = Parts(raw, false);
                            Require(selector.fullPath == null || SameParts(path, selector.fullPath, path.Length),
                                "Conflicting Stu device paths.");
                            selector.fullPath = path;
                        }
                    }
                    return selector;
                }

                private static bool ValidPart(string part) {
                    return !String.IsNullOrWhiteSpace(part) && part.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0;
                }

                private static string[] Parts(object value, bool parent) {
                    var parts = value is string ? ((string)value).Split('/') : value as IList;
                    Require(parts != null && (parent || parts.Count > 0), "Invalid Stu device path.");
                    var result = new string[parts.Count];
                    for (int i = 0; i < result.Length; i++) {
                        result[i] = parts[i] as string;
                        Require(ValidPart(result[i]), "Empty or invalid Stu device path segment.");
                    }
                    return result;
                }

                private static bool SameParts(string[] actual, string[] expected, int length) {
                    if (length != expected.Length) return false;
                    for (int i = 0; i < length; i++)
                        if (!StuNameComparer.Instance.Equals(actual[i], expected[i])) return false;
                    return true;
                }

                internal bool Specified {
                    get { return !String.IsNullOrEmpty(Device) || fullPath != null || parentPath != null; }
                }

                internal bool Matches(DeviceRecord row) {
                    var path = row.FullPath;
                    if (fullPath != null && !SameParts(path, fullPath, path.Length)) return false;
                    if (parentPath != null && !SameParts(path, parentPath, path.Length - 1)) return false;
                    if (String.IsNullOrEmpty(Device) || StuNameComparer.Instance.Equals(row.Name, Device)) return true;
                    if (fullPath != null && StuNameComparer.Instance.Equals(String.Join("/", path), Device)) return true;
                    if (Device.IndexOf('/') < 0) return false;
                    var parts = Device.Split('/');
                    if (parts.Length > path.Length) return false;
                    for (int i = 1; i <= parts.Length; i++)
                        if (!StuNameComparer.Instance.Equals(parts[parts.Length - i], path[path.Length - i])) return false;
                    return true;
                }
            }

            private static void WriteDeviceIdentity(Dictionary<string, object> result, DeviceRecord target) {
                result["device"] = result["device_name"] = target.Name;
                result["full_path"] = target.FullPath;
            }

            internal void ReadDeviceCatalog(object rawOptions, Dictionary<string, object> result) {
                try {
                    Abi.RequireFeature(DeviceCatalogAction);
                    var options = rawOptions == null ? new Dictionary<string, object>() : StuNativeProfile.Map(rawOptions);
                    var filter = DeviceSelector.Read(options);
                    bool includeChannels = !options.ContainsKey("include_channels") || ReadBoolOption(options, "include_channels", true);
                    bool includeIds = ReadBoolOption(options, "include_native_ids", false);

                    IntPtr manager = DeviceManager();
                    IntPtr devDoc = DeviceDocument(manager);
                    var all = EnumerateDevices(devDoc, includeChannels);
                    var output = new List<object>();
                    foreach (var dev in all) {
                        if (!filter.Matches(dev)) continue;
                        var row = dev.Value(includeChannels);
                        if (includeIds && dev.IsTagDevice)
                            row["native_id"] = TagDeviceId(dev);
                        output.Add(row);
                    }
                    if (filter.Specified && output.Count == 0)
                        throw new InvalidOperationException("Requested Stu device path was not found.");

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
                    Require(visitedNodes.Add(node), "The original Stu device list has a cyclic structure.");
                    IntPtr devPtr = StuNativeProfile.Pointer(node, dataOff);
                    node = StuNativeProfile.Pointer(node, nextOff);
                    if (devPtr != IntPtr.Zero)
                        CollectDeviceSubtree(devPtr, readChannels, visitedDevices, devices);
                }
                return devices;
            }

            private void CollectDeviceSubtree(IntPtr root, bool readChannels,
                HashSet<IntPtr> visited, List<DeviceRecord> output) {
                var stack = new Stack<KeyValuePair<IntPtr, DeviceRecord>>();
                stack.Push(new KeyValuePair<IntPtr, DeviceRecord>(root, null));
                while (stack.Count > 0) {
                    var next = stack.Pop();
                    IntPtr pointer = next.Key;
                    Require(visited.Add(pointer), "The original Stu device hierarchy is cyclic or repeats a device.");
                    var row = ReadDeviceRecord(pointer, next.Value, readChannels);
                    output.Add(row);
                    IntPtr children = IntPtr.Add(pointer, Abi.Offset("dev_obj_children"));
                    IntPtr data = StuNativeProfile.Pointer(children, Abi.Offset("pointer_array_data"));
                    int count = StuNativeProfile.Word(children, Abi.Offset("pointer_array_count"));
                    Require(count >= 0 && count <= Int32.MaxValue / IntPtr.Size &&
                        (count == 0 || StuNativeProfile.Readable(data, count * IntPtr.Size, false)),
                        "Invalid Stu device child vector.");
                    // Reverse push preserves the original parent-first traversal order.
                    for (int i = count - 1; i >= 0; i--) {
                        IntPtr child = StuNativeProfile.Pointer(data, i * IntPtr.Size);
                        if (child != IntPtr.Zero) stack.Push(new KeyValuePair<IntPtr, DeviceRecord>(child, row));
                    }
                }
            }

            private DeviceRecord ReadDeviceRecord(IntPtr devPtr, DeviceRecord parent, bool readChannels) {
                bool isDevObj;
                string rtti = Abi.TryReadDeviceRtti(devPtr, out isDevObj);
                Require(isDevObj, "An entry in the Stu device tree does not inherit from CDevObj: " + rtti);

                var rec = new DeviceRecord {
                    Pointer = devPtr,
                    Name = context.Text(devPtr, "dev_obj_name"),
                    Model = context.Text(devPtr, "dev_obj_model"),
                    NativeClass = rtti,
                    DocPointer = context.Ptr(devPtr, "dev_obj_doc"),
                    ModifiedFlag = StuNativeProfile.ReadByte(devPtr, Abi.Offset("dev_obj_modified")),
                    IsTagDevice = Abi.IsTable(devPtr, "device_dll_tag")
                };
                rec.SetParent(parent);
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
                            rec.Channels = ReadDeviceChannels(rec.DataTagPointer, MatchesS7PlusDriver(rec.UiPath));
                    }
                }
                return rec;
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
                Require(used == 0 || StuNativeProfile.Readable(first, (int)used, false),
                    "The original Stu channel vector exceeds readable storage.");
                int count = (int)(used / 8);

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
