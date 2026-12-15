using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Text;
using Row = System.Collections.Generic.Dictionary<string, object>;

namespace McgsInternalBridge {
    internal static partial class NativeUsableDeviceBatch {
        internal sealed class S7Options {
            internal string Device, Project, Cache, Output, Uid;
            internal readonly List<string> PathNames = new List<string>();
            internal readonly HashSet<string> Prefixes = new HashSet<string>(StringComparer.Ordinal);
            internal readonly Dictionary<string, string> Tags = new Dictionary<string, string>(StringComparer.Ordinal);
            internal readonly Dictionary<string, int> Directions = new Dictionary<string, int>(StringComparer.Ordinal);
            internal bool All, Udts, Skip, Create, Bind;
            internal int Batch;
            internal bool HasSource { get { return Project != null || Cache != null; } }

            static string Text(object raw, int limit) {
                string text = raw as string;
                if (String.IsNullOrWhiteSpace(text) || text.Length > limit || text.IndexOfAny(new[]{'\0','\r','\n'}) >= 0)
                    throw new ArgumentException("Invalid S7Plus string or length.");
                new UnicodeEncoding(false, false, true).GetByteCount(text);
                return text;
            }

            static bool Flag(Row row, string key, bool fallback) {
                object raw;
                if (!row.TryGetValue(key, out raw)) return fallback;
                if (!(raw is bool)) throw new ArgumentException(key + " must be a Boolean.");
                return (bool)raw;
            }

            static IList List(object raw) {
                var list = raw as IList;
                if (list == null || list.Count < 1 || list.Count > 65536)
                    throw new ArgumentException("Expected an array of 1..65536 items.");
                return list;
            }

            static string FilePath(Row row, string key) {
                if (!row.ContainsKey(key)) return null;
                string path = Text(row[key], 32767);
                if (!Path.IsPathRooted(path)) throw new ArgumentException("Absolute path required: " + key);
                path = Path.GetFullPath(path);
                if (key == "project_file" ? !ProS7Source.IsProjectFile(path) :
                    !String.Equals(Path.GetExtension(path), ".aglink", StringComparison.OrdinalIgnoreCase))
                    throw new ArgumentException("Invalid extension: " + key);
                if (key == "cache_out") {
                    if (File.Exists(path) || Directory.Exists(path) || !Directory.Exists(Path.GetDirectoryName(path)))
                        throw new IOException("cache_out must be a new file in an existing directory.");
                } else if (!File.Exists(path)) throw new FileNotFoundException(key, path);
                return path;
            }

