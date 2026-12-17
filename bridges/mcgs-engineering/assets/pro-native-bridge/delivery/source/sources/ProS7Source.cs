using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace McgsInternalBridge {
    internal sealed class ProS7AgLinkException : InvalidOperationException {
        internal readonly int NativeStatus;

        internal ProS7AgLinkException(string operation, int status)
            : base(String.Format(CultureInfo.InvariantCulture, "AGLink {0} returned 0x{1:X8}.",
                  operation, unchecked((uint)status))) {
            NativeStatus = status;
        }
    }

    internal sealed class ProS7Source : IDisposable {
        private static readonly byte[] Magic = { 65, 71, 76, 73, 78, 75, 0, 0 };

        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern uint GetACP();

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int LoadProjectFn(IntPtr file, ref IntPtr root, uint flags);

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int ChildCountFn(IntPtr root, out uint count);

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int SaveCacheFn(IntPtr root, IntPtr file);

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int FreeRootFn(IntPtr root);

        private readonly string project, cache;
        private readonly ProS7RoleBinding roles;
        internal string StageDirectory { get; private set; }
        internal bool AliasUsed { get; private set; }

        internal ProS7Source(string projectFile, string cacheFile, ProS7RoleBinding roles) {
            if ((projectFile == null) == (cacheFile == null))
                throw new InvalidOperationException("S7Plus requires one project or cache source.");
            project = projectFile;
            cache = cacheFile;
            this.roles = roles;
            if (roles.AgLink == IntPtr.Zero) throw new InvalidOperationException("The exact device AGLink DLL is not loaded.");
            StageDirectory = Path.Combine(Path.GetTempPath(), "mcgs-s7plus-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(StageDirectory);
        }

        private static readonly Regex ProjectSuffix = new Regex(
            @"^\.(?:ap|als|ams|zap)([0-9]+)(?:_[0-9]+)?\z", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);

        internal static bool IsProjectFile(string path) {
            return !String.IsNullOrEmpty(path) && ProjectSuffix.IsMatch(Path.GetExtension(path));
        }

        internal static bool CanRetryAlias(string path, int status, IntPtr root, string output) {
            int major;
            return unchecked((uint)status) == 0xFFFA0075u && root == IntPtr.Zero &&
                Int32.TryParse(ProjectSuffix.Match(Path.GetExtension(path)).Groups[1].Value,
                    NumberStyles.None, CultureInfo.InvariantCulture, out major) && major >= 21 &&
                !File.Exists(output) && !Directory.Exists(output);
        }

        private static IEnumerable<string> StorageFiles(string folder) {
            string system = Path.Combine(folder, "System");
            if (!Directory.Exists(system)) yield break;
            foreach (string part in Directory.GetFiles(system, "PEData*", SearchOption.TopDirectoryOnly)) {
                string name = Path.GetFileName(part);
                if (name.StartsWith("PEData", StringComparison.OrdinalIgnoreCase) &&
                    (name.EndsWith(".idx", StringComparison.OrdinalIgnoreCase) ||
                     name.EndsWith(".plf", StringComparison.OrdinalIgnoreCase)))
                    yield return part;
            }
        }

        internal static string CopyProjectInputs(string path, string stageDirectory,
                Dictionary<string, string> hashes = null) {
            if (!IsProjectFile(path)) throw new InvalidOperationException("Unsupported TIA project, archive or session name.");
            string dst = Path.Combine(stageDirectory, "project" + Path.GetExtension(path));
            string toSystem = Path.Combine(stageDirectory, "System");
            CopyVerified(path, dst, hashes);
            if (!Path.GetExtension(path).StartsWith(".zap", StringComparison.OrdinalIgnoreCase)) {
                foreach (string part in StorageFiles(Path.GetDirectoryName(path))) {
                    Directory.CreateDirectory(toSystem);
                    CopyVerified(part, Path.Combine(toSystem, Path.GetFileName(part)), hashes);
                }
            }
            return dst;
        }

        private static void CopyVerified(string input, string output, Dictionary<string, string> hashes) {
            using (var source = new FileStream(input, FileMode.Open, FileAccess.Read, FileShare.Read)) {
                long expectedLength = source.Length;
                using (var target = new FileStream(output, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    source.CopyTo(target);
                source.Position = 0;
                using (var check = new FileStream(output, FileMode.Open, FileAccess.Read, FileShare.Read))
                using (var algorithm = SHA256.Create()) {
                    string digest = Hex(algorithm.ComputeHash(source));
                    if (check.Length != expectedLength || digest != Hex(algorithm.ComputeHash(check)))
                        throw new IOException("The isolated TIA input copy differs: " + Path.GetFileName(input));
                    if (hashes != null) hashes.Add(output, digest);
                }
            }
        }

        private void CheckInputs(Dictionary<string, string> hashes) {
            foreach (string part in StorageFiles(StageDirectory))
                if (!hashes.ContainsKey(part)) throw new InvalidOperationException("Unexpected staged PEData component.");
            using (var algorithm = SHA256.Create()) {
                foreach (var item in hashes) {
                    using (var stream = File.OpenRead(item.Key))
                        if (Hex(algorithm.ComputeHash(stream)) != item.Value)
                            throw new InvalidOperationException("Staged TIA inputs changed during AGLink load.");
                }
            }
        }

        internal byte[] Read() {
            if (cache != null) return ReadCache(cache);
            var hashes = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            string isolatedPath = CopyProjectInputs(project, StageDirectory, hashes);
            string cachePath = Path.Combine(StageDirectory, "symbols.aglink");
            var loader = Export<LoadProjectFn>("LoadTIAProjectSymbols");
            var children = Export<ChildCountFn>("GetChildCount");
            var writer = Export<SaveCacheFn>("SaveAGLinkSymbolsToFile");
            var release = Export<FreeRootFn>("FreeHandle");
            IntPtr root = IntPtr.Zero;
            try {
                int status;
                using (var input = new AgLinkPath(isolatedPath))
                    status = loader(input.Pointer, ref root, 0);
                if (CanRetryAlias(isolatedPath, status, root, cachePath)) {
                    string alias = Path.ChangeExtension(isolatedPath, ".ap20");
                    CheckInputs(hashes);
                    CopyVerified(isolatedPath, alias, hashes);
                    if (hashes[alias] != hashes[isolatedPath])
                        throw new InvalidOperationException("AP20 alias differs from the staged project.");
                    AliasUsed = true;
                    using (var input = new AgLinkPath(alias))
                        status = loader(input.Pointer, ref root, 0);
                }
                if (status != 0) throw new ProS7AgLinkException("project symbol load", status);
                if (root == IntPtr.Zero) throw new InvalidOperationException("AGLink symbol loader returned no root.");
                uint count;
                status = children(root, out count);
                if (status != 0) throw new ProS7AgLinkException("symbol child count", status);
                if (count == 0) throw new InvalidOperationException("AGLink symbol root is empty.");
                if (File.Exists(cachePath) || Directory.Exists(cachePath))
                    throw new InvalidOperationException("Unexpected AGLink output before cache save.");
                using (var output = new AgLinkPath(cachePath)) {
                    status = writer(root, output.Pointer);
                    if (status != 0) throw new ProS7AgLinkException("symbol cache save", status);
                }
            } finally {
                if (root != IntPtr.Zero) {
                    int released = release(root);
                    if (released != 0) throw new ProS7AgLinkException("symbol root release", released);
                }
            }
            CheckInputs(hashes);
            return ReadCache(cachePath);
        }

        private T Export<T>(string suffix) where T : class {
            IntPtr ptr = roles.AgLinkExport("AGL_Symbolic_" + suffix);
            return (T)(object)Marshal.GetDelegateForFunctionPointer(ptr, typeof(T));
        }

        private static byte[] ReadCache(string path) {
            byte[] value;
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read)) {
                if (stream.Length < 16 || stream.Length > 128 * 1024 * 1024)
                    throw new InvalidOperationException("AGLink cache size is outside the supported archive bounds.");
                value = new byte[(int)stream.Length];
                int offset = 0;
                while (offset < value.Length) {
                    int n = stream.Read(value, offset, value.Length - offset);
                    if (n == 0) throw new EndOfStreamException("AGLink cache ended unexpectedly.");
                    offset += n;
                }
            }
            for (int i = 0; i < Magic.Length; i++)
                if (value[i] != Magic[i]) throw new InvalidOperationException("AGLink cache magic differs.");
            return value;
        }

        internal static void SaveNew(string destination, byte[] bytes) {
            string temp = Path.Combine(Path.GetDirectoryName(destination), ".mcgs-s7plus-" + Guid.NewGuid().ToString("N"));
            try {
                using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                    stream.Write(bytes, 0, bytes.Length);
                    stream.Flush(true);
                }
                if (!String.Equals(Sha256(ReadCache(temp)), Sha256(bytes), StringComparison.Ordinal))
                    throw new IOException("S7Plus cache_out verification failed.");
                File.Move(temp, destination);
            } finally {
                if (File.Exists(temp)) File.Delete(temp);
            }
        }

        internal static string Sha256(byte[] data) {
            using (var algorithm = SHA256.Create()) return Hex(algorithm.ComputeHash(data));
        }

        private static string Hex(byte[] bytes) {
            return BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
        }

        public void Dispose() {
            string path = StageDirectory;
            if (path == null) return;
            StageDirectory = null;
            try { Directory.Delete(path, true); }
            catch (DirectoryNotFoundException) { }
        }

        private sealed class AgLinkPath : IDisposable {
            internal readonly IntPtr Pointer;

            internal AgLinkPath(string path) {
                var encoding = Encoding.GetEncoding((int)GetACP(), EncoderFallback.ExceptionFallback,
                    DecoderFallback.ExceptionFallback);
                byte[] bytes = encoding.GetBytes(path + '\0');
                Pointer = Marshal.AllocHGlobal(bytes.Length);
                Marshal.Copy(bytes, 0, Pointer, bytes.Length);
            }

            public void Dispose() {
                Marshal.FreeHGlobal(Pointer);
            }
        }
    }
}
