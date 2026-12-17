using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;

namespace McgsInternalBridge {
    // The wire values are not Win32 DCB constants. Stu serializes combo
    // positions, except for the port number, which is a positive integer.
    internal sealed class StuSerialParameters {
        internal static readonly string[] Fields = { "port_number", "baud_rate", "data_bits", "stop_bits", "parity" };
        internal static readonly string[] Roles = { "serial_device_port", "serial_device_baud",
            "serial_device_data_bits", "serial_device_stop_bits", "serial_device_parity" };

        private readonly Dictionary<string, object>[] choices = {
            null,
            new Dictionary<string, object> { {"6", 9600}, {"8", 19200} },
            new Dictionary<string, object> { {"1", 8} },
            new Dictionary<string, object> { {"0", "1"} },
            new Dictionary<string, object> { {"0", "none"} }
        };
        private readonly bool[] resolved = new bool[Fields.Length];

        private static string Key(int code) { return code.ToString(CultureInfo.InvariantCulture); }

        internal object Decode(int field, int code) {
            if (field == 0) return code > 0 ? (object)code : null;
            object value;
            return choices[field].TryGetValue(Key(code), out value) ? value : null;
        }

        internal int Encode(int field, object input) {
            object value = input;
            if (field == 0 && input is string) {
                string port = ((string)input).Trim();
                int number;
                if (port.StartsWith("COM", StringComparison.OrdinalIgnoreCase) &&
                    Int32.TryParse(port.Substring(3), NumberStyles.None, CultureInfo.InvariantCulture, out number))
                    value = number;
            }
            if (field == 3 || field == 4)
                value = Label(field, Convert.ToString(input, CultureInfo.InvariantCulture));
            if (field == 0 && value is int && (int)value > 0) return (int)value;
            if (field > 0 && value != null) {
                foreach (var pair in choices[field])
                    if (Object.Equals(pair.Value, value)) return Int32.Parse(pair.Key, CultureInfo.InvariantCulture);
            }
            throw new InvalidOperationException("No verified Stu serial option for " + Fields[field] + " = " + input + ".");
        }

        internal Dictionary<string, object> Options() {
            var result = new Dictionary<string, object>();
            for (int i = 1; i < Fields.Length; i++) result.Add(Fields[i], choices[i]);
            return result;
        }

        private static object Label(int field, string label) {
            string text = Regex.Replace(label.Trim().ToLowerInvariant(), @"\s+", "");
            if (field == 4) {
                text = text.Replace("校验", "").Replace("校驗", "").Replace("parity", "").Replace("位", "");
                switch (text) {
                    case "n": case "none": case "no": case "无": case "無": return "none";
                    case "o": case "odd": case "奇": return "odd";
                    case "e": case "even": case "偶": return "even";
                    case "m": case "mark": case "标记": case "标志": case "恒1": return "mark";
                    case "s": case "space": case "空格": case "空白": case "恒0": return "space";
                }
                return null;
            }
            text = Regex.Replace(text, field == 1 ? @"(?:bits?/s|bps|baud)$" : @"(?:位|-?bits?)$", "");
            if (field == 3) {
                if (text == "1" || text == "1.0") return "1";
                if (text == "1.5" || text == "1,5") return "1.5";
                if (text == "2" || text == "2.0") return "2";
                return null;
            }
            int number;
            if (!Int32.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out number)) return null;
            if (field == 2 ? number >= 5 && number <= 8 : number > 0) return number;
            return null;
        }

        // Identify entire controls by their labels. Never shift the index of a
        // known option because a preceding label is new or untranslated.
        private static Dictionary<string, object> Candidate(int field, List<string> labels) {
            var values = new Dictionary<string, object>();
            var unique = new HashSet<object>();
            for (int i = 0; i < labels.Count; ++i) {
                object value = Label(field, labels[i]);
                if (value == null) {
                    // A numbered list (e.g. ports 1..16) is not a bit selector.
                    if (field == 2 || field == 3) {
                        object number = Label(1, labels[i]);
                        if (number != null && (field == 3 || (int)number < 5)) return null;
                    }
                    continue;
                }
                if (!unique.Add(value)) return null;
                values.Add(Key(i), value);
            }
            if (values.Count < 2) return null;
            if (field == 1) {
                // Exclude numeric bit and port selectors. No particular rate
                // or option order is required in a full set of controls.
                foreach (int number in unique) if (number <= 8) return null;
            }
            return values;
        }

        private static bool Matches(Dictionary<string, object> values, string code, object value) {
            object actual;
            return values.TryGetValue(code, out actual) && Object.Equals(value, actual);
        }

