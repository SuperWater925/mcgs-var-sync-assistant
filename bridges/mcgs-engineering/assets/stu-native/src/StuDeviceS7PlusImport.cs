using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;

namespace McgsInternalBridge {
    public static partial class EngineEntry {
        private const string S7PlusPlanAction = "device-s7plus-plan";
        private const string S7PlusImportAction = "device-s7plus-import";
        private const string S7PlusWrapperRtti = ".?AV?$interface_wraper@VSiemensS7PlusDeviceCtrl@SiemensS7Plus@@@@";
        private const string S7PlusControllerRtti = ".?AVSiemensS7PlusDeviceCtrl@SiemensS7Plus@@";

        private sealed partial class StuDocument {
            private sealed class S7PlusRequest {
                internal string ProjectFile, CacheFile, CacheOut, Cpu, VarPrefix;
                internal DeviceSelector Target;
                internal bool EmptySelection, AllowDirty, Reuse, Compile;
                internal StatusSlots Status = new StatusSlots();
                internal Dictionary<string, string> Aliases = new Dictionary<string, string>(StuNameComparer.Instance);
                internal bool All, IncludeUdts, SkipExisting, CreateVariables, Bind, Save;
                internal int Batch;
                internal readonly List<string> Prefixes = new List<string>();
                internal readonly Dictionary<string, string> Tags = new Dictionary<string, string>(StuNameComparer.Instance);
                internal readonly Dictionary<string, int> Directions = new Dictionary<string, int>(StuNameComparer.Instance);
            }

            private sealed class S7PlusPlan {
                internal int TagsCount, BlocksCount, UdtsSkipped, EmptySkipped, Preserved, Retained, Add, Create;
                internal readonly List<object> Conflicts = new List<object>(), Unsupported = new List<object>();
                internal readonly List<S7PlusItem> Items = new List<S7PlusItem>();
                internal readonly List<object> Warnings = new List<object>();
                internal bool CanApply { get { return Conflicts.Count == 0 && Unsupported.Count == 0; } }
            }

            private sealed class S7PlusItem {
                internal StuS7PlusNative.Channel Leaf;
                internal string Variable;
                internal ChannelRecord Previous;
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
                    var devices = EnumerateDevices(document, true);
                    var target = FindS7PlusDevice(devices, request.Target);
                    request.Status = StatusSlots.Collect(devices);
                    WriteDeviceIdentity(result, target);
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
                    var variables = BuildVariableLookup(dataManager, request.Status);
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
                            Dictionary<string, string> savedRoots = null;
                            string persistedKey = null;
                            if (!request.EmptySelection) {
                                try {
                                    persistedKey = ReadS7PlusLiveProjectKey(target, roles, out savedRoots);
                                } catch (InvalidOperationException error) {
                                    if (write) throw;
                                    result["apply_unavailable_reason"] = error.Message;
                                } catch (InvalidDataException error) {
                                    if (write) throw;
                                    result["apply_unavailable_reason"] = error.Message;
                                }
                            }
                            result["persisted_project_key"] = persistedKey;
                            var detached = StuS7PlusNative.Build(roles, cache, source.StageDirectory, 0,
                                request.Aliases, request.Cpu, savedRoots, !request.EmptySelection);
                            request.Aliases = detached.RootAliases;
                            result["aglink_loaded"] = true;
                            result["aglink_status"] = 0;
                            Require(detached.InnerBytes != null && detached.InnerBytes.Length > 0 &&
                                detached.Channels != null, "S7Plus native tree could not be decoded.");
                            result["native_parser_records"] = detached.NativeParserRecords;
                            if (request.CacheOut != null) {
                                S7PlusSource.SaveNew(request.CacheOut, cache);
                                result["cache_out"] = request.CacheOut;
                                result["cache_out_sha256"] = result["cache_sha256"];
                            }
                            result["operation_phase"] = "build_channel_plan";
                            var plan = BuildS7PlusPlan(request, detached.Channels, target.Channels, variables);
                            WriteS7PlusPlan(result, plan, detached);
                            bool projection = !plan.CanApply;
                            if (projection) {
                                result["status"] = "plan_conflicts";
                                result["apply_unavailable_reason"] = "The S7Plus plan has conflicts or unsupported channel types.";
                                if (write) {
                                    result["ok"] = false;
                                    result["error"] = result["apply_unavailable_reason"];
                                }
                                if (write || !CanProjectS7PlusReplacement(request, plan, persistedKey)) return;
                            }
                            string projectKey = SelectS7PlusProjectKey(request, plan, persistedKey);
                            result["live_project_key"] = projectKey;
                            if (plan.Items.Count == 0) {
                                CompleteEmptyS7Plus(result, target.Channels, write);
                                return;
                            }