            internal S7Options(Row action, bool write) {
                var input = new Row(Map(action["target"]));
                if (input.ContainsKey("module_id") && !Object.Equals(input["module_id"], 1))
                    throw new ArgumentException("S7Plus needs device module 1.");
                if (input.ContainsKey("path") != input.ContainsKey("uid"))
                    throw new ArgumentException("Specify both device path and UID.");
                if (input.ContainsKey("path")) {
                    foreach (object item in List(input["path"])) PathNames.Add(Text(item, 256));
                    Uid = Text(input["uid"], 32767);
                    if (PathNames.Count == 0) throw new ArgumentException("Empty device path.");
                }
                input.Remove("module_id");
                input.Remove("path");
                input.Remove("uid");
                if (action.ContainsKey("after")) {
                    foreach (var entry in Map(action["after"])) {
                        if (input.ContainsKey(entry.Key) && !(entry.Key == "device" && Object.Equals(input["device"], entry.Value)))
                            throw new ArgumentException("Inconsistent S7Plus option " + entry.Key);
                        input[entry.Key] = entry.Value;
                    }
                }
                foreach (string key in input.Keys) {
                    switch (key) {
                        case "device": case "project_file": case "cache_file": case "cache_out":
                        case "import_all": case "include_udts": case "skip_existing_channels":
                        case "auto_create_variables": case "bind_variables": case "tags": case "path_prefixes": break;
                        case "batch_size": case "save":
                            if (!write) throw new ArgumentException("Write-only option " + key);
                            break;
                        default: throw new ArgumentException("Unknown S7Plus option " + key);
                    }
                }
                Device = input.ContainsKey("device") ? Text(input["device"], 256) : "设备0";
                if (Uid != null && PathNames[PathNames.Count - 1] != Device)
                    throw new ArgumentException("Target path differs from device.");
                All = Flag(input,"import_all",true);
                Udts = Flag(input,"include_udts",false);
                Skip = Flag(input,"skip_existing_channels",true);
                Create = Flag(input,"auto_create_variables",true);
                Bind = Flag(input,"bind_variables",true);
                if (Flag(input,"save",false))
                    throw new ArgumentException("Pro requires separate persistence and Root85 actions. Use save=false.");
                Batch = input.ContainsKey("batch_size") && input["batch_size"] is int ? (int)input["batch_size"] : 2000;
                if (Batch < 1 || Batch > 4500 || (input.ContainsKey("batch_size") && !(input["batch_size"] is int)))
                    throw new ArgumentException("Expected integer batch_size in 1..4500.");
                Project = FilePath(input,"project_file");
                Cache = FilePath(input,"cache_file");
                Output = FilePath(input,"cache_out");
                if (Project != null && Cache != null) throw new ArgumentException("Choose one symbol source.");
                if (input.ContainsKey("path_prefixes")) foreach (object item in List(input["path_prefixes"])) {
                    string prefix = Text(item,32767).TrimEnd('.');
                    if (prefix.Length == 0 || !Prefixes.Add(prefix)) throw new ArgumentException("Empty or duplicate prefix.");
                }
                if (input.ContainsKey("tags")) foreach (object item in List(input["tags"])) {
                    var selector = Map(item);
                    foreach (var key in selector.Keys)
                        if (key != "tag" && key != "var_name" && key != "rw_dir") throw new ArgumentException("Unknown selector: " + key);
                    string path = Text(selector["tag"],32767);
                    string name = selector.ContainsKey("var_name") ? Text(selector["var_name"],256) : null;
                    if (name != null && !Bind) throw new ArgumentException("A variable name requires binding.");
                    Tags.Add(path,name);
                    if (selector.ContainsKey("rw_dir")) {
                        if (!Object.Equals(selector["rw_dir"], 0) && !Object.Equals(selector["rw_dir"], 2))
                            throw new ArgumentException("Invalid rw_dir.");
                        Directions.Add(path,(int)selector["rw_dir"]);
                    }
                }
                if (!HasSource && (write || Output != null || input.ContainsKey("tags") || input.ContainsKey("path_prefixes")))
                    throw new ArgumentException("A source is required for selection, export or import.");
                if (HasSource && !All && Prefixes.Count == 0 && Tags.Count == 0)
                    throw new ArgumentException("import_all=false needs a selection.");
            }

            internal bool Selected(string tag) {
                if (Tags.ContainsKey(tag)) return true;
                if (Prefixes.Count == 0) return All && Tags.Count == 0;
                foreach (var prefix in Prefixes)
                    if (prefix == tag || tag.StartsWith(prefix + ".", StringComparison.Ordinal)) return true;
                return false;
            }
        }

        internal sealed class S7Plan {
            static readonly HashSet<string> Keywords = new HashSet<string>(
                "if then else elseif endif for to step next while wend endwhile do loop true false and or not xor select case endselect sub endsub function endfunction return mod dim const break continue end".Split(' '));
            readonly HashSet<string> reserved = new HashSet<string>(StringComparer.Ordinal);
            readonly Dictionary<string,S7PlusVariable> vars = new Dictionary<string,S7PlusVariable>(StringComparer.Ordinal);
            readonly Dictionary<string,int> existing = new Dictionary<string,int>(StringComparer.Ordinal);
            readonly Dictionary<string,string> owners = new Dictionary<string,string>(StringComparer.Ordinal);
            internal readonly List<S7Channel> Final, Added = new List<S7Channel>(), Created = new List<S7Channel>();
            internal readonly Dictionary<int,S7Channel> Rebind = new Dictionary<int,S7Channel>();
            internal readonly List<Row> Rows = new List<Row>(), Conflicts = new List<Row>(), Unsupported = new List<Row>();
            internal int Tags, Blocks, UdtsSkipped, Preserved;
            internal bool Valid { get { return Conflicts.Count == 0 && Unsupported.Count == 0 && Rows.Count != 0; } }

            static bool Legal(int value) {
                return value == '_' || (value >= '0' && value <= '9') || (value >= 'a' && value <= 'z') ||
                    (value >= 'A' && value <= 'Z') || (value >= 0x3400 && value <= 0x4dbf) ||
                    (value >= 0x4e00 && value <= 0x9fff) || (value >= 0xf900 && value <= 0xfaff) ||
                    (value >= 0x20000 && value <= 0x2fa1f) || (value >= 0x30000 && value <= 0x323af);
            }

