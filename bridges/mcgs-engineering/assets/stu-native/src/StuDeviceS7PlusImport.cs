using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string S7PlusPlanAction = "device-s7plus-plan";
        private const string S7PlusImportAction = "device-s7plus-import";
        private const string S7PlusDriverName = "Siemens_S7plus_1200_1500_Tag.ui";
        private const string S7PlusWrapperRtti = ".?AV?$interface_wraper@VSiemensS7PlusDeviceCtrl@SiemensS7Plus@@@@";
        private const string S7PlusControllerRtti = ".?AVSiemensS7PlusDeviceCtrl@SiemensS7Plus@@";

        private sealed partial class StuDocument {
            private sealed class S7PlusRequest {
                internal string Device, ProjectFile, CacheFile, CacheOut;
                internal bool All, IncludeUdts, SkipExisting, CreateVariables, Bind, Save;
                internal int Batch;
                internal readonly List<string> Prefixes = new List<string>();
                internal readonly Dictionary<string, string> Tags = new Dictionary<string, string>(StringComparer.Ordinal);
                internal readonly Dictionary<string, int> Directions = new Dictionary<string, int>(StringComparer.Ordinal);
            }

            private sealed class S7PlusPlan {
                internal int TagsCount, BlocksCount, UdtsSkipped, EmptySkipped, Preserved, Retained, Add, Create;
                internal readonly List<object> Conflicts = new List<object>(), Unsupported = new List<object>();
                internal readonly List<S7PlusItem> Items = new List<S7PlusItem>();
                internal bool CanApply { get { return Conflicts.Count == 0 && Unsupported.Count == 0; } }
            }

            private sealed class S7PlusItem {
                internal StuS7PlusNative.Channel Leaf;
                internal string Variable;
                internal int Direction;
                internal bool Existing, CompletePlaceholder, Create, Link;
            }

            internal void RunS7PlusAction(string action, string runtimeRoot, object raw, Dictionary<string, object> result) {
                bool write = action == S7PlusImportAction;
                result["write_attempted"] = false;
                result["native_result_may_be_partial"] = false;
                result["automatic_retry"] = false;
                result["aglink_loaded"] = false;
                result["tree_published"] = false;
                result["variables_created"] = 0;
                result["channels_added"] = 0;
                result["bindings_verified"] = false;
                result["saved"] = false;
                result["cache_out_sha256"] = null;
                result["apply_available"] = false;
                result["operation_phase"] = "validate_request";
                try {
                    var request = ReadS7PlusRequest(raw, write);
                    if (write) result["batch_size"] = request.Batch;
                    VerifyFeature(Abi, action);
                    IntPtr deviceManager = DeviceManager(), document = DeviceDocument(deviceManager);
                    var target = FindS7PlusDevice(document, request.Device);
                    result["device"] = target.Name;
                    result["driver_path"] = target.UiPath;
                    result["channels_before_count"] = target.Channels.Count;
                    result["operation_phase"] = "locate_driver";
                    var roles = StuS7PlusRoleBinding.Resolve(target.UiModuleHandle, target.UiPath);
                    result["driver_location"] = roles.Describe();
                    if (request.ProjectFile == null && request.CacheFile == null) {
                        result["status"] = "driver_probed";
                        return;
                    }
                    IntPtr dataManager = DataManager();
                    var variables = BuildVariableLookup(dataManager);
                    result["operation_phase"] = "initialize_vendor_companion";
                    result["vendor_companion_initialization_required"] = roles.AgLinkBase == IntPtr.Zero;
                    using (roles.EnsureCompanion()) {
                        result["driver_location"] = roles.Describe();
                        result["vendor_companion_initialized"] = roles.CompanionInitializedForRequest;
                        result["vendor_companion_activation_status"] = roles.CompanionActivationStatus;
                        using (var source = new S7PlusSource(request.ProjectFile, request.CacheFile, roles)) {
                            result["operation_phase"] = "parse_symbols";
                            byte[] cache = source.Read();
                            result["tia_project_alias_used"] = source.AliasUsed;
                            result["cache_sha256"] = S7PlusSource.Sha256(cache);
                            var detached = StuS7PlusNative.Build(roles, cache, source.StageDirectory, 0);
                            result["aglink_loaded"] = true;
                            result["aglink_status"] = 0;
                            Require(detached.InnerBytes != null && detached.InnerBytes.Length > 0 &&
                                detached.Channels != null && detached.Channels.Count > 0, "S7Plus native tree returned no symbols.");
                            result["native_parser_records"] = detached.NativeParserRecords;
                            if (request.CacheOut != null) {
                                S7PlusSource.SaveNew(request.CacheOut, cache);
                                result["cache_out"] = request.CacheOut;
                                result["cache_out_sha256"] = result["cache_sha256"];
                            }
                            result["operation_phase"] = "build_channel_plan";
                            var plan = BuildS7PlusPlan(request, detached.Channels, target.Channels, variables);
                            WriteS7PlusPlan(result, plan, detached);
                            if (!plan.CanApply) {
                                result["status"] = "plan_conflicts";
                                result["apply_unavailable_reason"] = "The S7Plus plan has conflicts or unsupported channel types.";
                                if (write) {
                                    result["ok"] = false;
                                    result["error"] = result["apply_unavailable_reason"];
                                }
                                return;
                            }
                            if (plan.Items.Count == 0) {
                                result["status"] = "no_selected_channels";
                                result["apply_unavailable_reason"] = "No eligible S7Plus channels matched the request.";
                                if (write) {
                                    result["ok"] = false;
                                    result["error"] = result["apply_unavailable_reason"];
                                }
                                return;
                            }

                            result["operation_phase"] = "prepare_publication";
                            S7PlusPublishLease lease;
                            try {
                                CheckS7PlusProjectKey(target, roles, detached.RootAliases, result);
                                lease = PrepareS7PlusPublication(target, roles, detached.InnerBytes, cache,
                                    Path.Combine(runtimeRoot, "s7plus-publish"), result);
                            } catch (InvalidOperationException error) {
                                if (write) throw;
                                result["status"] = "planned";
                                result["apply_unavailable_reason"] = error.Message;
                                result["operation_phase"] = "complete";
                                return;
                            }
                            using (lease) {
                                result["apply_available"] = true;
                                if (!write) {
                                    result["status"] = "planned";
                                    result["operation_phase"] = "complete";
                                    return;
                                }
                                S7PlusCheckWriteRoles(target, deviceManager, document, dataManager, request.Save);
                                context.RequireProject();
                                S7PlusExecute(lease, target, deviceManager, dataManager, request, plan, variables, result);
                            }
                        }
                    }
                } catch (S7PlusAgLinkException error) {
                    result["aglink_status"] = String.Format(CultureInfo.InvariantCulture, "0x{0:X8}", unchecked((uint)error.NativeStatus));
                    FailS7PlusAction(result, error);
                } catch (InvalidOperationException error) {
                    FailS7PlusAction(result, error);
                } catch (IOException error) {
                    FailS7PlusAction(result, error);
                } catch (UnauthorizedAccessException error) {
                    FailS7PlusAction(result, error);
                } catch (ArgumentException error) {
                    FailS7PlusAction(result, error);
                }
            }

            private static void FailS7PlusAction(Dictionary<string, object> result, Exception error) {
                result["ok"] = false;
                result["error"] = error.Message;
                result["status"] = Object.Equals(result["native_result_may_be_partial"], true) ? "native_write_indeterminate" :
                    Object.Equals(result["write_attempted"], true) ? "write_failed" : "preflight_rejected";
            }

            private DeviceRecord FindS7PlusDevice(IntPtr document, string name) {
                DeviceRecord target = null;
                foreach (var row in EnumerateDevices(document, true)) {
                    if (!String.Equals(row.Name, name, StringComparison.Ordinal)) continue;
                    Require(target == null, "Multiple Stu devices matched name: " + name);
                    target = row;
                }
                Require(target != null && target.IsTagDevice && target.HelperPointer != IntPtr.Zero &&
                    target.DataTagPointer != IntPtr.Zero, "S7Plus CDeviceDllTag device is unavailable: " + name);
                Require(String.Equals(Path.GetFileName(target.UiPath), S7PlusDriverName, StringComparison.OrdinalIgnoreCase),
                    "The selected device uses another driver.");
                Require(target.WrapperPointer != IntPtr.Zero && target.UiModuleHandle != IntPtr.Zero,
                    "S7Plus driver must already be loaded by the current Stu device.");
                return target;
            }

            private void CheckS7PlusProjectKey(DeviceRecord target, StuS7PlusRoleBinding roles,
                Dictionary<string, string> candidate, Dictionary<string, object> result) {
                Require(candidate != null && candidate.Count == 1, "S7Plus publication requires an unambiguous source PLC project.");
                string existing = ReadS7PlusLiveProjectKey(target, roles);
                Require(!String.IsNullOrEmpty(existing), "S7Plus live device has no verified project key.");
                result["live_project_key"] = existing;
                Require(candidate.ContainsKey(existing),
                    "S7Plus source PLC project key does not match the device's persisted project key: " + existing);
            }

            private static S7PlusRequest ReadS7PlusRequest(object raw, bool write) {
                var options = raw == null ? new Dictionary<string, object>() : StuNativeProfile.Map(raw);
                foreach (var key in options.Keys) {
                    Require(key == "device" || key == "project_file" || key == "cache_file" || key == "cache_out" ||
                        key == "import_all" || key == "include_udts" || key == "path_prefixes" || key == "tags" ||
                        key == "skip_existing_channels" || key == "auto_create_variables" || key == "bind_variables" ||
                        (write && (key == "batch_size" || key == "save")), "Unknown S7Plus option: " + key);
                }
                var request = new S7PlusRequest {
                    Device = S7PlusText(options, "device", 256, false) ?? "设备0",
                    ProjectFile = S7PlusPath(options, "project_file"),
                    CacheFile = S7PlusPath(options, "cache_file"),
                    CacheOut = S7PlusPath(options, "cache_out"),
                    All = ReadBoolOption(options, "import_all", true),
                    IncludeUdts = ReadBoolOption(options, "include_udts", false),
                    SkipExisting = ReadBoolOption(options, "skip_existing_channels", true),
                    CreateVariables = ReadBoolOption(options, "auto_create_variables", true),
                    Bind = ReadBoolOption(options, "bind_variables", true),
                    Save = ReadBoolOption(options, "save", false),
                    Batch = options.ContainsKey("batch_size") ? StuNativeProfile.Number(options["batch_size"]) : 2000
                };
                Require(request.Batch >= 1 && request.Batch <= 4500, "S7Plus batch_size must be in 1..4500.");
                Require(request.ProjectFile == null || request.CacheFile == null, "Choose project_file or cache_file.");
                bool hasSource = request.ProjectFile != null || request.CacheFile != null;
                Require(hasSource || (!write && request.CacheOut == null && !options.ContainsKey("tags") &&
                    !options.ContainsKey("path_prefixes")), "S7Plus selection, import and cache_out require a symbol source.");
                if (request.ProjectFile != null)
                    Require(S7PlusSource.IsProjectFile(request.ProjectFile) && File.Exists(request.ProjectFile),
                        "project_file must be an existing .apNN file. Restore TIA archives before import.");
                if (request.CacheFile != null) {
                    S7PlusCachePath(request.CacheFile);
                    Require(File.Exists(request.CacheFile), "S7Plus cache_file was not found.");
                }
                if (request.CacheOut != null) {
                    S7PlusCachePath(request.CacheOut);
                    Require(!File.Exists(request.CacheOut) && Directory.Exists(Path.GetDirectoryName(request.CacheOut)),
                        "cache_out must be a new .aglink file in an existing directory.");
                }
                if (options.ContainsKey("path_prefixes")) {
                    var seen = new HashSet<string>(StringComparer.Ordinal);
                    foreach (object rawPrefix in S7PlusList(options["path_prefixes"], "path_prefixes")) {
                        var prefix = rawPrefix as string;
                        Require(!String.IsNullOrWhiteSpace(prefix) && prefix.Length <= 32767 &&
                            prefix.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0, "S7Plus prefix is invalid.");
                        prefix = prefix.TrimEnd('.');
                        Require(prefix.Length > 0 && seen.Add(prefix), "Repeated or empty S7Plus prefix: " + prefix);
                        request.Prefixes.Add(prefix);
                    }
                }
                if (options.ContainsKey("tags")) {
                    foreach (object rawTag in S7PlusList(options["tags"], "tags")) {
                        var tag = StuNativeProfile.Map(rawTag);
                        foreach (string key in tag.Keys)
                            Require(key == "tag" || key == "var_name" || key == "rw_dir",
                                "S7Plus tag selectors accept tag, optional var_name and optional rw_dir.");
                        string path = S7PlusText(tag, "tag", 32767, true);
                        string variable = S7PlusText(tag, "var_name", 256, false);
                        Require(request.Bind || variable == null, "var_name requires bind_variables.");
                        Require(!request.Tags.ContainsKey(path), "Repeated S7Plus tag selector: " + path);
                        request.Tags.Add(path, variable);
                        object direction;
                        if (tag.TryGetValue("rw_dir", out direction)) {
                            Require(direction is int && ((int)direction == 0 || (int)direction == 2),
                                "S7Plus rw_dir must be 0 (read) or 2 (read/write).");
                            request.Directions.Add(path, (int)direction);
                        }
                    }
                }
                Require(!hasSource || request.All || request.Prefixes.Count != 0 || request.Tags.Count != 0,
                    "import_all=false requires path_prefixes or tags.");
                return request;
            }

            private static IList S7PlusList(object raw, string field) {
                var list = raw as IList;
                Require(list != null && list.Count <= MaxCatalogEntries, "S7Plus " + field + " must be an array.");
                return list;
            }

            private static string S7PlusText(Dictionary<string, object> options, string key, int max, bool required) {
                object raw;
                if (!options.TryGetValue(key, out raw)) {
                    Require(!required, "Missing S7Plus " + key + ".");
                    return null;
                }
                var text = raw as string;
                Require(!String.IsNullOrWhiteSpace(text) && text.Length <= max &&
                    text.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0, "Invalid S7Plus " + key + ".");
                return text;
            }

            private static string S7PlusPath(Dictionary<string, object> options, string key) {
                string path = S7PlusText(options, key, 32767, false);
                return path == null ? null : NativeEngineeringDeliveryLayout.Absolute(path);
            }

            private static void S7PlusCachePath(string path) {
                Require(String.Equals(Path.GetExtension(path), ".aglink", StringComparison.OrdinalIgnoreCase),
                    "S7Plus cache paths must use the .aglink extension.");
            }

            private static bool S7PlusBelow(string path, string prefix) {
                return path.Length > prefix.Length && path[prefix.Length] == '.' &&
                    path.StartsWith(prefix, StringComparison.Ordinal);
            }

            private static string S7PlusSanitizeAlias(string value) {
                var text = new StringBuilder(value.Length + 1);
                for (int i = 0; i < value.Length; i++) {
                    var category = CharUnicodeInfo.GetUnicodeCategory(value, i);
                    bool letter = category == UnicodeCategory.UppercaseLetter || category == UnicodeCategory.LowercaseLetter ||
                        category == UnicodeCategory.TitlecaseLetter || category == UnicodeCategory.ModifierLetter ||
                        category == UnicodeCategory.OtherLetter || category == UnicodeCategory.LetterNumber;
                    bool digit = category == UnicodeCategory.DecimalDigitNumber;
                    bool pair = Char.IsHighSurrogate(value[i]) && i + 1 < value.Length && Char.IsLowSurrogate(value[i + 1]);
                    if (text.Length == 0 && digit) text.Append('_');
                    if (letter || digit) {
                        text.Append(value[i]);
                        if (pair) text.Append(value[i + 1]);
                    } else text.Append('_');
                    if (pair) i++;
                }
                return text.ToString();
            }

            private static S7PlusPlan BuildS7PlusPlan(S7PlusRequest options, IList<StuS7PlusNative.Channel> leaves,
                List<ChannelRecord> current, Dictionary<string, VariableRecord> variableRecords) {
                var plan = new S7PlusPlan();
                var all = new Dictionary<string, StuS7PlusNative.Channel>(StringComparer.Ordinal);
                var existing = new Dictionary<string, ChannelRecord>(StringComparer.Ordinal);
                var occupied = new Dictionary<string, VariableRecord>(StringComparer.Ordinal);
                var owners = new Dictionary<string, string>(StringComparer.Ordinal);
                foreach (var variable in variableRecords.Values) {
                    string key = StuS7PlusCaseFold.Fold(variable.Name);
                    if (!occupied.ContainsKey(key)) occupied.Add(key, variable);
                    else plan.Conflicts.Add(S7PlusProblem("", variable.Name, "existing_casefold_collision"));
                }
                foreach (var row in current) {
                    if (String.IsNullOrEmpty(row.TagName) || existing.ContainsKey(row.TagName)) {
                        plan.Conflicts.Add(S7PlusProblem(row.TagName, row.VarName, "ambiguous_current_channel"));
                        continue;
                    }
                    existing.Add(row.TagName, row);
                    if (!String.IsNullOrEmpty(row.VarName)) {
                        string key = StuS7PlusCaseFold.Fold(row.VarName);
                        if (!owners.ContainsKey(key)) owners.Add(key, row.TagName);
                    }
                }

                foreach (var leaf in leaves) {
                    if (leaf == null || String.IsNullOrEmpty(leaf.Path)) {
                        plan.EmptySkipped++;
                        continue;
                    }
                    if (all.ContainsKey(leaf.Path)) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, leaf.Alias, "duplicate_driver_path"));
                        continue;
                    }
                    all.Add(leaf.Path, leaf);
                    bool isTag = S7PlusBelow(leaf.Path, "PLC.Tags");
                    bool isBlock = S7PlusBelow(leaf.Path, "PLC.Blocks");
                    bool isUdt = S7PlusBelow(leaf.Path, "PLC.UDTs");
                    if (isTag) plan.TagsCount++;
                    if (isBlock) plan.BlocksCount++;
                    if (isUdt && !options.IncludeUdts) plan.UdtsSkipped++;
                    bool allowed = isTag || isBlock || (isUdt && options.IncludeUdts);
                    if (!allowed) continue;
                    string requestedVar;
                    bool named = options.Tags.TryGetValue(leaf.Path, out requestedVar);
                    if (!named && !S7PlusPrefixSelected(options.Prefixes, leaf.Path) &&
                        !(options.All && options.Prefixes.Count == 0 && options.Tags.Count == 0)) continue;
                    if (leaf.NativeType < 1 || leaf.NativeType > 3) {
                        plan.Unsupported.Add(new Dictionary<string, object> {
                            {"tag", leaf.Path}, {"var_name", leaf.Alias}, {"reason", "unsupported_native_type"},
                            {"native_type", leaf.NativeType}, {"data_type", leaf.DataType}, {"rw_dir", leaf.RwDir}
                        });
                        continue;
                    }
                    ChannelRecord previous;
                    existing.TryGetValue(leaf.Path, out previous);
                    PlanS7PlusChannel(options, plan, occupied, owners, leaf, previous, requestedVar);
                }
                foreach (string path in options.Tags.Keys) {
                    if (!all.ContainsKey(path)) plan.Conflicts.Add(S7PlusProblem(path, null, "tag_not_found"));
                    else if (!(S7PlusBelow(path, "PLC.Tags") || S7PlusBelow(path, "PLC.Blocks") ||
                        (options.IncludeUdts && S7PlusBelow(path, "PLC.UDTs"))))
                        plan.Conflicts.Add(S7PlusProblem(path, null, "tag_excluded"));
                }
                foreach (var row in existing.Values) {
                    StuS7PlusNative.Channel leaf;
                    if (!all.TryGetValue(row.TagName, out leaf))
                        plan.Conflicts.Add(S7PlusProblem(row.TagName, row.VarName, "new_tree_would_orphan_channel"));
                    else if (!CanCompleteS7PlusPlaceholder(options, row, leaf) &&
                        (!S7PlusCompatible(row, leaf, row.RwDir) ||
                        (row.RwDir != leaf.RwDir && !(row.RwDir == 0 && leaf.RwDir == 2))))
                        plan.Conflicts.Add(S7PlusProblem(row.TagName, row.VarName, "existing_channel_type_mismatch"));
                }
                plan.Retained = existing.Count;
                return plan;
            }

            private static bool S7PlusPrefixSelected(List<string> prefixes, string path) {
                foreach (var prefix in prefixes)
                    if (String.Equals(path, prefix, StringComparison.Ordinal) || S7PlusBelow(path, prefix)) return true;
                return false;
            }

            private static object S7PlusProblem(string tag, string variable, string reason) {
                return new Dictionary<string, object> { {"tag", tag}, {"var_name", variable}, {"reason", reason} };
            }

            private static bool S7PlusCompatible(ChannelRecord actual, StuS7PlusNative.Channel expected, int direction) {
                return actual.VarType == expected.NativeType && actual.DataType == expected.DataType &&
                    actual.RwDir == direction;
            }

            private static bool IsS7PlusHostPlaceholder(ChannelRecord actual, StuS7PlusNative.Channel leaf) {
                return actual.VarType == leaf.NativeType && actual.DataType == 0 && actual.RwDir == leaf.RwDir &&
                    actual.LegacyRwDir == actual.VarType &&
                    String.IsNullOrEmpty(actual.VarName) && String.Equals(actual.Comment, actual.TagName, StringComparison.Ordinal);
            }

            private static bool CanCompleteS7PlusPlaceholder(S7PlusRequest options, ChannelRecord original,
                StuS7PlusNative.Channel leaf) {
                string explicitName;
                return original != null && !options.SkipExisting && options.Bind &&
                    options.Tags.TryGetValue(leaf.Path, out explicitName) && !String.IsNullOrEmpty(explicitName) &&
                    options.Directions.ContainsKey(leaf.Path) && IsS7PlusHostPlaceholder(original, leaf);
            }

            private static void PlanS7PlusChannel(S7PlusRequest options, S7PlusPlan plan,
                Dictionary<string, VariableRecord> occupied, Dictionary<string, string> owners,
                StuS7PlusNative.Channel leaf, ChannelRecord previous, string explicitName) {
                string old = previous == null ? String.Empty : previous.VarName ?? String.Empty;
                bool completePlaceholder = CanCompleteS7PlusPlaceholder(options, previous, leaf);
                bool preserveDirection = previous != null && !completePlaceholder;
                int direction = preserveDirection ? previous.RwDir : leaf.RwDir;
                int requested;
                if (options.Directions.TryGetValue(leaf.Path, out requested)) {
                    if (requested != direction && (preserveDirection || requested != 0 || direction != 2)) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, old, "requested_direction_would_change_existing_or_exceed_native"));
                        return;
                    }
                    direction = requested;
                }
                var item = new S7PlusItem { Leaf = leaf, Existing = previous != null, Variable = old,
                    Direction = direction, CompletePlaceholder = completePlaceholder };
                if (item.Existing && options.SkipExisting) {
                    if (explicitName != null && !String.Equals(explicitName, old, StringComparison.Ordinal))
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, explicitName, "skip_existing_preserves_binding"));
                    if (old.Length != 0) plan.Preserved++;
                } else if (options.Bind) {
                    string raw = explicitName ?? (old.Length > 0 ? old : leaf.Alias);
                    string name = String.IsNullOrEmpty(raw) ? "" : S7PlusSanitizeAlias(raw);
                    if (name.Length == 0 || name.Length > 256) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, raw, "invalid_alias"));
                        return;
                    }
                    string key = StuS7PlusCaseFold.Fold(name);
                    string owner;
                    VariableRecord variable;
                    if (owners.TryGetValue(key, out owner) && owner != leaf.Path) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "casefold_alias_collision"));
                        return;
                    }
                    if (occupied.TryGetValue(key, out variable)) {
                        if (variable.Kind != leaf.NativeType) {
                            plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "existing_variable_type_mismatch"));
                            return;
                        }
                        if (explicitName == null && old.Length == 0) {
                            plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "generated_alias_matches_existing_variable"));
                            return;
                        }
                        name = variable.Name;
                    } else if (!options.CreateVariables) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "binding_variable_missing"));
                        return;
                    } else {
                        item.Create = true;
                        plan.Create++;
                    }
                    owners[key] = leaf.Path;
                    item.Variable = name;
                    item.Link = !String.Equals(old, name, StringComparison.Ordinal);
                }
                if (!item.Existing) plan.Add++;
                plan.Items.Add(item);
            }

            private static void WriteS7PlusPlan(Dictionary<string, object> result, S7PlusPlan plan,
                StuS7PlusNative.DetachedResult detached) {
                result["tags_count"] = plan.TagsCount;
                result["blocks_count"] = plan.BlocksCount;
                result["udts_skipped"] = plan.UdtsSkipped;
                result["empty_skipped"] = checked(plan.EmptySkipped + detached.EmptySkipped);
                result["root_aliases"] = detached.RootAliases;
                result["planned_channels_added"] = plan.Add;
                result["planned_variables_created"] = plan.Create;
                result["existing_channels_preserved"] = plan.Retained;
                result["selected_existing_bindings_preserved"] = plan.Preserved;
                result["selected_count"] = plan.Items.Count;
                result["naming_conflicts"] = plan.Conflicts;
                result["unsupported_types"] = plan.Unsupported;
                var rows = new List<object>(plan.Items.Count);
                foreach (var item in plan.Items) {
                    rows.Add(new Dictionary<string, object> {
                        {"tag", item.Leaf.Path}, {"var_name", item.Variable}, {"native_type", item.Leaf.NativeType},
                        {"data_type", item.Leaf.DataType}, {"rw_dir", item.Direction},
                        {"existing_channel", item.Existing}, {"create_variable", item.Create}
                    });
                }
                result["channels"] = rows;
            }

            private void S7PlusCheckWriteRoles(DeviceRecord target, IntPtr manager, IntPtr document,
                IntPtr data, bool save) {
                Abi.CheckSlot(target.HelperPointer, "device_dll_tag_helper", 30, "device_helper_set_modified");
                Abi.CheckSlot(target.Pointer, "device_dll_tag", 27, "dev_obj_refresh_view");
                Abi.CheckSlot(target.Pointer, "device_dll_tag", 37, "dev_obj_set_modified");
                Abi.CheckSlot(target.DataTagPointer, "device_data_tag", 5, "device_data_add_tags");
                Abi.CheckSlot(target.DataTagPointer, "device_data_tag", 21, "device_data_batch_link");
                Abi.CheckSlot(target.DataTagPointer, "device_data_tag", 26, "device_data_add_channels");
                Abi.CheckSlot(target.DataTagPointer, "device_data_tag", 48, "device_data_sync_channels");
                Abi.CheckSlot(IntPtr.Add(manager, Abi.Offset("device_manager_modifiable")),
                    "device_modifiable", 3, "device_set_modified");
                Abi.CheckSlot(IntPtr.Add(data, Abi.Offset("data_manager_service")), "data_service", 4, "data_create_variable");
                if (!save) return;
                VerifyFeature(Abi, ProjectSaveAction);
                Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(document, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                Require(isModified(context.Root) == 0 && isModified(document) == 0 && DataDirty(data) == 0,
                    "save=true requires clean initial documents. Save separately after reviewing the F4 result.");
            }

            private void S7PlusExecute(S7PlusPublishLease lease, DeviceRecord target, IntPtr deviceManager,
                IntPtr dataManager, S7PlusRequest options, S7PlusPlan plan,
                Dictionary<string, VariableRecord> variables, Dictionary<string, object> result) {
                result["operation_phase"] = "publish_tree";
                lease.Publish();
                // From this point new channels may reference the new tree. Retire the old
                // tree only through the lease; never restore it after partial channel writes.
                lease.Commit();
                result["tree_published"] = true;
                IntPtr service = IntPtr.Add(dataManager, Abi.Offset("data_manager_service"));
                var creator = Abi.Bind<CreateNativeVariable>("data_create_variable");
                var comment = Abi.Bind<SetVariableText>("set_data_comment");
                for (int start = 0; start < plan.Items.Count; start += options.Batch) {
                    result["batch_index"] = start / options.Batch;
                    int end = Math.Min(start + options.Batch, plan.Items.Count);
                    result["operation_phase"] = "create_variables";
                    for (int i = start; i < end; i++) {
                        var item = plan.Items[i];
                        if (!item.Create) continue;
                        var outcome = EnsureScalarVariable(dataManager, service, creator, comment, null,
                            variables, item.Variable, item.Leaf.NativeType, item.Leaf.Comment, null, true);
                        if (outcome.Created) result["variables_created"] = (int)result["variables_created"] + 1;
                    }
                    result["operation_phase"] = "create_channels";
                    var missing = new List<string>();
                    for (int i = start; i < end; i++)
                        if (!plan.Items[i].Existing) missing.Add(plan.Items[i].Leaf.Path);
                    if (missing.Count > 0) {
                        using (var req = new NativeTagReqVector(Abi, missing))
                            Abi.Bind<AddDeviceTagsFn>("device_data_add_tags")(target.DataTagPointer, req.Header);
                    }
                    var channels = IndexS7PlusChannels(ReadDeviceChannels(target.DataTagPointer, true));
                    var names = new List<string>();
                    var indices = new List<int>();
                    for (int i = start; i < end; i++) {
                        var item = plan.Items[i];
                        ChannelRecord actual;
                        Require(channels.TryGetValue(item.Leaf.Path, out actual),
                            "S7Plus native channel is missing after creation: " + item.Leaf.Path);
                        result["operation_phase"] = "configure_native_channel_metadata";
                        ConfigureS7PlusHostChannel(actual, item);
                        if (!item.Existing) result["channels_added"] = (int)result["channels_added"] + 1;
                        if (item.Link && !String.Equals(actual.VarName, item.Variable, StringComparison.Ordinal)) {
                            names.Add(item.Variable);
                            indices.Add(actual.VectorIndex);
                        }
                    }
                    result["operation_phase"] = "link_channels";
                    if (names.Count > 0) {
                        using (var n = new NativeCStringVector(Abi, names))
                        using (var x = new NativeUInt32Vector(indices))
                            Require(Abi.Bind<BatchLinkChannelsFn>("device_data_batch_link")(
                                target.DataTagPointer, n.Header, x.Header), "S7Plus native binding batch returned false.");
                    }
                }

                result["operation_phase"] = "mark_dirty_and_refresh";
                var modifiable = IntPtr.Add(deviceManager, Abi.Offset("device_manager_modifiable"));
                Abi.Bind<SetByteFlag>("device_helper_set_modified")(target.HelperPointer, 1);
                Abi.Bind<SetByteFlag>("dev_obj_set_modified")(target.Pointer, 1);
                Abi.Bind<SetDeviceModifiableFlag>("device_set_modified")(modifiable, 1);
                if (target.DocPointer != IntPtr.Zero)
                    Abi.Bind<RefreshDeviceView>("dev_obj_refresh_view")(target.Pointer);

                result["operation_phase"] = "verify_channels";
                var final = IndexS7PlusChannels(ReadDeviceChannels(target.DataTagPointer, true));
                var finalVariables = BuildVariableLookup(dataManager);
                var samples = new List<object>();
                foreach (var item in plan.Items) {
                    ChannelRecord record;
                    Require(final.TryGetValue(item.Leaf.Path, out record) && S7PlusCompatible(record, item.Leaf, item.Direction) &&
                        String.Equals(item.Variable ?? String.Empty, record.VarName ?? String.Empty, StringComparison.Ordinal),
                        "S7Plus final channel or binding differs: " + item.Leaf.Path);
                    if (!String.IsNullOrEmpty(item.Variable)) {
                        VariableRecord boundVariable;
                        Require(finalVariables.TryGetValue(item.Variable, out boundVariable) &&
                            boundVariable.Kind == item.Leaf.NativeType,
                            "S7Plus final binding variable is absent or has the wrong kind: " + item.Variable);
                    }
                    if (samples.Count < 32) samples.Add(record.Value());
                }
                Require(final.Count == target.Channels.Count + plan.Add, "S7Plus channel count differs after write.");
                var intended = new HashSet<string>(StringComparer.Ordinal);
                foreach (var item in plan.Items) intended.Add(item.Leaf.Path);
                foreach (var before in target.Channels) {
                    if (intended.Contains(before.TagName)) continue;
                    ChannelRecord existing;
                    Require(final.TryGetValue(before.TagName, out existing) && existing.VarType == before.VarType &&
                        existing.DataType == before.DataType && existing.RwDir == before.RwDir &&
                        String.Equals(existing.VarName, before.VarName, StringComparison.Ordinal),
                        "An unselected S7Plus channel changed: " + before.TagName);
                }
                int bound = 0;
                foreach (var record in final.Values)
                    if (!String.IsNullOrEmpty(record.VarName)) bound++;
                result["channels_after_count"] = final.Count;
                result["bound_channels_after_count"] = bound;
                result["sample_readback"] = samples;
                result["bindings_verified"] = true;

                if (options.Save) {
                    result["operation_phase"] = "check_before_save";
                    VerifyFeature(Abi, "compile");
                    var compiled = new Dictionary<string, object> { {"ok", true} };
                    CompileProject(context, compiled);
                    result["compile"] = compiled;
                    Require(S7PlusCompileClean(compiled), "S7Plus channels are in memory. Original check did not confirm zero errors.");
                    result["operation_phase"] = "save";
                    PersistProject(true, DataDirty(dataManager) != 0, true, true, result);
                    result["saved"] = Object.Equals(result["project_saved"], true);
                }
                result["native_result_may_be_partial"] = false;
                result["operation_phase"] = "complete";
                result["status"] = Object.Equals(result["saved"], true) ? "imported_and_saved" : "imported_unsaved";
            }

            private void ConfigureS7PlusHostChannel(ChannelRecord actual, S7PlusItem item) {
                if (S7PlusCompatible(actual, item.Leaf, item.Direction)) return;
                bool canConfigure = !item.Existing || item.CompletePlaceholder;
                Require(canConfigure && (IsS7PlusHostPlaceholder(actual, item.Leaf) ||
                    S7PlusCompatible(actual, item.Leaf, item.Leaf.RwDir)),
                    "S7Plus channel differs from the original native creation layout: " + item.Leaf.Path);
                Abi.CheckSlot(actual.Info, "chl_info_tag", 16, "chl_info_get_s7plus_rw_dir");
                Abi.CheckSlot(actual.Info, "chl_info_tag", 9, "chl_info_get_data_type");
                IntPtr type = IntPtr.Add(actual.Info, Abi.Offset("chl_info_data_type"));
                IntPtr direction = IntPtr.Add(actual.Info, Abi.Offset("chl_info_s7plus_rw_dir"));
                RequireS7PlusWritableWord(type);
                RequireS7PlusWritableWord(direction);
                Require(Marshal.ReadInt32(type) == actual.DataType && Marshal.ReadInt32(direction) == actual.RwDir,
                    "S7Plus channel metadata changed before configuration: " + item.Leaf.Path);
                Marshal.WriteInt32(type, item.Leaf.DataType);
                Marshal.WriteInt32(direction, item.Direction);
                Require(Marshal.ReadInt32(type) == item.Leaf.DataType && Marshal.ReadInt32(direction) == item.Direction,
                    "S7Plus channel metadata did not read back after configuration: " + item.Leaf.Path);
            }

            private static bool S7PlusCompileClean(Dictionary<string, object> receipt) {
                object errors;
                object verified;
                return Object.Equals(receipt["ok"], true) &&
                    receipt.TryGetValue("native_compile_verified", out verified) && Object.Equals(verified, true) &&
                    receipt.TryGetValue("errors", out errors) &&
                    Object.Equals(errors, 0);
            }

            private static Dictionary<string, ChannelRecord> IndexS7PlusChannels(List<ChannelRecord> rows) {
                var index = new Dictionary<string, ChannelRecord>(StringComparer.Ordinal);
                foreach (var row in rows) {
                    Require(!String.IsNullOrEmpty(row.TagName) && !index.ContainsKey(row.TagName),
                        "S7Plus channel directory has an ambiguous key: " + row.TagName);
                    index.Add(row.TagName, row);
                }
                return index;
            }
        }
    }
}
