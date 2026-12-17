using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Xml;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string DeviceFreeTagImportAction = "device-freetag-import";

        private sealed partial class StuDocument {
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool ColdInitTagDevice(IntPtr device);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool RefreshDeviceView(IntPtr device);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void SetByteFlag(IntPtr self, byte value);

            [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
            private delegate void UnregisterTagTreeFn(IntPtr tagTree);

            [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
            private delegate void RegisterTagTreeFn(IntPtr tagTree, IntPtr extraAttr, byte flag);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void AddDeviceTagsFn(IntPtr dataTag, IntPtr vecTagReq);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool BatchLinkChannelsFn(IntPtr dataTag, IntPtr vecVarNames, IntPtr vecIndices);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool SyncDeviceChannelsFn(IntPtr dataTag);

            // Foreign Inovance_EVOs_Ethernet_FreeTag.ui delegates (resolved dynamically at runtime)
            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr UiCreateCallBackImportFn(IntPtr ctrl, IntPtr outSp, IntPtr treeCtrl);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate IntPtr UiGetFileParserFn(IntPtr cb, IntPtr outSp);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            [return: MarshalAs(UnmanagedType.I1)]
            private delegate bool UiLoadFileFn(IntPtr parser, IntPtr ansiPath);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate int UiParseXmlFn(IntPtr parser);

            [UnmanagedFunctionPointer(CallingConvention.ThisCall)]
            private delegate void UiImportFromParserFn(IntPtr ctrl, IntPtr parserPtr, IntPtr parserRep);

            private static readonly Regex TagSanitizeRegex = new Regex(@"[.\[\],]", RegexOptions.Compiled);

            private sealed class XmlLeafTag {
                internal string TagName;
                internal string PlcType;
                internal string TypeClass;
                internal string Access;
                internal int NativeType;
            }

            private sealed class TagImportSpec {
                internal string TagName;
                internal string ExplicitVarName;
                internal int? ExplicitNativeType;
                internal string Comment;
                internal string Unit;
            }

            private sealed class XmlArrayDim {
                internal int Min, Max;
            }

            private sealed class XmlStructField {
                internal string Name, TypeName, Access;
            }

            private sealed class XmlTypeInfo {
                internal string Kind; // simple, userdef, array
                internal string IecName, TypeClass, BaseType;
                internal List<XmlStructField> Fields;
                internal List<XmlArrayDim> Dims;
            }

            internal void ApplyDeviceFreeTagImport(object rawOptions, Dictionary<string, object> result) {
                result["write_attempted"] = false;
                result["native_result_may_be_partial"] = false;
                result["cold_loaded_now"] = false;
                result["xml_loaded_and_parsed"] = false;
                result["tag_tree_updated"] = false;
                result["device_module_saved"] = false;
                result["data_module_saved"] = false;
                result["project_saved"] = false;
                result["automatic_retry"] = false;
                result["operation_phase"] = "validate_preimage";

                string tempAsciiXml = null;
                IntPtr spCbBuf = IntPtr.Zero;
                try {
                    VerifyFeature(Abi, DeviceFreeTagImportAction);
                    var options = StuNativeProfile.Map(rawOptions);
                    ValidateFreeTagImportOptions(options);

                    var selector = DeviceSelector.Read(options);
                    string xmlPath = NativeEngineeringDeliveryLayout.Absolute(NativeEngineeringDeliveryLayout.Value(options, "xml_path"));
                    Require(File.Exists(xmlPath), "FreeTag XML file does not exist: " + xmlPath);
                    Require(new FileInfo(xmlPath).Length > 0, "FreeTag XML file is empty: " + xmlPath);

                    bool hasExplicitTags = options.ContainsKey("tags") && options["tags"] != null;
                    bool importAll = ReadBoolOption(options, "import_all", !hasExplicitTags);
                    bool autoCreateVars = ReadBoolOption(options, "auto_create_variables", true);
                    bool bindVars = ReadBoolOption(options, "bind_variables", true);
                    bool preserveOldBindings = ReadBoolOption(options, "preserve_existing_bindings", true);
                    bool skipExistingChannels = ReadBoolOption(options, "skip_existing_channels", false);
                    bool save = ReadBoolOption(options, "save", true);
                    bool compile = ReadBoolOption(options, "compile", false);
                    bool allowDirty = ReadBoolOption(options, "allow_dirty", false);

                    // Parse XML upfront in managed code to fail fast on malformed XML and extract leaf tags + types
                    var xmlLeaves = ParseFreeTagXmlLeaves(xmlPath);
                    var xmlLeafMap = new Dictionary<string, XmlLeafTag>(xmlLeaves.Count, StringComparer.OrdinalIgnoreCase);
                    foreach (var leaf in xmlLeaves) {
                        if (!xmlLeafMap.ContainsKey(leaf.TagName)) xmlLeafMap.Add(leaf.TagName, leaf);
                    }
                    result["xml_leaf_count"] = xmlLeaves.Count;

                    var requestedSpecs = BuildRequestedTagSpecs(options, hasExplicitTags, importAll, xmlLeaves);
                    result["requested_tag_count"] = requestedSpecs.Count;

                    // Pre-flight clean check & target device lookup
                    IntPtr devMgr = DeviceManager();
                    IntPtr devDoc = DeviceDocument(devMgr);
                    IntPtr devMod = IntPtr.Add(devMgr, Abi.Offset("device_manager_modifiable"));
                    IntPtr dataMgr = DataManager();
                    IntPtr dataSvc = IntPtr.Add(dataMgr, Abi.Offset("data_manager_service"));

                    Abi.CheckTable(devMod, "device_modifiable");
                    Abi.CheckSlot(devMod, "device_modifiable", 2, "device_save_data");
                    Abi.CheckSlot(devMod, "device_modifiable", 3, "device_set_modified");
                    Abi.CheckSlot(devDoc, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                    Abi.CheckSlot(dataSvc, "data_service", 4, "data_create_variable");
                    Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");

                    var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                    if (!allowDirty) {
                        Require(isModified(context.Root) == 0 && isModified(devDoc) == 0 && DataDirty(dataMgr) == 0,
                            "The current Stu project, device document or real-time database has unsaved changes.");
                    }

                    var devices = EnumerateDevices(devDoc, true);
                    int? requestedId = options.ContainsKey("native_id") ? (int?)options["native_id"] : null;
                    var targetDev = FindFreeTagDevice(devices, selector, requestedId, TagDeviceId);
                    Require(targetDev.DocPointer == IntPtr.Zero || targetDev.DocPointer == devDoc,
                        "The FreeTag device document changed.");
                    if (requestedId.HasValue) {
                        int actualId = TagDeviceId(targetDev);
                        Require(actualId == requestedId.Value, "The FreeTag native ID changed.");
                        result["native_id"] = actualId;
                    }
                    string varPrefix = FreeTagVariablePrefix(options, targetDev);
                    Require(targetDev.HelperPointer != IntPtr.Zero && targetDev.DataTagPointer != IntPtr.Zero,
                        "Target Stu FreeTag device has null helper or dataTag pointer.");

                    IntPtr devPtr = targetDev.Pointer;
                    IntPtr helperPtr = targetDev.HelperPointer;
                    IntPtr dataTagPtr = targetDev.DataTagPointer;

                    // Verify all Stu-side native slots upfront before any mutation
                    Abi.CheckSlot(devPtr, "device_dll_tag", 27, "dev_obj_refresh_view");
                    Abi.CheckSlot(devPtr, "device_dll_tag", 34, "device_dll_tag_kind");
                    Abi.CheckSlot(devPtr, "device_dll_tag", 37, "dev_obj_set_modified");
                    Abi.CheckSlot(devPtr, "device_dll_tag", 40, "device_dll_tag_cold_init");
                    Abi.CheckSlot(helperPtr, "device_dll_tag_helper", 8, "device_helper_show_ui");
                    Abi.CheckSlot(helperPtr, "device_dll_tag_helper", 30, "device_helper_set_modified");
                    Abi.CheckSlot(dataTagPtr, "device_data_tag", 5, "device_data_add_tags");
                    Abi.CheckSlot(dataTagPtr, "device_data_tag", 21, "device_data_batch_link");
                    Abi.CheckSlot(dataTagPtr, "device_data_tag", 26, "device_data_add_channels");
                    Abi.CheckSlot(dataTagPtr, "device_data_tag", 27, "device_data_delete_channels");
                    Abi.CheckSlot(dataTagPtr, "device_data_tag", 48, "device_data_sync_channels");

                    WriteDeviceIdentity(result, targetDev);
                    result["ui_path"] = targetDev.UiPath;
                    result["channels_before_count"] = targetDev.Channels.Count;

                    // Phase 2: Cold-load .ui driver if wrapper == 0
                    result["operation_phase"] = "cold_load_driver";
                    IntPtr wrapperPtr = context.Ptr(helperPtr, "device_helper_wrapper");
                    if (wrapperPtr == IntPtr.Zero) {
                        bool coldOk = Abi.Bind<ColdInitTagDevice>("device_dll_tag_cold_init")(devPtr);
                        wrapperPtr = context.Ptr(helperPtr, "device_helper_wrapper");
                        int initErr = context.Word(helperPtr, "device_helper_init_err");
                        Require(coldOk && wrapperPtr != IntPtr.Zero && initErr == 0,
                            "Cold-loading FreeTag .ui driver failed (coldOk=" + coldOk + ", initErr=" + initErr + ").");
                        result["cold_loaded_now"] = true;
                    }

                    // Phase 3: Dynamically resolve .ui entrypoints from live HMODULE (ZERO hardcoded .ui RVAs!)
                    result["operation_phase"] = "resolve_ui_symbols";
                    IntPtr hUiDll = context.Ptr(helperPtr, "device_helper_module");
                    int uiImageSize;
                    Require(StuNativeProfile.TryReadModuleImageSize(hUiDll, out uiImageSize),
                        "FreeTag .ui module handle or PE header is invalid.");
                    result["ui_module_base"] = "0x" + unchecked((uint)hUiDll.ToInt32()).ToString("x8", CultureInfo.InvariantCulture);

                    string wrapperRtti = StuNativeProfile.TryReadForeignRtti(wrapperPtr, hUiDll, uiImageSize);
                    Require(wrapperRtti != null && wrapperRtti.IndexOf("interface_wraper", StringComparison.Ordinal) >= 0,
                        "FreeTag helper wrapper RTTI mismatch: " + (wrapperRtti ?? "null"));

                    IntPtr ctrlPtr = StuNativeProfile.Pointer(wrapperPtr, Abi.Offset("wrapper_ctrl_offset"));
                    string ctrlRtti = StuNativeProfile.TryReadForeignRtti(ctrlPtr, hUiDll, uiImageSize);
                    Require(ctrlRtti != null && ctrlRtti.IndexOf("InovanceDeviceCtrl", StringComparison.Ordinal) >= 0,
                        "FreeTag device controller RTTI mismatch: " + (ctrlRtti ?? "null"));

                    IntPtr wrapperVt = StuNativeProfile.Pointer(wrapperPtr, 0);
                    IntPtr fnGetTagTreePtr = StuNativeProfile.Pointer(wrapperVt, 22 * IntPtr.Size);
                    IntPtr fnGetExtraAttrPtr = StuNativeProfile.Pointer(wrapperVt, 24 * IntPtr.Size);
                    Require(StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnGetTagTreePtr, 1, true) &&
                        StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnGetExtraAttrPtr, 1, true),
                        "FreeTag wrapper tag-tree virtual methods lie outside the loaded .ui module.");

                    IntPtr ctrlVt = StuNativeProfile.Pointer(ctrlPtr, 0);
                    IntPtr fnCreateCbPtr = StuNativeProfile.Pointer(ctrlVt, 40 * IntPtr.Size);
                    IntPtr fnImportParserPtr = StuNativeProfile.Pointer(ctrlVt, 30 * IntPtr.Size);
                    Require(StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnCreateCbPtr, 1, true) &&
                        StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnImportParserPtr, 1, true),
                        "FreeTag InovanceDeviceCtrl import virtual methods lie outside the loaded .ui module.");

                    var fnCreateCb = (UiCreateCallBackImportFn)Marshal.GetDelegateForFunctionPointer(fnCreateCbPtr, typeof(UiCreateCallBackImportFn));
                    var fnImportParser = (UiImportFromParserFn)Marshal.GetDelegateForFunctionPointer(fnImportParserPtr, typeof(UiImportFromParserFn));
                    var fnGetTagTree = (NativePointer)Marshal.GetDelegateForFunctionPointer(fnGetTagTreePtr, typeof(NativePointer));
                    var fnGetExtraAttr = (NativePointer)Marshal.GetDelegateForFunctionPointer(fnGetExtraAttrPtr, typeof(NativePointer));

                    spCbBuf = Marshal.AllocHGlobal(8);
                    Marshal.WriteInt32(spCbBuf, 0, 0);
                    Marshal.WriteInt32(spCbBuf, 4, 0);
                    fnCreateCb(ctrlPtr, spCbBuf, IntPtr.Zero);

                    IntPtr cbPtr = StuNativeProfile.Pointer(spCbBuf, 0);
                    IntPtr cbRep = StuNativeProfile.Pointer(spCbBuf, 4);
                    Require(cbPtr != IntPtr.Zero && cbRep != IntPtr.Zero,
                        "InovanceDeviceCtrl::slot[40] returned a null stCallBackImport shared_ptr.");
                    string cbRtti = StuNativeProfile.TryReadForeignRtti(cbPtr, hUiDll, uiImageSize);
                    Require(cbRtti != null && cbRtti.IndexOf("stCallBackImport", StringComparison.Ordinal) >= 0,
                        "stCallBackImport RTTI mismatch: " + (cbRtti ?? "null"));

                    IntPtr cbVt = StuNativeProfile.Pointer(cbPtr, 0);
                    IntPtr fnCbGetParserPtr = StuNativeProfile.Pointer(cbVt, 2 * IntPtr.Size);
                    IntPtr fnCbImportDlgPtr = StuNativeProfile.Pointer(cbVt, 3 * IntPtr.Size);
                    Require(StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnCbGetParserPtr, 1, true) &&
                        StuNativeProfile.InModuleRange(hUiDll, uiImageSize, fnCbImportDlgPtr, 0x200, true),
                        "stCallBackImport virtual methods lie outside the loaded .ui module.");

                    IntPtr fnLoadFilePtr, fnParseXmlPtr;
                    ScanUiLoadAndParseTargets(fnCbImportDlgPtr, hUiDll, uiImageSize, out fnLoadFilePtr, out fnParseXmlPtr);
                    result["ui_load_file_rva"] = "0x" + unchecked((uint)(fnLoadFilePtr.ToInt32() - hUiDll.ToInt32())).ToString("x", CultureInfo.InvariantCulture);
                    result["ui_parse_xml_rva"] = "0x" + unchecked((uint)(fnParseXmlPtr.ToInt32() - hUiDll.ToInt32())).ToString("x", CultureInfo.InvariantCulture);

                    var fnCbGetParser = (UiGetFileParserFn)Marshal.GetDelegateForFunctionPointer(fnCbGetParserPtr, typeof(UiGetFileParserFn));
                    var fnLoadFile = (UiLoadFileFn)Marshal.GetDelegateForFunctionPointer(fnLoadFilePtr, typeof(UiLoadFileFn));
                    var fnParseXml = (UiParseXmlFn)Marshal.GetDelegateForFunctionPointer(fnParseXmlPtr, typeof(UiParseXmlFn));

                    // Phase 4: Safe pre-mutation XML load + parse via ASCII temp path (avoids ACP/GBK encoding pitfalls)
                    result["operation_phase"] = "parse_xml_preflight";
                    tempAsciiXml = Path.Combine(Path.GetTempPath(), "mcgs_evo_" + Guid.NewGuid().ToString("N") + ".xml");
                    File.Copy(xmlPath, tempAsciiXml, true);

                    IntPtr parserLivePtr = StuNativeProfile.Pointer(cbPtr, 0x10);
                    Require(parserLivePtr != IntPtr.Zero, "stCallBackImport has a null InovanceFileparser pointer.");
                    IntPtr ansiPath = Marshal.StringToHGlobalAnsi(tempAsciiXml);
                    bool loadOk;
                    int parseRc;
                    try {
                        loadOk = fnLoadFile(parserLivePtr, ansiPath);
                    } finally {
                        Marshal.FreeHGlobal(ansiPath);
                    }
                    Require(loadOk, "InovanceFileparser::LoadFile rejected the FreeTag XML file (zero Stu state modified).");
                    parseRc = fnParseXml(parserLivePtr);
                    Require(parseRc == 0, "InovanceFileparser::ParseXml returned error code " + parseRc + " (zero Stu state modified).");
                    result["xml_loaded_and_parsed"] = true;

                    // Phase 5: Snapshot existing channels & apply tag tree swap safely
                    result["operation_phase"] = "import_tag_tree";
                    Require(DeviceDocument(devMgr) == devDoc, "The FreeTag device document changed during import.");
                    var live = FindFreeTagDevice(EnumerateDevices(devDoc, false), selector, requestedId, TagDeviceId);
                    RequireFreeTagIdentity(targetDev, live);
                    var beforeChannels = ReadDeviceChannels(dataTagPtr);
                    var oldBindings = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                    var existingTags = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    foreach (var ch in beforeChannels) {
                        if (!String.IsNullOrEmpty(ch.TagName)) {
                            existingTags.Add(ch.TagName);
                            if (!String.IsNullOrEmpty(ch.VarName) && !oldBindings.ContainsKey(ch.TagName))
                                oldBindings.Add(ch.TagName, ch.VarName);
                        }
                    }

                    result["read_only"] = false;
                    result["write_attempted"] = true;

                    var unregisterTagTree = Abi.Bind<UnregisterTagTreeFn>("unregister_tag_tree");
                    var registerTagTree = Abi.Bind<RegisterTagTreeFn>("register_tag_tree");
                    var setHelperModified = Abi.Bind<SetByteFlag>("device_helper_set_modified");
                    var syncChannels = Abi.Bind<SyncDeviceChannelsFn>("device_data_sync_channels");

                    IntPtr oldTree = fnGetTagTree(wrapperPtr);
                    if (oldTree != IntPtr.Zero) unregisterTagTree(oldTree);

                    // Obtain a ref-counted copy of shared_ptr<InovanceFileparser> using .ui's own lock xadd;
                    // InovanceDeviceCtrl::slot[30] takes shared_ptr by value and releases this ref on exit.
                    IntPtr spParserCopy = Marshal.AllocHGlobal(8);
                    IntPtr pParserVal, pParserRep;
                    try {
                        Marshal.WriteInt32(spParserCopy, 0, 0);
                        Marshal.WriteInt32(spParserCopy, 4, 0);
                        fnCbGetParser(cbPtr, spParserCopy);
                        pParserVal = StuNativeProfile.Pointer(spParserCopy, 0);
                        pParserRep = StuNativeProfile.Pointer(spParserCopy, 4);
                    } finally {
                        Marshal.FreeHGlobal(spParserCopy);
                    }
                    Require(pParserVal != IntPtr.Zero && pParserRep != IntPtr.Zero,
                        "stCallBackImport::slot[2] returned a null parser shared_ptr.");

                    fnImportParser(ctrlPtr, pParserVal, pParserRep);
                    setHelperModified(helperPtr, 1);

                    IntPtr newTree = fnGetTagTree(wrapperPtr);
                    IntPtr extraAttr = fnGetExtraAttr(wrapperPtr);
                    Require(newTree != IntPtr.Zero, "FreeTag wrapper returned null tag tree after import.");
                    registerTagTree(newTree, extraAttr, 1);
                    result["tag_tree_updated"] = true;

                    // Sync existing channels metadata against the newly registered tag tree
                    syncChannels(dataTagPtr);

                    // Phase 6: Add/update requested channels via CDeviceDataTag::slot[5]
                    result["operation_phase"] = "add_device_channels";
                    var specByTag = new Dictionary<string, TagImportSpec>(StringComparer.OrdinalIgnoreCase);
                    var tagsToAdd = new List<string>();
                    int skippedExistingChannels = 0;
                    foreach (var spec in requestedSpecs) {
                        if (!specByTag.ContainsKey(spec.TagName)) specByTag.Add(spec.TagName, spec);
                        if (skipExistingChannels && existingTags.Contains(spec.TagName)) {
                            skippedExistingChannels++;
                            continue;
                        }
                        tagsToAdd.Add(spec.TagName);
                    }
                    result["skipped_existing_channel_count"] = skippedExistingChannels;
                    result["added_or_updated_channel_request_count"] = tagsToAdd.Count;

                    if (tagsToAdd.Count > 0) {
                        var addTags = Abi.Bind<AddDeviceTagsFn>("device_data_add_tags");
                        using (var nativeReqVec = new NativeTagReqVector(Abi, tagsToAdd)) {
                            addTags(dataTagPtr, nativeReqVec.Header);
                        }
                    }

                    // Phase 7: Auto-create missing variables & batch bind channels via CDeviceDataTag::slot[21]
                    result["operation_phase"] = "create_and_bind_variables";
                    var afterAddChannels = ReadDeviceChannels(dataTagPtr);
                    result["channels_after_add_count"] = afterAddChannels.Count;

                    var desiredBindings = new List<KeyValuePair<int, string>>();
                    var varCreateSpecs = new Dictionary<string, TagImportSpec>(StringComparer.OrdinalIgnoreCase);
                    var varInferredType = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
                    int preservedBindingCount = 0;
                    int newBindingCount = 0;

                    foreach (var ch in afterAddChannels) {
                        TagImportSpec spec;
                        bool inRequest = specByTag.TryGetValue(ch.TagName, out spec);
                        string targetVar = null;
                        bool isPreserved = false;

                        if (inRequest && !String.IsNullOrEmpty(spec.ExplicitVarName)) {
                            targetVar = spec.ExplicitVarName;
                        } else if (preserveOldBindings && oldBindings.TryGetValue(ch.TagName, out targetVar) && !String.IsNullOrEmpty(targetVar)) {
                            isPreserved = true;
                        } else if (bindVars && inRequest) {
                            targetVar = !String.IsNullOrEmpty(ch.VarName) ? ch.VarName : BuildDefaultVarName(varPrefix, ch.TagName);
                        }

                        if (!String.IsNullOrEmpty(targetVar)) {
                            if (isPreserved) preservedBindingCount++;
                            else if (inRequest && String.IsNullOrEmpty(ch.VarName)) newBindingCount++;

                            if (!String.Equals(ch.VarName, targetVar, StringComparison.Ordinal)) {
                                desiredBindings.Add(new KeyValuePair<int, string>(ch.VectorIndex, targetVar));
                            }
                            if (autoCreateVars && !varInferredType.ContainsKey(targetVar)) {
                                int nativeType = ResolveMcgsNativeType(spec, xmlLeafMap, ch);
                                varInferredType[targetVar] = nativeType;
                                if (inRequest) varCreateSpecs[targetVar] = spec;
                            }
                        }
                    }

                    int createdVarCount = 0;
                    int reusedVarCount = 0;
                    if (autoCreateVars && varInferredType.Count > 0) {
                        var varCache = BuildVariableLookup(dataMgr);
                        var creator = Abi.Bind<CreateNativeVariable>("data_create_variable");
                        var setComment = Abi.Bind<SetVariableText>("set_data_comment");
                        var setUnit = Abi.Bind<SetVariableText>("set_data_unit");
                        foreach (var kv in varInferredType) {
                            TagImportSpec spec;
                            varCreateSpecs.TryGetValue(kv.Key, out spec);
                            string comment = spec != null ? spec.Comment : null;
                            string unit = spec != null ? spec.Unit : null;
                            var outcome = EnsureScalarVariable(dataMgr, dataSvc, creator, setComment, setUnit,
                                varCache, kv.Key, kv.Value, comment, unit);
                            if (outcome.Created) createdVarCount++;
                            else reusedVarCount++;
                        }
                    }
                    result["created_variable_count"] = createdVarCount;
                    result["reused_variable_count"] = reusedVarCount;
                    result["preserved_binding_count"] = preservedBindingCount;
                    result["new_binding_count"] = newBindingCount;
                    result["batch_link_applied_count"] = desiredBindings.Count;

                    if (desiredBindings.Count > 0) {
                        var bindNames = new List<string>(desiredBindings.Count);
                        var bindIndices = new List<int>(desiredBindings.Count);
                        foreach (var pair in desiredBindings) {
                            bindIndices.Add(pair.Key);
                            bindNames.Add(pair.Value);
                        }
                        var batchLink = Abi.Bind<BatchLinkChannelsFn>("device_data_batch_link");
                        using (var nameVec = new NativeCStringVector(Abi, bindNames))
                        using (var idxVec = new NativeUInt32Vector(bindIndices)) {
                            bool linkOk = batchLink(dataTagPtr, nameVec.Header, idxVec.Header);
                            Require(linkOk, "CDeviceDataTag::slot[21] batch variable binding returned false.");
                        }
                    }

                    // Phase 8: Mark dirty, refresh open device views, save & optional F4 compile
                    result["operation_phase"] = "refresh_and_save";
                    Abi.Bind<SetByteFlag>("dev_obj_set_modified")(devPtr, 1);
                    Abi.Bind<SetDeviceModifiableFlag>("device_set_modified")(devMod, 1);
                    if (context.Ptr(devPtr, "dev_obj_doc") != IntPtr.Zero) {
                        Abi.Bind<RefreshDeviceView>("dev_obj_refresh_view")(devPtr);
                        result["device_view_refreshed"] = true;
                    } else {
                        result["device_view_refreshed"] = false;
                    }

                    if (save) {
                        PersistProject(true, createdVarCount > 0 || DataDirty(dataMgr) != 0, true, true, result);
                    }

                    var finalChannels = ReadDeviceChannels(dataTagPtr);
                    int finalBound = 0;
                    foreach (var ch in finalChannels)
                        if (!String.IsNullOrEmpty(ch.VarName)) finalBound++;
                    result["channels_after_count"] = finalChannels.Count;
                    result["bound_channels_after_count"] = finalBound;
                    result["total_data_count"] = ReadVariablePointers(dataMgr).Count;

                    if (compile) {
                        result["operation_phase"] = "compile";
                        VerifyFeature(Abi, "compile");
                        var compileResult = new Dictionary<string, object> { {"ok", true} };
                        CompileProject(context, compileResult);
                        result["compile"] = compileResult;
                    }

                    result["operation_phase"] = "complete";
                    result["status"] = save ? "imported_and_saved" : "imported_unsaved";
                } catch (InvalidOperationException error) {
                    FailPageWrite(result, error);
                } catch (IOException error) {
                    FailPageWrite(result, new InvalidOperationException(error.Message));
                } catch (XmlException error) {
                    FailPageWrite(result, new InvalidOperationException("FreeTag XML parse error: " + error.Message));
                } finally {
                    if (spCbBuf != IntPtr.Zero) {
                        try { ReleaseForeignSharedPtr(spCbBuf); }
                        finally { Marshal.FreeHGlobal(spCbBuf); }
                    }
                    if (!String.IsNullOrEmpty(tempAsciiXml)) {
                        try { if (File.Exists(tempAsciiXml)) File.Delete(tempAsciiXml); }
                        catch (IOException) { }
                        catch (UnauthorizedAccessException) { }
                    }
                }
            }

            private static string FreeTagVariablePrefix(Dictionary<string, object> options, DeviceRecord target) {
                object raw;
                if (!options.TryGetValue("var_prefix", out raw) || raw == null) return target.Name + "_";
                var prefix = raw as string;
                Require(prefix != null && prefix.IndexOf('\0') < 0, "Invalid FreeTag variable prefix.");
                return prefix;
            }

            private static void RequireFreeTagIdentity(DeviceRecord before, DeviceRecord live) {
                Require(before.Pointer == live.Pointer && before.HelperPointer == live.HelperPointer &&
                    before.DataTagPointer == live.DataTagPointer && before.UiPath == live.UiPath &&
                    before.FullPath.Length == live.FullPath.Length, "FreeTag target changed before tree swap.");
                for (int i = 0; i < before.FullPath.Length; i++)
                    Require(before.FullPath[i] == live.FullPath[i], "FreeTag parent path changed before tree swap.");
            }

            private int TagDeviceId(DeviceRecord row) {
                // SelectSerialBranch uses this CDevObj base field for the same tree.
                try {
                    int id = context.Word(row.Pointer, "serial_device_id");
                    Require(id >= 0, "Invalid Stu tag device ID.");
                    return id;
                } catch (KeyNotFoundException) {
                    throw new InvalidOperationException("No verified Stu device ID field is available.");
                }
            }

            private static DeviceRecord FindFreeTagDevice(IEnumerable<DeviceRecord> devices, DeviceSelector selector,
                int? requestedId = null, Func<DeviceRecord, int> readId = null) {
                Require(!requestedId.HasValue || (requestedId.Value >= 0 && readId != null),
                    "Missing or invalid FreeTag device identity.");
                DeviceRecord target = null;
                foreach (var row in devices) {
                    if (!row.IsTagDevice || !selector.Matches(row) || MatchesS7PlusDriver(row.UiPath)) continue;
                    if (requestedId.HasValue && readId(row) != requestedId.Value) continue;
                    // Explicit paths also support renamed modules. The loaded controller
                    // and its import interface are verified before the native call.
                    if (!selector.Specified && !Regex.IsMatch(Path.GetFileName(row.UiPath ?? ""),
                        @"free[ _.-]*tag", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)) continue;
                    Require(target == null, "Multiple FreeTag devices match. Specify a unique parent/device path.");
                    target = row;
                }
                Require(target != null, "Target Stu FreeTag device was not found: " + selector.Device);
                return target;
            }

            private static void ValidateFreeTagImportOptions(Dictionary<string, object> options) {
                Require(options.ContainsKey("xml_path"), "Stu device-freetag-import requires xml_path.");
                var allowed = new HashSet<string>(StringComparer.Ordinal) {
                    "device", "full_path", "device_path", "parent_path", "native_id",
                    "xml_path", "tags", "import_all", "var_prefix", "auto_create_variables",
                    "bind_variables", "preserve_existing_bindings", "skip_existing_channels",
                    "save", "compile", "allow_dirty"
                };
                foreach (var key in options.Keys)
                    Require(allowed.Contains(key), "Unknown FreeTag import option: " + key);
                object raw;
                if (options.TryGetValue("native_id", out raw))
                    Require(raw is int && (int)raw >= 0, "Invalid FreeTag native_id.");
                if (options.TryGetValue("device", out raw))
                    Require(raw is string || raw is IList, "Invalid FreeTag device.");
                Require(!(options.ContainsKey("device_path") && options.ContainsKey("full_path")),
                    "Specify only one FreeTag full path.");
                foreach (var key in new[] { "full_path", "device_path", "parent_path" })
                    if (options.TryGetValue(key, out raw))
                        Require(raw is IList, "The FreeTag " + key + " must be an array.");
            }

            private static List<TagImportSpec> BuildRequestedTagSpecs(
                Dictionary<string, object> options, bool hasExplicitTags, bool importAll, List<XmlLeafTag> xmlLeaves) {
                var list = new List<TagImportSpec>();
                var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                if (hasExplicitTags) {
                    var rawTags = options["tags"] as IEnumerable;
                    Require(rawTags != null && !(options["tags"] is string), "Option 'tags' must be an array.");
                    foreach (object item in rawTags) {
                        if (item is string) {
                            string name = (string)item;
                            Require(!String.IsNullOrWhiteSpace(name), "Empty tag name in 'tags' list.");
                            if (seen.Add(name)) list.Add(new TagImportSpec { TagName = name });
                        } else {
                            var specMap = StuNativeProfile.Map(item);
                            string name = NativeEngineeringDeliveryLayout.Value(specMap, "tag");
                            Require(!String.IsNullOrWhiteSpace(name), "Empty tag name in tag specification.");
                            var spec = new TagImportSpec {
                                TagName = name,
                                ExplicitVarName = specMap.ContainsKey("var_name") && specMap["var_name"] != null
                                    ? NativeEngineeringDeliveryLayout.Value(specMap, "var_name") : null,
                                ExplicitNativeType = specMap.ContainsKey("native_type") && specMap["native_type"] != null
                                    ? (int?)StuNativeProfile.Number(specMap["native_type"]) : null,
                                Comment = specMap.ContainsKey("comment") ? specMap["comment"] as string : null,
                                Unit = specMap.ContainsKey("unit") ? specMap["unit"] as string : null
                            };
                            if (spec.ExplicitNativeType.HasValue)
                                Require(spec.ExplicitNativeType.Value >= 1 && spec.ExplicitNativeType.Value <= 3,
                                    "Explicit native_type must be 1, 2 or 3 for tag: " + name);
                            if (seen.Add(name)) list.Add(spec);
                        }
                    }
                } else if (importAll) {
                    foreach (var leaf in xmlLeaves) {
                        if (seen.Add(leaf.TagName)) list.Add(new TagImportSpec { TagName = leaf.TagName });
                    }
                }
                return list;
            }

            private static string BuildDefaultVarName(string prefix, string plcTag) {
                string sanitized = TagSanitizeRegex.Replace(plcTag, "_");
                return prefix + sanitized;
            }

            private static int ResolveMcgsNativeType(TagImportSpec spec, Dictionary<string, XmlLeafTag> xmlMap, ChannelRecord ch) {
                if (spec != null && spec.ExplicitNativeType.HasValue) return spec.ExplicitNativeType.Value;
                XmlLeafTag leaf;
                if (xmlMap.TryGetValue(ch.TagName, out leaf) && leaf.NativeType >= 1 && leaf.NativeType <= 3)
                    return leaf.NativeType;
                if (ch.VarType >= 1 && ch.VarType <= 3) return ch.VarType;
                return 2;
            }

            private static void ScanUiLoadAndParseTargets(
                IntPtr fnCbImportDlg, IntPtr uiBase, int uiSize, out IntPtr fnLoadFile, out IntPtr fnParseXml) {
                const int scanLen = 0x240;
                var buf = new byte[scanLen];
                Marshal.Copy(fnCbImportDlg, buf, 0, scanLen);

                var loadHits = new List<IntPtr>();
                var parseHits = new List<IntPtr>();
                int loadOffset = -1;

                for (int i = 0; i < scanLen - 7; i++) {
                    // mov ecx, [esi + 0x10] => 8B 4E 10
                    if (buf[i] != 0x8B || buf[i + 1] != 0x4E || buf[i + 2] != 0x10) continue;

                    // LoadFile pattern: within +3..+48 bytes, E8 <rel32> immediately followed by 84 C0 (test al, al)
                    int maxJ = Math.Min(scanLen - 7, i + 48);
                    for (int j = i + 3; j < maxJ; j++) {
                        if (buf[j] == 0xE8 && buf[j + 5] == 0x84 && buf[j + 6] == 0xC0) {
                            int rel = BitConverter.ToInt32(buf, j + 1);
                            IntPtr target = new IntPtr(unchecked(fnCbImportDlg.ToInt32() + j + 5 + rel));
                            if (StuNativeProfile.InModuleRange(uiBase, uiSize, target, 1, true)) {
                                if (!loadHits.Contains(target)) loadHits.Add(target);
                                if (loadOffset < 0) loadOffset = j;
                            }
                        }
                    }

                    // ParseXml pattern: immediate E8 <rel32> followed within 8 bytes by 85 C0 (test eax, eax)
                    if (loadOffset >= 0 && i > loadOffset && i + 12 < scanLen && buf[i + 3] == 0xE8) {
                        bool hasTestEax = false;
                        int endCheck = Math.Min(scanLen - 1, i + 15);
                        for (int k = i + 8; k < endCheck; k++) {
                            if (buf[k] == 0x85 && buf[k + 1] == 0xC0) { hasTestEax = true; break; }
                        }
                        if (hasTestEax) {
                            int rel = BitConverter.ToInt32(buf, i + 4);
                            IntPtr target = new IntPtr(unchecked(fnCbImportDlg.ToInt32() + i + 8 + rel));
                            if (StuNativeProfile.InModuleRange(uiBase, uiSize, target, 1, true)) {
                                if (!parseHits.Contains(target)) parseHits.Add(target);
                            }
                        }
                    }
                }

                Require(loadHits.Count == 1 && parseHits.Count == 1 && loadHits[0] != parseHits[0],
                    "Dynamic .ui scan failed to uniquely locate LoadFile (" + loadHits.Count +
                    ") and ParseXml (" + parseHits.Count + ") inside stCallBackImport::slot[3].");
                fnLoadFile = loadHits[0];
                fnParseXml = parseHits[0];
            }

            private static void ReleaseForeignSharedPtr(IntPtr spBuf) {
                IntPtr rep = StuNativeProfile.Pointer(spBuf, 4);
                if (rep == IntPtr.Zero) return;
                Marshal.WriteInt32(spBuf, 0, 0);
                Marshal.WriteInt32(spBuf, 4, 0);
                // MSVC110 _Ref_count_base: +0 vtable, +4 _Uses, +8 _Weaks
                int uses = StuNativeProfile.Word(rep, 4) - 1;
                Marshal.WriteInt32(rep, 4, uses);
                if (uses == 0) {
                    IntPtr repVt = StuNativeProfile.Pointer(rep, 0);
                    var destroy = (NativeVoid)Marshal.GetDelegateForFunctionPointer(
                        StuNativeProfile.Pointer(repVt, 0), typeof(NativeVoid));
                    destroy(rep);
                    int weaks = StuNativeProfile.Word(rep, 8) - 1;
                    Marshal.WriteInt32(rep, 8, weaks);
                    if (weaks == 0) {
                        var deleteThis = (NativeVoid)Marshal.GetDelegateForFunctionPointer(
                            StuNativeProfile.Pointer(repVt, IntPtr.Size), typeof(NativeVoid));
                        deleteThis(rep);
                    }
                }
            }

            private static List<XmlLeafTag> ParseFreeTagXmlLeaves(string xmlPath) {
                var doc = new XmlDocument { XmlResolver = null };
                doc.Load(xmlPath);
                Require(doc.DocumentElement != null, "FreeTag XML has no root element.");

                var types = new Dictionary<string, XmlTypeInfo>(StringComparer.Ordinal);
                foreach (XmlNode node in doc.DocumentElement.ChildNodes) {
                    if (node.NodeType != XmlNodeType.Element || node.LocalName != "TypeList") continue;
                    foreach (XmlNode tnode in node.ChildNodes) {
                        if (tnode.NodeType != XmlNodeType.Element) continue;
                        string tname = Attr(tnode, "name");
                        if (String.IsNullOrEmpty(tname)) continue;
                        if (tnode.LocalName == "TypeSimple") {
                            types[tname] = new XmlTypeInfo {
                                Kind = "simple",
                                IecName = Attr(tnode, "iecname"),
                                TypeClass = Attr(tnode, "typeclass")
                            };
                        } else if (tnode.LocalName == "TypeUserDef") {
                            var fields = new List<XmlStructField>();
                            foreach (XmlNode fnode in tnode.ChildNodes) {
                                if (fnode.NodeType == XmlNodeType.Element && fnode.LocalName == "UserDefElement") {
                                    string fname = Attr(fnode, "name");
                                    if (String.IsNullOrEmpty(fname)) fname = Attr(fnode, "iecname");
                                    string ftype = Attr(fnode, "type");
                                    if (!String.IsNullOrEmpty(fname) && !String.IsNullOrEmpty(ftype)) {
                                        fields.Add(new XmlStructField {
                                            Name = fname,
                                            TypeName = ftype,
                                            Access = Attr(fnode, "access")
                                        });
                                    }
                                }
                            }
                            types[tname] = new XmlTypeInfo {
                                Kind = "userdef",
                                IecName = Attr(tnode, "iecname"),
                                TypeClass = Attr(tnode, "typeclass"),
                                Fields = fields
                            };
                        } else if (tnode.LocalName == "TypeArray") {
                            var dims = new List<XmlArrayDim>();
                            foreach (XmlNode dnode in tnode.ChildNodes) {
                                if (dnode.NodeType == XmlNodeType.Element && dnode.LocalName == "ArrayDim") {
                                    int minV, maxV;
                                    if (Int32.TryParse(Attr(dnode, "minrange"), NumberStyles.Integer, CultureInfo.InvariantCulture, out minV) &&
                                        Int32.TryParse(Attr(dnode, "maxrange"), NumberStyles.Integer, CultureInfo.InvariantCulture, out maxV) &&
                                        maxV >= minV && maxV - minV < 4096) {
                                        dims.Add(new XmlArrayDim { Min = minV, Max = maxV });
                                    }
                                }
                            }
                            types[tname] = new XmlTypeInfo {
                                Kind = "array",
                                IecName = Attr(tnode, "iecname"),
                                TypeClass = Attr(tnode, "typeclass"),
                                BaseType = Attr(tnode, "basetype"),
                                Dims = dims
                            };
                        }
                    }
                }

                var leaves = new List<XmlLeafTag>();
                foreach (XmlNode node in doc.DocumentElement.ChildNodes) {
                    if (node.NodeType != XmlNodeType.Element || node.LocalName != "NodeList") continue;
                    foreach (XmlNode child in node.ChildNodes) {
                        if (child.NodeType == XmlNodeType.Element && child.LocalName == "Node")
                            WalkSymbolNode(child, String.Empty, types, leaves, 0);
                    }
                }
                return leaves;
            }

            private static void WalkSymbolNode(
                XmlNode node, string prefix, Dictionary<string, XmlTypeInfo> types, List<XmlLeafTag> leaves, int depth) {
                Require(depth <= 16 && leaves.Count <= MaxCatalogEntries,
                    "FreeTag XML node expansion exceeded depth or leaf limit.");
                string name = Attr(node, "name");
                string path = String.IsNullOrEmpty(prefix) ? name : prefix + "." + name;
                string typeName = Attr(node, "type");
                string access = Attr(node, "access");
                if (!String.IsNullOrEmpty(typeName)) {
                    ExpandType(path, typeName, access, types, leaves, depth + 1);
                }
                foreach (XmlNode child in node.ChildNodes) {
                    if (child.NodeType == XmlNodeType.Element && child.LocalName == "Node")
                        WalkSymbolNode(child, path, types, leaves, depth + 1);
                }
            }

            private static void ExpandType(
                string path, string typeName, string access, Dictionary<string, XmlTypeInfo> types, List<XmlLeafTag> leaves, int depth) {
                Require(depth <= 16 && leaves.Count <= MaxCatalogEntries,
                    "FreeTag XML type expansion exceeded depth or leaf limit.");
                XmlTypeInfo info;
                if (!types.TryGetValue(typeName, out info) || info.Kind == "simple") {
                    string tc = info != null ? info.TypeClass : String.Empty;
                    string iec = info != null && !String.IsNullOrEmpty(info.IecName) ? info.IecName : typeName;
                    leaves.Add(new XmlLeafTag {
                        TagName = path,
                        PlcType = iec,
                        TypeClass = tc,
                        Access = access,
                        NativeType = MapPlcTypeToMcgsKind(iec, tc)
                    });
                    return;
                }
                if (info.Kind == "userdef" && info.Fields != null) {
                    foreach (var field in info.Fields) {
                        string nextAccess = !String.IsNullOrEmpty(field.Access) ? field.Access : access;
                        ExpandType(path + "." + field.Name, field.TypeName, nextAccess, types, leaves, depth + 1);
                    }
                    return;
                }
                if (info.Kind == "array" && info.Dims != null && info.Dims.Count > 0 && !String.IsNullOrEmpty(info.BaseType)) {
                    ExpandArrayDims(path, info.BaseType, access, info.Dims, 0, new List<int>(info.Dims.Count), types, leaves, depth + 1);
                }
            }

            private static void ExpandArrayDims(
                string basePath, string baseType, string access, List<XmlArrayDim> dims, int dimIdx,
                List<int> indices, Dictionary<string, XmlTypeInfo> types, List<XmlLeafTag> leaves, int depth) {
                if (dimIdx == dims.Count) {
                    var sb = new StringBuilder(basePath);
                    sb.Append('[');
                    for (int i = 0; i < indices.Count; i++) {
                        if (i > 0) sb.Append(',');
                        sb.Append(indices[i].ToString(CultureInfo.InvariantCulture));
                    }
                    sb.Append(']');
                    ExpandType(sb.ToString(), baseType, access, types, leaves, depth);
                    return;
                }
                var dim = dims[dimIdx];
                for (int v = dim.Min; v <= dim.Max; v++) {
                    indices.Add(v);
                    ExpandArrayDims(basePath, baseType, access, dims, dimIdx + 1, indices, types, leaves, depth);
                    indices.RemoveAt(indices.Count - 1);
                }
            }

            private static int MapPlcTypeToMcgsKind(string iecName, string typeClass) {
                string tc = (typeClass ?? String.Empty).Trim();
                string iec = (iecName ?? String.Empty).Trim().ToUpperInvariant();
                if (String.Equals(tc, "Bool", StringComparison.OrdinalIgnoreCase) ||
                    String.Equals(tc, "Bit", StringComparison.OrdinalIgnoreCase) ||
                    iec == "BOOL" || iec == "BIT" || iec == "T_BOOL")
                    return 1;
                if (String.Equals(tc, "String", StringComparison.OrdinalIgnoreCase) ||
                    String.Equals(tc, "WString", StringComparison.OrdinalIgnoreCase) ||
                    iec.StartsWith("STRING", StringComparison.Ordinal) ||
                    iec.StartsWith("WSTRING", StringComparison.Ordinal) ||
                    iec.StartsWith("T_STRING", StringComparison.Ordinal) ||
                    iec.StartsWith("T_WSTRING", StringComparison.Ordinal))
                    return 3;
                return 2;
            }

            private static string Attr(XmlNode node, string name) {
                if (node == null || node.Attributes == null) return String.Empty;
                var a = node.Attributes[name];
                return a != null ? a.Value : String.Empty;
            }

            // Native std::vector<stTagReq_0x28> (40 bytes per element, 4 CStringW fields at +0x00, +0x04, +0x08, +0x24)
            private sealed class NativeTagReqVector : IDisposable {
                private static readonly int[] StringOffsets = { 0x00, 0x04, 0x08, 0x24 };
                private readonly NativeVoid dtor;
                private readonly List<IntPtr> constructedStrings = new List<IntPtr>();
                private IntPtr dataBuffer, headerBuffer;

                internal IntPtr Header { get { return headerBuffer; } }

                internal NativeTagReqVector(StuNativeProfile abi, List<string> tagNames) {
                    int elemSize = abi.Offset("tag_req_size");
                    Require(elemSize == 40, "Unexpected Stu stTagReq element size: " + elemSize);
                    var ctor = abi.BindImport<PageStringConstructor>("page_string_ctor");
                    dtor = abi.BindImport<NativeVoid>("page_string_dtor");

                    int totalBytes = checked(tagNames.Count * elemSize);
                    dataBuffer = Marshal.AllocHGlobal(totalBytes);
                    headerBuffer = Marshal.AllocHGlobal(12);
                    try {
                        Marshal.Copy(new byte[totalBytes], 0, dataBuffer, totalBytes);
                        IntPtr emptyText = Marshal.StringToHGlobalUni(String.Empty);
                        try {
                            for (int i = 0; i < tagNames.Count; i++) {
                                IntPtr elem = IntPtr.Add(dataBuffer, i * elemSize);
                                IntPtr tagText = Marshal.StringToHGlobalUni(tagNames[i]);
                                try {
                                    for (int s = 0; s < StringOffsets.Length; s++) {
                                        IntPtr fieldPtr = IntPtr.Add(elem, StringOffsets[s]);
                                        IntPtr src = (s == 0) ? tagText : emptyText;
                                        Require(ctor(fieldPtr, src) == fieldPtr,
                                            "Failed to construct native CStringW in stTagReq element.");
                                        constructedStrings.Add(fieldPtr);
                                    }
                                } finally {
                                    Marshal.FreeHGlobal(tagText);
                                }
                            }
                        } finally {
                            Marshal.FreeHGlobal(emptyText);
                        }
                        IntPtr endPtr = IntPtr.Add(dataBuffer, totalBytes);
                        Marshal.WriteIntPtr(headerBuffer, 0, dataBuffer);
                        Marshal.WriteIntPtr(headerBuffer, 4, endPtr);
                        Marshal.WriteIntPtr(headerBuffer, 8, endPtr);
                    } catch {
                        Dispose();
                        throw;
                    }
                }

                public void Dispose() {
                    try {
                        for (int i = constructedStrings.Count - 1; i >= 0; i--)
                            dtor(constructedStrings[i]);
                        constructedStrings.Clear();
                    } finally {
                        if (headerBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(headerBuffer); headerBuffer = IntPtr.Zero; }
                        if (dataBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(dataBuffer); dataBuffer = IntPtr.Zero; }
                    }
                }
            }

            // Native std::vector<CStringW> (4 bytes per element)
            private sealed class NativeCStringVector : IDisposable {
                private readonly NativeVoid dtor;
                private readonly List<IntPtr> constructedStrings = new List<IntPtr>();
                private IntPtr dataBuffer, headerBuffer;

                internal IntPtr Header { get { return headerBuffer; } }

                internal NativeCStringVector(StuNativeProfile abi, List<string> values) {
                    var ctor = abi.BindImport<PageStringConstructor>("page_string_ctor");
                    dtor = abi.BindImport<NativeVoid>("page_string_dtor");
                    int totalBytes = checked(values.Count * IntPtr.Size);
                    dataBuffer = Marshal.AllocHGlobal(totalBytes);
                    headerBuffer = Marshal.AllocHGlobal(12);
                    try {
                        Marshal.Copy(new byte[totalBytes], 0, dataBuffer, totalBytes);
                        for (int i = 0; i < values.Count; i++) {
                            IntPtr slot = IntPtr.Add(dataBuffer, i * IntPtr.Size);
                            IntPtr txt = Marshal.StringToHGlobalUni(values[i]);
                            try {
                                Require(ctor(slot, txt) == slot, "Failed to construct native CStringW in vector.");
                                constructedStrings.Add(slot);
                            } finally {
                                Marshal.FreeHGlobal(txt);
                            }
                        }
                        IntPtr endPtr = IntPtr.Add(dataBuffer, totalBytes);
                        Marshal.WriteIntPtr(headerBuffer, 0, dataBuffer);
                        Marshal.WriteIntPtr(headerBuffer, 4, endPtr);
                        Marshal.WriteIntPtr(headerBuffer, 8, endPtr);
                    } catch {
                        Dispose();
                        throw;
                    }
                }

                public void Dispose() {
                    try {
                        for (int i = constructedStrings.Count - 1; i >= 0; i--)
                            dtor(constructedStrings[i]);
                        constructedStrings.Clear();
                    } finally {
                        if (headerBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(headerBuffer); headerBuffer = IntPtr.Zero; }
                        if (dataBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(dataBuffer); dataBuffer = IntPtr.Zero; }
                    }
                }
            }

            // Native std::vector<uint32_t> (4 bytes per element)
            private sealed class NativeUInt32Vector : IDisposable {
                private IntPtr dataBuffer, headerBuffer;

                internal IntPtr Header { get { return headerBuffer; } }

                internal NativeUInt32Vector(List<int> values) {
                    int totalBytes = checked(values.Count * sizeof(int));
                    dataBuffer = Marshal.AllocHGlobal(totalBytes);
                    headerBuffer = Marshal.AllocHGlobal(12);
                    try {
                        for (int i = 0; i < values.Count; i++)
                            Marshal.WriteInt32(dataBuffer, i * sizeof(int), values[i]);
                        IntPtr endPtr = IntPtr.Add(dataBuffer, totalBytes);
                        Marshal.WriteIntPtr(headerBuffer, 0, dataBuffer);
                        Marshal.WriteIntPtr(headerBuffer, 4, endPtr);
                        Marshal.WriteIntPtr(headerBuffer, 8, endPtr);
                    } catch {
                        Dispose();
                        throw;
                    }
                }

                public void Dispose() {
                    if (headerBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(headerBuffer); headerBuffer = IntPtr.Zero; }
                    if (dataBuffer != IntPtr.Zero) { Marshal.FreeHGlobal(dataBuffer); dataBuffer = IntPtr.Zero; }
                }
            }
        }
    }
}