            // Exact names are identifiers, never inputs to a lossy alias allocator.
            internal static bool ValidScalarName(string name) {
                if (!S7PlusData.FitsScalarBudget(name) || Char.IsDigit(name[0]) ||
                    name.Trim('_').Length == 0 || Keywords.Contains(StuS7PlusCaseFold.Fold(name))) return false;
                for (int i = 0; i < name.Length; ++i) {
                    int scalar = Char.ConvertToUtf32(name, i);
                    if (!Legal(scalar)) return false;
                    if (scalar > 65535) ++i;
                }
                return true;
            }

            internal static string Alias(string raw, string tag, HashSet<string> taken) {
                var buffer = new StringBuilder();
                for (int i = 0; i < raw.Length; ++i) {
                    if (Char.IsControl(raw[i])) throw new InvalidDataException("Invalid S7Plus alias for " + tag);
                    int scalar = Char.ConvertToUtf32(raw, i);
                    buffer.Append(Legal(scalar) ? Char.ConvertFromUtf32(scalar) : "_");
                    if (scalar > 65535) ++i;
                }
                string stem = buffer.ToString();
                if (stem.Trim('_').Length == 0) stem = "PLC_Tag";
                else if (Char.IsDigit(stem[0]) || Keywords.Contains(StuS7PlusCaseFold.Fold(stem))) stem = "PLC_" + stem;
                if (!ValidScalarName(stem)) throw new InvalidDataException("Invalid S7Plus alias for " + tag);
                return taken.Add(StuS7PlusCaseFold.Fold(stem)) ? stem : null;
            }

            void Problem(string tag, string variable, string reason) {
                Conflicts.Add(new Row {{"tag",tag},{"var_name",variable},{"reason",reason}});
            }

            internal void RequireCompatibleExisting(IList<S7Channel> current, IList<int> indices,
                IList<ProS7Native.Channel> prior, IList<ProS7Native.Channel> incoming) {
                var byPath = new Dictionary<string, ProS7Native.Channel>(StringComparer.Ordinal);
                foreach (var dto in incoming) byPath.Add(dto.Path,dto);
                for (int i = 0; i < current.Count; ++i) {
                    var row = current[i];
                    var old = prior[indices[i]];
                    ProS7Native.Channel next;
                    if (old.Path != row.Tag || old.NativeType != row.Kind ||
                        !byPath.TryGetValue(row.Tag,out next) || old.NativeType != next.NativeType ||
                        old.DataType != next.DataType || old.RwDir != next.RwDir)
                        Problem(row.Tag,row.Variable,"existing_driver_metadata_changed");
                }
            }