        private void Merge(int field, Dictionary<string, object> values) {
            if (!resolved[field]) {
                choices[field] = values;
                resolved[field] = true;
                return;
            }
            // Multiple dialogs may disagree. Retain only the code/value
            // pairs they actually share, never a guessed legacy position.
            var common = new Dictionary<string, object>();
            foreach (var pair in values)
                if (Matches(choices[field], pair.Key, pair.Value)) common.Add(pair.Key, pair.Value);
            choices[field] = common;
        }

        internal void IncludeDialog(byte[] data) {
            var controls = new Dictionary<int, List<string>>();
            using (var input = new BinaryReader(new MemoryStream(data, false))) {
                while (true) {
                    if (input.BaseStream.Length - input.BaseStream.Position < 2) return;
                    int id = input.ReadUInt16();
                    if (id == 0) break;
                    if (input.BaseStream.Length - input.BaseStream.Position < 6) return;
                    int message = input.ReadUInt16();
                    int length = input.ReadInt32();
                    if (length < 0 || length > input.BaseStream.Length - input.BaseStream.Position) return;
                    // MFC DLGINIT stores ANSI strings and may use the
                    // pre-Win32 value of CB_ADDSTRING.
                    if (message != 0x0403 && message != 0x0143) {
                        input.BaseStream.Position += length;
                        continue;
                    }
                    byte[] bytes = input.ReadBytes(length);
                    if (length == 0 || bytes[length - 1] != 0) return;
                    List<string> labels;
                    if (!controls.TryGetValue(id, out labels)) controls[id] = labels = new List<string>();
                    string text = Encoding.Default.GetString(bytes, 0, length - 1);
                    if (Label(4, text) == null && Encoding.Default.CodePage != 936)
                        text = Encoding.GetEncoding(936).GetString(bytes, 0, length - 1);
                    labels.Add(text);
                }
            }
            var options = new List<KeyValuePair<int, Dictionary<string, object>>>();
            var fields = new HashSet<int>();
            bool rateEvidence = false;
            foreach (var labels in controls.Values) {
                for (int i = 1; i < Fields.Length; i++) {
                    var candidate = Candidate(i, labels);
                    if (candidate == null) continue;
                    options.Add(new KeyValuePair<int, Dictionary<string, object>>(i, candidate));
                    fields.Add(i);
                    if (i == 1) {
                        // A partial dialog needs a rate unit or an independently
                        // known label to distinguish it from unrelated settings.
                        rateEvidence |= candidate.ContainsValue(9600) || candidate.ContainsValue(19200) ||
                            labels.Exists(label => Regex.IsMatch(label, @"(?:bits?/s|bps|baud)\s*$", RegexOptions.IgnoreCase));
                    }
                    break;
                }
            }
            // A numeric list alone could belong to an unrelated control.
            if (!fields.Contains(1) || fields.Count < 2 || (fields.Count < 3 && !rateEvidence)) return;
            foreach (var entry in options) Merge(entry.Key, entry.Value);
        }

        private delegate bool ResourceName(IntPtr module, IntPtr type, IntPtr name, IntPtr state);
        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern bool EnumResourceNamesW(IntPtr module, IntPtr type, ResourceName callback, IntPtr state);
        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern IntPtr FindResourceW(IntPtr module, IntPtr name, IntPtr type);
        [DllImport("kernel32.dll")]
        private static extern uint SizeofResource(IntPtr module, IntPtr resource);
        [DllImport("kernel32.dll")]
        private static extern IntPtr LoadResource(IntPtr module, IntPtr resource);
        [DllImport("kernel32.dll")]
        private static extern IntPtr LockResource(IntPtr resource);

        internal static StuSerialParameters Current() {
            var parameters = new StuSerialParameters();
            // Only the already loaded host image, on an explicit request.
            // No dialog creation, port access, DLL loading or editor discovery.
            EnumResourceNamesW(IntPtr.Zero, new IntPtr(240), delegate(IntPtr module, IntPtr type, IntPtr name, IntPtr state) {
                IntPtr resource = FindResourceW(module, name, type);
                if (resource == IntPtr.Zero) return true;
                uint size = SizeofResource(module, resource);
                if (size == 0 || size > Int32.MaxValue) return true;
                IntPtr data = LockResource(LoadResource(module, resource));
                if (data == IntPtr.Zero) return true;
                byte[] bytes = new byte[(int)size];
                Marshal.Copy(data, bytes, 0, bytes.Length);
                parameters.IncludeDialog(bytes);
                return true;
            }, IntPtr.Zero);
            return parameters;
        }
    }
}