                            result["operation_phase"] = "prepare_publication";
                            S7PlusPublishLease lease;
                            try {
                                // A detached catalog is useful even if the live owner cannot be attested.
                                Require(persistedKey != null, Convert.ToString(GetS7PlusOption(result, "apply_unavailable_reason")));
                                Require(!String.IsNullOrEmpty(projectKey),
                                    "Select one S7Plus PLC to initialize the device project key.");
                                lease = PrepareS7PlusPublication(target, roles, detached.InnerBytes, cache,
                                    Path.Combine(runtimeRoot, "s7plus-publish"), result, persistedKey, projectKey);
                            } catch (InvalidOperationException error) {
                                if (write) throw;
                                if (!projection) result["status"] = "planned";
                                result["apply_unavailable_reason"] = error.Message;
                                result["operation_phase"] = projection ? "build_channel_plan" : "complete";
                                return;
                            }
                            if (projection) {
                                // Never publish a conflicting plan. Attest the live owner, ABI and
                                // detached preparation before a caller can retire any old edges.
                                using (lease) {
                                    VerifyFeature(Abi, S7PlusImportAction);
                                    S7PlusCheckWriteRoles(target, deviceManager, document, dataManager, true, false);
                                    context.RequireProject();
                                }
                                result["operation_phase"] = "build_channel_plan";
                                result["replacement_apply_available"] =
                                    Object.Equals(GetS7PlusOption(result, "publish_detached_released"), true)
                                    && !result.ContainsKey("publish_cache_release_error")
                                    && !result.ContainsKey("publish_detached_release_error");
                                return;
                            }
                            using (lease) {
                                result["apply_available"] = true;
                                if (!write) {
                                    result["status"] = "planned";
                                    result["operation_phase"] = "complete";
                                    return;
                                }
                                S7PlusCheckWriteRoles(target, deviceManager, document, dataManager, request.Save, request.AllowDirty);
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
                } catch (InvalidDataException error) {
                    FailS7PlusAction(result, error);
                } catch (OverflowException error) {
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

            internal static bool MatchesS7PlusDriver(string path) {
                return !String.IsNullOrEmpty(path) &&
                    Regex.IsMatch(Path.GetFileName(path), @"s7[ _.-]*(?:plus|\+).*\.ui\z",
                        RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
            }

            private static DeviceRecord FindS7PlusDevice(IEnumerable<DeviceRecord> devices, DeviceSelector selector) {
                DeviceRecord target = null;
                foreach (var row in devices) {
                    if (!row.IsTagDevice || !MatchesS7PlusDriver(row.UiPath) || !selector.Matches(row)) continue;
                    Require(target == null, "Multiple S7Plus devices match. Specify a unique parent/device path.");
                    target = row;
                }
                Require(target != null && target.HelperPointer != IntPtr.Zero &&
                    target.DataTagPointer != IntPtr.Zero, "S7Plus CDeviceDllTag device is unavailable: " + selector.Device);
                Require(target.WrapperPointer != IntPtr.Zero && target.UiModuleHandle != IntPtr.Zero,
                    "S7Plus driver must already be loaded by the current Stu device.");
                return target;
            }

            private static bool CanProjectS7PlusReplacement(S7PlusRequest request, S7PlusPlan plan, string persistedKey) {
                if (plan.Items.Count == 0 || plan.Unsupported.Count != 0 || plan.Conflicts.Count == 0) return false;
                foreach (object problem in plan.Conflicts) {
                    var row = problem as Dictionary<string, object>;
                    string reason = row == null ? null : GetS7PlusOption(row, "reason") as string;
                    if (reason != "new_tree_would_orphan_channel" && reason != "existing_channel_type_mismatch") return false;
                }
                string owner = S7PlusTypeTree.SelectKey(request.Aliases.Keys, persistedKey);
                if (owner == null || owner != SelectS7PlusProjectKey(request, plan, persistedKey)) return false;
                foreach (var item in plan.Items) if (item.Leaf.ProjectKey != owner) return false;
                return true;
            }

            private static string SelectS7PlusProjectKey(S7PlusRequest options, S7PlusPlan plan, string existing) {
                string cpu = S7PlusTypeTree.SelectKey(options.Aliases.Keys, options.Cpu);
                if (cpu != null) return cpu;
                string prior = S7PlusTypeTree.SelectKey(options.Aliases.Keys, existing);
                var roots = new HashSet<string>(StuNameComparer.Instance);
                foreach (var item in plan.Items) roots.Add(item.Leaf.ProjectKey);
                if (roots.Count == 1) foreach (string key in roots) return key;
                if (prior != null) return prior;
                if (options.Aliases.Count == 1) foreach (string key in options.Aliases.Keys) return key;
                return null;
            }

            private static void CompleteEmptyS7Plus(Dictionary<string, object> result, List<ChannelRecord> current, bool write) {
                result["selected_count"] = 0;
                result["operation_phase"] = "complete";
                result["apply_available"] = true;
                result["read_only"] = true;
                result["status"] = write ? "no_changes" : "planned";
                result["channels_after_count"] = current.Count;
                result["write_attempted"] = result["tree_published"] = result["saved"] = false;
                result["bound_channels_after_count"] = current.FindAll(c => !String.IsNullOrEmpty(c.VarName)).Count;
                result["no_changes"] = true;
            }

            private static S7PlusRequest ReadS7PlusRequest(object raw, bool write) {
                var options = raw == null ? new Dictionary<string, object>() : StuNativeProfile.Map(raw);
                var request = new S7PlusRequest {
                    Target = DeviceSelector.Read(options),
                    Cpu = S7PlusText(options, "cpu", 32767, false),
                    VarPrefix = Object.Equals(GetS7PlusOption(options, "var_prefix"), "") ? "" : S7PlusText(options, "var_prefix", 32767, false),
                    AllowDirty = ReadBoolOption(options, "allow_dirty", false),
                    Reuse = ReadBoolOption(options, "reuse_existing_obj", false),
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
                request.Compile = ReadBoolOption(options, "compile", request.Save);
                if (options.ContainsKey("root_aliases"))
                    foreach (var pair in StuNativeProfile.Map(options["root_aliases"])) {
                        var alias = pair.Value as string;
                        Require(!String.IsNullOrWhiteSpace(pair.Key) && !String.IsNullOrWhiteSpace(alias) &&
                            !request.Aliases.ContainsKey(pair.Key), "Invalid or duplicate S7Plus root mapping.");
                        request.Aliases.Add(pair.Key, alias);
                    }
                Require(request.Batch > 0, "S7Plus batch_size must be positive.");
                Require(request.ProjectFile == null || request.CacheFile == null, "Choose project_file or cache_file.");
                bool hasSource = request.ProjectFile != null || request.CacheFile != null;
                Require(hasSource || (!write && request.CacheOut == null && !options.ContainsKey("tags") &&
                    !options.ContainsKey("path_prefixes")), "S7Plus selection, import and cache_out require a symbol source.");
                if (request.ProjectFile != null)
                    Require(S7PlusSource.IsProjectFile(request.ProjectFile) && File.Exists(request.ProjectFile),
                        "project_file must be an existing TIA project, archive or local session.");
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
                    var seen = new HashSet<string>(StuNameComparer.Instance);
                    foreach (object rawPrefix in S7PlusList(options["path_prefixes"], "path_prefixes")) {
                        var prefix = rawPrefix as string;
                        Require(!String.IsNullOrWhiteSpace(prefix) && prefix.Length <= 32767 &&
                            prefix.IndexOfAny(new[] { '\0', '\r', '\n' }) < 0, "S7Plus prefix is invalid.");
                        prefix = prefix.TrimEnd('.');
                        Require(prefix.Length > 0, "Empty S7Plus prefix.");
                        if (seen.Add(prefix)) request.Prefixes.Add(prefix);
                    }
                }
                if (options.ContainsKey("tags")) {
                    foreach (object rawTag in S7PlusList(options["tags"], "tags")) {
                        var tag = StuNativeProfile.Map(rawTag);
                        string path = S7PlusText(tag, "tag", 32767, true);
                        string variable = S7PlusText(tag, "var_name", 256, false);
                        Require(variable == null || (request.Bind && ValidStuName(variable)), "Invalid S7Plus user binding.");
                        Require(!request.Tags.ContainsKey(path), "Repeated S7Plus tag selector: " + path);
                        request.Tags.Add(path, variable);
                        object direction;
                        if (tag.TryGetValue("rw_dir", out direction)) {
                            Require(direction is int && (int)direction >= 0 && (int)direction <= 2,
                                "S7Plus rw_dir must be 0 (read), 1 (write) or 2 (read/write).");
                            request.Directions.Add(path, (int)direction);
                        }
                    }
                }
                request.EmptySelection = options.ContainsKey("tags") && request.Tags.Count == 0 && request.Prefixes.Count == 0;
                Require(!hasSource || request.All || request.EmptySelection || request.Prefixes.Count != 0 || request.Tags.Count != 0,
                    "import_all=false requires path_prefixes or tags.");
                return request;
            }

            private static object GetS7PlusOption(Dictionary<string, object> options, string key) {
                object value;
                return options.TryGetValue(key, out value) ? value : null;
            }

            private static IList S7PlusList(object raw, string field) {
                var list = raw as IList;
                Require(list != null, "S7Plus " + field + " must be an array.");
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
                    path.StartsWith(prefix, StringComparison.OrdinalIgnoreCase);
            }

            private static readonly HashSet<string> S7PlusKeywords = new HashSet<string>((
                "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor " +
                "select case endselect sub endsub function endfunction return mod dim const break continue end"
                ).Split(' '), StringComparer.OrdinalIgnoreCase);

            private static string S7PlusSanitizeAlias(string value) {
                var text = new StringBuilder(value.Length + 1);
                for (int i = 0; i < value.Length; i++) {
                    var category = CharUnicodeInfo.GetUnicodeCategory(value, i);
                    bool letter = category == UnicodeCategory.UppercaseLetter || category == UnicodeCategory.LowercaseLetter ||
                        category == UnicodeCategory.TitlecaseLetter || category == UnicodeCategory.ModifierLetter ||
                        category == UnicodeCategory.OtherLetter || category == UnicodeCategory.LetterNumber;
                    bool digit = category == UnicodeCategory.DecimalDigitNumber || category == UnicodeCategory.OtherNumber;
                    bool pair = Char.IsHighSurrogate(value[i]) && i + 1 < value.Length && Char.IsLowSurrogate(value[i + 1]);
                    if (text.Length == 0 && digit) text.Append("PLC_");
                    if (letter || digit) {
                        text.Append(value[i]);
                        if (pair) text.Append(value[i + 1]);
                    } else text.Append('_');
                    if (pair) i++;
                }
                string stem = text.ToString();
                if (stem.Trim('_').Length == 0) return "PLC_Tag";
                return S7PlusKeywords.Contains(stem) ? "PLC_" + stem : stem;
            }

            private static string S7PlusGeneratedAlias(S7PlusRequest options, StuS7PlusNative.Channel leaf,
                Dictionary<string, VariableRecord> occupied, HashSet<string> reserved) {
                string stem = S7PlusSanitizeAlias(options.VarPrefix + (String.IsNullOrEmpty(leaf.Alias) ? leaf.Path : leaf.Alias));
                if (ValidStuName(stem) && !options.Status.Protects(stem) &&
                    (options.Reuse || !occupied.ContainsKey(stem)) && !reserved.Contains(stem)) return stem;
                for (int attempt = 0; ; attempt++) {
                    string suffix = "_" + S7PlusSource.Sha256(Encoding.UTF8.GetBytes(leaf.Path + "\0" +
                        attempt.ToString(CultureInfo.InvariantCulture))).Substring(0, 10);
                    int length = Math.Min(stem.Length, 256 - suffix.Length);
                    if (Char.IsHighSurrogate(stem[length - 1])) length--;
                    string candidate = stem.Substring(0, length) + suffix;
                    if (!occupied.ContainsKey(candidate) && !reserved.Contains(candidate) && !options.Status.Protects(candidate))
                        return candidate;
                }
            }

            private static bool S7PlusAccess(int native, int requested) {
                return requested >= 0 && requested <= 2 && (native == requested || native == 2);
            }

            private static S7PlusPlan BuildS7PlusPlan(S7PlusRequest options, IList<StuS7PlusNative.Channel> leaves,
                List<ChannelRecord> current, Dictionary<string, VariableRecord> variableRecords) {
                var plan = new S7PlusPlan();
                plan.Retained = current.Count;
                if (options.EmptySelection) return plan;
                var comparer = StuNameComparer.Instance;
                var all = new Dictionary<string, StuS7PlusNative.Channel>(comparer);
                var existing = IndexS7PlusChannels(current);
                options.Status.Add(current);
                var occupied = new Dictionary<string, VariableRecord>(comparer);
                foreach (var variable in variableRecords.Values) {
                    VariableRecord duplicate;
                    if (occupied.TryGetValue(variable.Name, out duplicate)) duplicate.Ambiguous = true;
                    else occupied.Add(variable.Name, variable);
                }
                var reserved = new HashSet<string>(comparer);
                foreach (var alias in options.Tags.Values) if (alias != null) reserved.Add(alias);
                var matched = new HashSet<string>(comparer);
                string selected = S7PlusTypeTree.SelectKey(options.Aliases.Keys, options.Cpu);
                Require(String.IsNullOrEmpty(options.Cpu) || selected != null, "Selected PLC is absent.");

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
                    string root = leaf.ProjectKey;
                    Require(!String.IsNullOrEmpty(root) && options.Aliases.ContainsKey(root) &&
                        leaf.Path.StartsWith(options.Aliases[root] + ".", StringComparison.Ordinal),
                        "Missing or inconsistent S7Plus tree owner: " + leaf.Path);
                    if (selected != null && !comparer.Equals(root, selected)) continue;
                    string section = leaf.Path.Substring(options.Aliases[root].Length + 1);
                    if (S7PlusBelow(section, "Tags")) plan.TagsCount++;
                    if (S7PlusBelow(section, "Blocks")) plan.BlocksCount++;
                    if (S7PlusBelow(section, "UDTs") && !options.IncludeUdts) {
                        plan.UdtsSkipped++;
                        continue;
                    }
                    string requestedVar;
                    bool named = options.Tags.TryGetValue(leaf.Path, out requestedVar);
                    if (!named && !S7PlusPrefixSelected(options.Prefixes, leaf.Path) &&
                        !(options.All && options.Prefixes.Count == 0 && options.Tags.Count == 0)) continue;
                    matched.Add(leaf.Path);
                    if (leaf.NativeType < 1 || leaf.NativeType > 3 || leaf.DataType < 0 || !S7PlusAccess(leaf.RwDir, leaf.RwDir)) {
                        (named ? plan.Unsupported : plan.Warnings).Add(new Dictionary<string, object> {
                            {"tag", leaf.Path}, {"project_key", root}, {"var_name", leaf.Alias}, {"reason", "unsupported_native_type"},
                            {"native_type", leaf.NativeType}, {"data_type", leaf.DataType}, {"rw_dir", leaf.RwDir}
                        });
                        continue;
                    }
                    ChannelRecord previous;
                    existing.TryGetValue(leaf.Path, out previous);
                    PlanS7PlusChannel(options, plan, occupied, reserved, leaf, previous, requestedVar);
                }
                foreach (string path in options.Tags.Keys) {
                    if (!all.ContainsKey(path)) plan.Conflicts.Add(S7PlusProblem(path, null, "tag_not_found"));
                    else if (!matched.Contains(path))
                        plan.Conflicts.Add(S7PlusProblem(path, null, "tag_excluded"));
                }
                if (plan.Items.Count == 0) return plan;
                foreach (var row in existing.Values) {
                    StuS7PlusNative.Channel leaf;
                    if (!all.TryGetValue(row.TagName, out leaf))
                        plan.Conflicts.Add(S7PlusProblem(row.TagName, row.VarName, "new_tree_would_orphan_channel"));
                    else if (!CanCompleteS7PlusPlaceholder(options, row, leaf) &&
                        (row.VarType != leaf.NativeType || row.DataType != leaf.DataType ||
                         !S7PlusAccess(leaf.RwDir, row.RwDir)))
                        plan.Conflicts.Add(S7PlusProblem(row.TagName, row.VarName, "existing_channel_type_mismatch"));
                }
                return plan;
            }

            private static bool S7PlusPrefixSelected(List<string> prefixes, string path) {
                foreach (var prefix in prefixes)
                    if (String.Equals(path, prefix, StringComparison.OrdinalIgnoreCase) || S7PlusBelow(path, prefix)) return true;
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
                Dictionary<string, VariableRecord> occupied, HashSet<string> reserved,
                StuS7PlusNative.Channel leaf, ChannelRecord previous, string explicitName) {
                string old = previous == null ? String.Empty : previous.VarName ?? String.Empty;
                bool completePlaceholder = CanCompleteS7PlusPlaceholder(options, previous, leaf);
                bool preserveDirection = previous != null && !completePlaceholder;
                int direction = preserveDirection ? previous.RwDir : leaf.RwDir;
                int requested;
                if (options.Directions.TryGetValue(leaf.Path, out requested)) {
                    if (!S7PlusAccess(leaf.RwDir, requested) ||
                        (preserveDirection && requested != direction &&
                         (options.SkipExisting || (old.Length != 0 && options.Status.Protects(old, previous.ObjId))))) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, old, "requested_direction_would_change_existing_or_exceed_native"));
                        return;
                    }
                    direction = requested;
                }
                var item = new S7PlusItem { Leaf = leaf, Existing = previous != null, Variable = old,
                    Previous = previous, Direction = direction, CompletePlaceholder = completePlaceholder };
                if (item.Existing && options.SkipExisting) {
                    if (explicitName != null && !StuNameComparer.Instance.Equals(explicitName, old))
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, explicitName, "skip_existing_preserves_binding"));
                    if (old.Length != 0) plan.Preserved++;
                } else if (options.Bind) {
                    string name = explicitName ?? (old.Length > 0 ? old :
                        S7PlusGeneratedAlias(options, leaf, occupied, reserved));
                    if (!ValidStuName(name) || options.Status.Protects(name) ||
                        (old.Length > 0 && options.Status.Protects(old, previous.ObjId))) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "invalid_or_protected_alias"));
                        return;
                    }
                    VariableRecord variable;
                    if (occupied.TryGetValue(name, out variable)) {
                        if (variable.IsSystem || variable.Ambiguous || options.Status.Protects(variable.Name, variable.Id)) {
                            plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "protected_or_ambiguous_variable"));
                            return;
                        }
                        if (variable.Kind != leaf.NativeType) {
                            plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "existing_variable_type_mismatch"));
                            return;
                        }
                        name = variable.Name;
                    } else if (!options.CreateVariables) {
                        plan.Conflicts.Add(S7PlusProblem(leaf.Path, name, "binding_variable_missing"));
                        return;
                    } else {
                        item.Create = true;
                        plan.Create++;
                        // Insert the future owner now. Later rows (including later batches)
                        // share its canonical spelling and native kind without recreating it.
                        occupied.Add(name, new VariableRecord(IntPtr.Zero, -1) { Name = name, Id = -1, Kind = leaf.NativeType });
                    }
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
                result["warnings"] = plan.Warnings;
                var rows = new List<object>(plan.Items.Count);
                var keys = new List<string>();
                var seenKeys = new HashSet<string>(StringComparer.Ordinal);
                foreach (var item in plan.Items) {
                    if (seenKeys.Add(item.Leaf.ProjectKey)) keys.Add(item.Leaf.ProjectKey);
                    rows.Add(new Dictionary<string, object> {
                        {"project_key", item.Leaf.ProjectKey}, {"native_rw_dir", item.Leaf.RwDir},
                        {"tag", item.Leaf.Path}, {"var_name", item.Variable}, {"native_type", item.Leaf.NativeType},
                        {"data_type", item.Leaf.DataType}, {"rw_dir", item.Direction},
                        {"existing_channel", item.Existing}, {"create_variable", item.Create}
                    });
                }
                result["selected_project_keys"] = keys;
                result["channels"] = rows;
            }

            private void S7PlusCheckWriteRoles(DeviceRecord target, IntPtr manager, IntPtr document,
                IntPtr data, bool save, bool allowDirty) {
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
                if (allowDirty) return;
                Abi.CheckSlot(context.Root, "root", 26, "lifecycle_root_is_modified");
                Abi.CheckSlot(document, "lifecycle_device_document", 26, "lifecycle_root_is_modified");
                var isModified = Abi.Bind<LifecycleIsModified>("lifecycle_root_is_modified");
                Require(isModified(context.Root) == 0 && isModified(document) == 0 && DataDirty(data) == 0,
                    "save=true requires clean initial documents. Save separately after reviewing the F4 result.");
            }

            private void S7PlusExecute(S7PlusPublishLease lease, DeviceRecord target, IntPtr deviceManager,
                IntPtr dataManager, S7PlusRequest options, S7PlusPlan plan,
                Dictionary<string, VariableRecord> variables, Dictionary<string, object> result) {
                Dictionary<string, int> baseline = null;
                if (options.Compile) {
                    result["operation_phase"] = "check_before_import";
                    VerifyFeature(Abi, "compile");
                    var check = new Dictionary<string, object> { {"ok", true} };
                    CompileProject(context, check);
                    result["compile_before"] = check;
                    baseline = S7PlusCompileErrors(check);
                }
                result["operation_phase"] = "publish_tree";
                lease.Publish();
                // From this point new channels may reference the new tree. Retire the old
                // tree only through the lease; never restore it after partial channel writes.
                lease.Commit();
                result["tree_published"] = true;
                IntPtr service = IntPtr.Add(dataManager, Abi.Offset("data_manager_service"));
                var creator = Abi.Bind<CreateNativeVariable>("data_create_variable");
                var comment = Abi.Bind<SetVariableText>("set_data_comment");
                for (int start = 0; start < plan.Items.Count; ) {
                    result["batch_index"] = start / options.Batch;
                    int end = start + Math.Min(options.Batch, plan.Items.Count - start);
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
                    start = end;
                }

                result["operation_phase"] = "mark_dirty_and_refresh";
                var modifiable = IntPtr.Add(deviceManager, Abi.Offset("device_manager_modifiable"));
                Abi.Bind<SetByteFlag>("device_helper_set_modified")(target.HelperPointer, 1);
                Abi.Bind<SetByteFlag>("dev_obj_set_modified")(target.Pointer, 1);
                Abi.Bind<SetDeviceModifiableFlag>("device_set_modified")(modifiable, 1);
                if (target.DocPointer != IntPtr.Zero)
                    Abi.Bind<RefreshDeviceView>("dev_obj_refresh_view")(target.Pointer);

                result["operation_phase"] = "verify_channels";
                var finalRows = ReadDeviceChannels(target.DataTagPointer, true);
                var final = IndexS7PlusChannels(finalRows);
                var finalVariables = BuildVariableLookup(dataManager);
                var samples = new List<object>();
                foreach (var item in plan.Items) {
                    ChannelRecord record;
                    Require(final.TryGetValue(item.Leaf.Path, out record) && S7PlusCompatible(record, item.Leaf, item.Direction) &&
                        (item.Previous == null || item.Previous.ChIndex == record.ChIndex) &&
                        StuNameComparer.Instance.Equals(item.Variable ?? String.Empty, record.VarName ?? String.Empty),
                        "S7Plus final channel or binding differs: " + item.Leaf.Path);
                    if (!String.IsNullOrEmpty(item.Variable)) {
                        VariableRecord boundVariable;
                        Require(finalVariables.TryGetValue(item.Variable, out boundVariable) &&
                            !boundVariable.Ambiguous && boundVariable.Kind == item.Leaf.NativeType &&
                            (record.ObjId == 0 || record.ObjId == boundVariable.Id),
                            "S7Plus final binding variable is absent or has the wrong kind: " + item.Variable);
                    }
                    if (samples.Count < 32) samples.Add(record.Value());
                }
                VerifyS7PlusPreserved(target.Channels, finalRows, plan);
                int bound = 0;
                foreach (var record in finalRows)
                    if (!String.IsNullOrEmpty(record.VarName)) bound++;
                result["channels_after_count"] = finalRows.Count;
                result["bound_channels_after_count"] = bound;
                result["sample_readback"] = samples;
                result["bindings_verified"] = true;

                if (options.Compile) {
                    result["operation_phase"] = "check_after_import";
                    var compiled = new Dictionary<string, object> { {"ok", true} };
                    CompileProject(context, compiled);
                    result["compile"] = compiled;
                    Require(NoNewS7PlusErrors(baseline, S7PlusCompileErrors(compiled)),
                        "S7Plus channels are in memory. The project check found new errors.");
                    result["new_compile_errors"] = 0;
                }
                if (options.Save) {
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
                bool selectedExisting = item.Previous != null && actual.ChIndex == item.Previous.ChIndex &&
                    actual.VarType == item.Leaf.NativeType && actual.DataType == item.Leaf.DataType &&
                    actual.RwDir == item.Previous.RwDir;
                Require(selectedExisting || ((!item.Existing || item.CompletePlaceholder) &&
                    (IsS7PlusHostPlaceholder(actual, item.Leaf) || S7PlusCompatible(actual, item.Leaf, item.Leaf.RwDir))),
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

            private static Dictionary<string, int> S7PlusCompileErrors(Dictionary<string, object> receipt) {
                var errors = new Dictionary<string, int>(StringComparer.Ordinal);
                object value;
                Require(receipt.TryGetValue("ok", out value) && Object.Equals(value, true) &&
                    receipt.TryGetValue("errors", out value) && value is int && (int)value >= 0,
                    "Incomplete S7Plus project check.");
                int expected = (int)value;
                if (expected == 0) {
                    Require(receipt.TryGetValue("native_compile_verified", out value) && Object.Equals(value, true),
                        "Unverified S7Plus project check.");
                    return errors;
                }
                Require(receipt.TryGetValue("native_compile_executed", out value) && Object.Equals(value, true) &&
                    receipt.TryGetValue("diagnostics", out value) && value is IList,
                    "Missing S7Plus project diagnostics.");
                int count = 0;
                foreach (var item in (IList)value) {
                    var row = StuNativeProfile.Map(item);
                    string severity = Convert.ToString(GetS7PlusOption(row, "severity")).Trim().ToLowerInvariant();
                    if (severity == "info" || severity == "warning" || severity == "提示" || severity == "信息" || severity == "警告")
                        continue;
                    var key = new StringBuilder();
                    foreach (string field in new[] { "object", "message", "line_text", "severity", "marker" }) {
                        string text = Convert.ToString(GetS7PlusOption(row, field));
                        key.Append(text.Length).Append(':').Append(text);
                    }
                    string signature = key.ToString();
                    int prior;
                    errors.TryGetValue(signature, out prior);
                    errors[signature] = prior + 1;
                    count++;
                }
                Require(count == expected, "The S7Plus project error list is incomplete.");
                return errors;
            }

            private static bool NoNewS7PlusErrors(Dictionary<string, int> before, Dictionary<string, int> after) {
                foreach (var pair in after) {
                    int prior;
                    if (!before.TryGetValue(pair.Key, out prior) || prior < pair.Value) return false;
                }
                return true;
            }

            private static void VerifyS7PlusPreserved(List<ChannelRecord> before, List<ChannelRecord> after, S7PlusPlan plan) {
                Require(after.Count == before.Count + plan.Add, "S7Plus channel count differs after write.");
                var byId = new Dictionary<int, ChannelRecord>();
                foreach (var record in after) {
                    Require(!byId.ContainsKey(record.ChIndex), "Duplicate S7Plus channel index after write.");
                    byId.Add(record.ChIndex, record);
                }
                var intended = new HashSet<string>(StuNameComparer.Instance);
                foreach (var item in plan.Items) intended.Add(item.Leaf.Path);
                foreach (var row in before) {
                    if (row.ChIndex != -2 && intended.Contains(row.TagName)) continue;
                    ChannelRecord current;
                    Require(byId.TryGetValue(row.ChIndex, out current) && current.TagName == row.TagName &&
                        current.VarName == row.VarName && current.VarType == row.VarType && current.ObjId == row.ObjId &&
                        current.DataType == row.DataType && current.RwDir == row.RwDir &&
                        current.Comment == row.Comment && current.ExtraName == row.ExtraName,
                        "An unselected S7Plus channel or status slot changed: " + row.TagName);
                }
            }

            private static Dictionary<string, ChannelRecord> IndexS7PlusChannels(List<ChannelRecord> rows) {
                var index = new Dictionary<string, ChannelRecord>(StuNameComparer.Instance);
                var ids = new HashSet<int>();
                foreach (var row in rows) {
                    Require((row.ChIndex == -2 || row.ChIndex >= 0) && ids.Add(row.ChIndex),
                        "Invalid or duplicate S7Plus channel index.");
                    if (row.ChIndex == -2) continue;
                    Require(!String.IsNullOrEmpty(row.TagName) && !index.ContainsKey(row.TagName),
                        "S7Plus channel directory has an ambiguous key: " + row.TagName);
                    index.Add(row.TagName, row);
                }
                return index;
            }
        }
    }
}