            internal S7Plan(S7Options options, IList<ProS7Native.Channel> leaves,
                IList<S7Channel> current, IEnumerable<S7PlusVariable> variables) {
                Final = new List<S7Channel>(current);
                foreach (var variable in variables) {
                    string key = StuS7PlusCaseFold.Fold(variable.Name);
                    if (!reserved.Add(key)) Problem("",variable.Name,"existing_casefold_collision");
                    else vars.Add(key, variable);
                }
                for (int i = 0; i < current.Count; ++i) {
                    var row = current[i];
                    if (existing.ContainsKey(row.Tag)) Problem(row.Tag,row.Variable,"ambiguous_current_channel");
                    else existing.Add(row.Tag,i);
                    if (row.Variable.Length == 0) {
                        if (row.Id != -1) Problem(row.Tag,"","invalid_unbound_id");
                        continue;
                    }
                    string folded = StuS7PlusCaseFold.Fold(row.Variable);
                    S7PlusVariable previous;
                    if (!vars.TryGetValue(folded,out previous) || previous.Name != row.Variable ||
                        previous.Kind != row.Kind || previous.Id != row.Id) Problem(row.Tag,row.Variable,"existing_binding_mismatch");
                    owners[folded] = row.Tag;
                }
                var paths = new HashSet<string>(StringComparer.Ordinal);
                foreach (var leaf in leaves) {
                    string tag = leaf.Path;
                    if (!paths.Add(tag)) { Problem(tag,leaf.Alias,"duplicate_driver_path"); continue; }
                    int pos;
                    bool old = existing.TryGetValue(tag,out pos);
                    if (old && current[pos].Kind != leaf.NativeType) Problem(tag,current[pos].Variable,"existing_channel_type_changed");
                    if (tag.StartsWith("PLC.Tags.",StringComparison.Ordinal)) ++Tags;
                    else if (tag.StartsWith("PLC.Blocks.",StringComparison.Ordinal)) ++Blocks;
                    else if (tag.StartsWith("PLC.UDTs.",StringComparison.Ordinal) && !options.Udts) {
                        ++UdtsSkipped;
                        if (options.Tags.ContainsKey(tag)) Problem(tag,null,"udt_excluded");
                        continue;
                    } else if (!tag.StartsWith("PLC.UDTs.",StringComparison.Ordinal)) {
                        if (options.Tags.ContainsKey(tag)) Problem(tag,null,"unsupported_group");
                        continue;
                    }
                    if (!options.Selected(tag)) continue;
                    int requested;
                    if (leaf.NativeType < 1 || leaf.NativeType > 3 ||
                        (options.Directions.TryGetValue(tag,out requested) && requested != leaf.RwDir)) {
                        Unsupported.Add(new Row {{"tag",tag},{"native_type",leaf.NativeType},{"rw_dir",leaf.RwDir},
                            {"reason",leaf.NativeType < 1 || leaf.NativeType > 3 ? "unsupported_type" : "no_pro_direction_field"}});
                        continue;
                    }
                    string desired;
                    options.Tags.TryGetValue(tag,out desired);
                    S7Channel original = old ? current[pos] : null;
                    var row = new S7Channel {Tag=tag,Kind=leaf.NativeType,Id=old ? original.Id : -1,Variable=old ? original.Variable : ""};
                    bool create = false;
                    if (old && options.Skip) {
                        if (desired != null && desired != row.Variable) Problem(tag,desired,"skip_existing_preserves_binding");
                        if (row.Variable.Length > 0) ++Preserved;
                    } else if (options.Bind) {
                        if (desired == null && row.Variable.Length > 0) desired = row.Variable;
                        if (desired == null) {
                            string raw = String.IsNullOrEmpty(leaf.Alias) ? tag : leaf.Alias;
                            try { desired = Alias(raw,tag,reserved); }
                            catch (InvalidDataException) {
                                Problem(tag,raw,"invalid_generated_alias");
                                continue;
                            }
                            if (desired == null) {
                                Problem(tag,raw,"casefold_alias_collision");
                                continue;
                            }
                        } else if (!ValidScalarName(desired)) {
                            Problem(tag,desired,"invalid_explicit_alias");
                            continue;
                        }
                        string key = StuS7PlusCaseFold.Fold(desired);
                        string owner;
                        S7PlusVariable variable;
                        if (owners.TryGetValue(key,out owner) && owner != tag) {
                            Problem(tag,desired,"casefold_alias_collision");
                            continue;
                        }
                        if (vars.TryGetValue(key,out variable)) {
                            if (variable.Kind != row.Kind || variable.Name != desired) {
                                Problem(tag,desired,"existing_variable_name_or_type_mismatch");
                                continue;
                            }
                            row.Id = variable.Id;
                        } else if (options.Create) {
                            create = true;
                            row.Id = -1;
                            Created.Add(row);
                        } else {
                            Problem(tag,desired,"binding_variable_missing");
                            continue;
                        }
                        owners[key] = tag;
                        reserved.Add(key);
                        row.Variable = desired;
                    }
                    if (!old) {
                        Added.Add(row);
                        Final.Add(row);
                    } else if (row.Variable != original.Variable) {
                        row.Third = original.Third;
                        row.Fourth = original.Fourth;
                        row.Query = original.Query;
                        row.Enabled = original.Enabled;
                        Rebind.Add(pos,row);
                        Final[pos] = row;
                    }
                    Rows.Add(new Row {{"tag",tag},{"var_name",row.Variable},{"native_type",row.Kind},{"data_type",leaf.DataType},
                        {"rw_dir",leaf.RwDir},{"existing_channel",old},{"create_variable",create}});
                }
                foreach (string tag in existing.Keys) if (!paths.Contains(tag)) Problem(tag,null,"replacement_loses_existing_channel");
                foreach (string tag in options.Tags.Keys) if (!paths.Contains(tag)) Problem(tag,null,"tag_not_found");
            }
        }
    }
}
