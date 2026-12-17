using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;

namespace McgsInternalBridge {
    // Only the UI module selected by the canonical Pro device is eligible. No
    // methods are called on its live wrapper, cache, selection or document.
    internal static class ProS7Driver {
        internal static bool IsTagDriver(string path) {
            return !String.IsNullOrEmpty(path) && !Array.Exists(path.ToCharArray(), Char.IsControl)
                && Path.GetExtension(path).Equals(".ui", StringComparison.OrdinalIgnoreCase)
                && System.Text.RegularExpressions.Regex.IsMatch(Path.GetFileName(path), @"s7[ _.-]*(?:plus|\+)",
                        System.Text.RegularExpressions.RegexOptions.IgnoreCase |
                        System.Text.RegularExpressions.RegexOptions.CultureInvariant);
        }
        internal static Dictionary<string,object> StoreIdentity(string uid, string configuration, string image) {
            if (!String.Equals(SelectedImage(uid), image, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("S7Plus probe and STORE driver paths differ.");
            var info = FileVersionInfo.GetVersionInfo(image);
            var version = new Version(info.FileMajorPart, info.FileMinorPart, info.FileBuildPart, info.FilePrivatePart);
            if (version.Equals(new Version(0,0,0,0)))
                throw new InvalidDataException("Missing S7Plus STORE driver file version.");
            return new Dictionary<string,object> {
                {"uid",uid}, {"configuration_sha256",configuration}, {"file_version",version.ToString()},
                {"image_sha256",NativeMemory.Hash(image)}, {"supported",true}, {"write_attempted",false}
            };
        }
        private const uint SearchLoadDirectory = 0x100;
        private const uint SearchApplicationDirectory = 0x200;
        private const uint SearchSystem32 = 0x800;

        [DllImport("kernel32.dll", EntryPoint = "LoadLibraryExW", CharSet = CharSet.Unicode,
            ExactSpelling = true, SetLastError = true)]
        private static extern IntPtr LoadLibraryEx(string path, IntPtr file, uint flags);

        [DllImport("kernel32.dll", EntryPoint = "GetModuleHandleExW", CharSet = CharSet.Unicode,
            ExactSpelling = true, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool GetModuleHandleEx(uint flags, string path, out IntPtr module);

        [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool FreeLibrary(IntPtr module);

        private static string SelectedImage(string path) {
            if (String.IsNullOrEmpty(path) ||
                !IsTagDriver(path))
                throw new InvalidDataException("Expected the selected Siemens S7Plus tag UI.");
            string program;
            using (var editor = Process.GetCurrentProcess())
                program = Path.GetDirectoryName(editor.MainModule.FileName);
            string root = Path.Combine(program, "Drivers") + Path.DirectorySeparatorChar;
            string image = Path.GetFullPath(Path.Combine(program, path));
            if (!image.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("S7Plus image is outside the editor's Drivers directory.");
            for (string item = image; !String.Equals(item, program, StringComparison.OrdinalIgnoreCase);
                 item = Path.GetDirectoryName(item)) {
                if (String.IsNullOrEmpty(item) || (File.GetAttributes(item) & FileAttributes.ReparsePoint) != 0)
                    throw new InvalidDataException("Unexpected link in the S7Plus driver path.");
            }
            return image;
        }

        private static IntPtr Acquire(string image, Dictionary<string, object> receipt) {
            IntPtr module;
            bool loaded = GetModuleHandleEx(0, image, out module);
            receipt["driver_already_loaded"] = loaded;
            if (!loaded)
                module = LoadLibraryEx(image, IntPtr.Zero,
                    SearchLoadDirectory | SearchApplicationDirectory | SearchSystem32);
            if (module == IntPtr.Zero)
                throw new InvalidOperationException("Could not acquire selected S7Plus UI. Win32 error " +
                    Marshal.GetLastWin32Error() + ".");
            return module;
        }

        internal static List<ProS7Native.Channel> ProbeChannels(string uiPath, byte[] innerBytes,
            Dictionary<string, object> receipt) {
            if (IntPtr.Size != 4) throw new InvalidOperationException("The Pro S7Plus interface requires x86.");
            string image = SelectedImage(uiPath);
            receipt["driver_path"] = image;
            receipt["operation_phase"] = "probe_detached_channels";
            ProS7RoleBinding.Locate(image);
            var tree = ProS7TypeTree.Read(innerBytes, null);
            IntPtr module = Acquire(image, receipt);
            try {
                var roles = ProS7RoleBinding.Resolve(module, image);
                receipt["driver_location"] = roles.Describe();
                using (var controller = ProS7Native.OpenDetached(roles, tree.Inner)) {
                    var rows = ProS7Native.ReadChannels(roles, controller, tree.Paths);
                    tree.VerifyChannels(rows,tree,rows);
                    return rows;
                }
            } finally {
                FreeLibrary(module);
            }
        }

        internal static ProS7Native.DetachedResult Read(string uiPath, string projectFile, string cacheFile,
            string cacheOut, Dictionary<string, object> receipt, ProS7TypeTree baseline = null) {
            if (IntPtr.Size != 4) throw new InvalidOperationException("The Pro S7Plus interface requires x86.");
            string image = SelectedImage(uiPath);
            receipt["driver_path"] = image;
            receipt["operation_phase"] = "locate_driver";
            receipt["aglink_loaded"] = false;
            receipt["cache_out_sha256"] = null;
            var fileRoles = ProS7RoleBinding.Locate(image);
            fileRoles.LocateCompanionRoles();
            receipt["driver_location"] = fileRoles.Describe();
            if (String.IsNullOrEmpty(projectFile)) projectFile = null;
            if (String.IsNullOrEmpty(cacheFile)) cacheFile = null;
            if (projectFile == null && cacheFile == null) {
                if (!String.IsNullOrEmpty(cacheOut))
                    throw new InvalidDataException("cache_out requires a symbol source.");
                return null;
            }
            if (projectFile != null && (cacheFile != null || !ProS7Source.IsProjectFile(projectFile)))
                throw new InvalidDataException("Supply one TIA .ap* project or a single cache_file.");
            if (!String.IsNullOrEmpty(cacheOut) &&
                (!Path.IsPathRooted(cacheOut) || !String.Equals(Path.GetExtension(cacheOut), ".aglink",
                StringComparison.OrdinalIgnoreCase) || File.Exists(cacheOut) || Directory.Exists(cacheOut)))
                throw new InvalidDataException("cache_out must name a new .aglink file.");

            IntPtr module = Acquire(image, receipt);
            try {
                var roles = ProS7RoleBinding.Resolve(module, image);
                receipt["operation_phase"] = "initialize_vendor_companion";
                receipt["vendor_companion_initialization_required"] = roles.AgLinkBase == IntPtr.Zero;
                using (roles.EnsureCompanion()) {
                    receipt["driver_location"] = roles.Describe();
                    receipt["vendor_companion_initialized"] = roles.CompanionInitializedForRequest;
                    receipt["vendor_companion_activation_status"] = roles.CompanionActivationStatus;
                    using (var source = new ProS7Source(projectFile, cacheFile, roles)) {
                        receipt["operation_phase"] = "parse_symbols";
                        byte[] cache = source.Read();
                        receipt["tia_project_alias_used"] = source.AliasUsed;
                        receipt["cache_sha256"] = ProS7Source.Sha256(cache);
                        var result = ProS7Native.Build(roles, cache, source.StageDirectory, 0, baseline);
                        receipt["aglink_loaded"] = true;
                        receipt["aglink_status"] = 0;
                        receipt["native_parser_records"] = result.NativeParserRecords;
                        if (!String.IsNullOrEmpty(cacheOut)) {
                            ProS7Source.SaveNew(cacheOut, cache);
                            receipt["cache_out"] = cacheOut;
                            receipt["cache_out_sha256"] = receipt["cache_sha256"];
                        }
                        return result;
                    }
                }
            } catch (ProS7AgLinkException error) {
                receipt["aglink_status"] = "0x" + unchecked((uint)error.NativeStatus).ToString("X8");
                throw;
            } finally {
                FreeLibrary(module);
            }
        }
    }
}
