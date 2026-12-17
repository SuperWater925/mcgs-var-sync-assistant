using System;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace McgsInternalBridge {
    internal sealed class S7PlusAgLinkException : InvalidOperationException {
        internal readonly int NativeStatus;

        internal S7PlusAgLinkException(string operation, int status)
            : base(String.Format(CultureInfo.InvariantCulture, "AGLink {0} returned 0x{1:X8}.",
                  operation, unchecked((uint)status))) {
            NativeStatus = status;
        }
    }

    internal sealed class S7PlusSource : IDisposable {
        private static readonly byte[] Magic = { 65, 71, 76, 73, 78, 75, 0, 0 };

        [DllImport("kernel32.dll", ExactSpelling = true)]
        private static extern uint GetACP();
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern uint GetShortPathName(string path, StringBuilder output, int capacity);

        internal static byte[] NativePath(string path, Encoding encoding) {
            // Only the staging directory can require an ANSI alias. All staged file names are ASCII.
            try {
                byte[] bytes = encoding.GetBytes(path + '\0');
                if (encoding.GetString(bytes) == path + '\0') return bytes;
            } catch (EncoderFallbackException) { }
            string parent = Path.GetDirectoryName(path);
            var buffer = new StringBuilder(32768);
            uint length = GetShortPathName(parent, buffer, buffer.Capacity);
            if (length > 0 && length < buffer.Capacity) {
                string shortPath = Path.Combine(buffer.ToString(), Path.GetFileName(path));
                byte[] bytes = encoding.GetBytes(shortPath + '\0');
                if (encoding.GetString(bytes) == shortPath + '\0') return bytes;
            }
            throw new InvalidOperationException("AGLink cannot represent the staging directory in the system code page. Use an encodable temporary directory.");
        }

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int LoadProjectFn(IntPtr file, ref IntPtr root, uint flags);

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int SaveCacheFn(IntPtr root, IntPtr file);

        [UnmanagedFunctionPointer(CallingConvention.StdCall)]
        private delegate int FreeRootFn(IntPtr root);

        private readonly string project, cache;
        private readonly StuS7PlusRoleBinding roles;
        internal string StageDirectory { get; private set; }
        internal bool AliasUsed { get; private set; }

        internal S7PlusSource(string projectFile, string cacheFile, StuS7PlusRoleBinding roles) {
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

        internal static bool NeedsCompatibilityAlias(string path, int status) {
            if (unchecked((uint)status) != 0xFFFA0075u) return false;
            Match match = ProjectSuffix.Match(Path.GetExtension(path));
            int major;
            return match.Success && Int32.TryParse(match.Groups[1].Value, NumberStyles.None,
                CultureInfo.InvariantCulture, out major) && major >= 21;
        }

        internal static string CopyProjectInputs(string path, string stageDirectory) {
            if (!IsProjectFile(path)) throw new InvalidOperationException("Unsupported TIA project, archive or session name.");
            string dst = Path.Combine(stageDirectory, "project" + Path.GetExtension(path));
            string fromSystem = Path.Combine(Path.GetDirectoryName(path), "System");
            string toSystem = Path.Combine(stageDirectory, "System");
            CopyVerified(path, dst);
            if (Directory.Exists(fromSystem)) {
                Directory.CreateDirectory(toSystem);
                foreach (string part in Directory.GetFiles(fromSystem, "PEData*", SearchOption.TopDirectoryOnly)) {
                    string name = Path.GetFileName(part);
                    if (name.Equals("PEData.idx", StringComparison.OrdinalIgnoreCase) ||
                        name.Equals("PEData.plf", StringComparison.OrdinalIgnoreCase) ||
                        (name.StartsWith("PEData-", StringComparison.OrdinalIgnoreCase) &&
                         name.EndsWith(".plf", StringComparison.OrdinalIgnoreCase)))
                        CopyVerified(part, Path.Combine(toSystem, name));
                }
            }
            return dst;
        }

        private static void CopyVerified(string input, string output) {
            using (var source = new FileStream(input, FileMode.Open, FileAccess.Read, FileShare.Read)) {
                long expectedLength = source.Length;
                using (var target = new FileStream(output, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                    source.CopyTo(target);
                source.Position = 0;
                using (var check = new FileStream(output, FileMode.Open, FileAccess.Read, FileShare.Read))
                using (var algorithm = SHA256.Create()) {
                    if (check.Length != expectedLength ||
                        !String.Equals(Hex(algorithm.ComputeHash(source)), Hex(algorithm.ComputeHash(check)), StringComparison.Ordinal))
                        throw new IOException("The isolated TIA input copy differs: " + Path.GetFileName(input));
                }
            }
        }

        internal byte[] Read() {
            if (cache != null) return ReadCache(cache);
            string isolatedPath = CopyProjectInputs(project, StageDirectory);
            string cachePath = Path.Combine(StageDirectory, "symbols.aglink");
            var loader = Export<LoadProjectFn>("LoadTIAProjectSymbols");
            var writer = Export<SaveCacheFn>("SaveAGLinkSymbolsToFile");
            var release = Export<FreeRootFn>("FreeHandle");
            IntPtr root = IntPtr.Zero;
            try {
                int status;
                using (var input = new AgLinkPath(isolatedPath))
                    status = loader(input.Pointer, ref root, 0);
                if (NeedsCompatibilityAlias(isolatedPath, status)) {
                    if (root != IntPtr.Zero) {
                        IntPtr failedRoot = root;
                        root = IntPtr.Zero;
                        int released = release(failedRoot);
                        if (released != 0) throw new S7PlusAgLinkException("release rejected project", released);
                    }
                    string alias = Path.ChangeExtension(isolatedPath, ".ap20");
                    CopyVerified(isolatedPath, alias);
                    AliasUsed = true;
                    using (var input = new AgLinkPath(alias))
                        status = loader(input.Pointer, ref root, 0);
                }
                if (status != 0) throw new S7PlusAgLinkException("project symbol load", status);
                if (root == IntPtr.Zero) throw new InvalidOperationException("AGLink symbol loader returned no root.");
                using (var output = new AgLinkPath(cachePath)) {
                    status = writer(root, output.Pointer);
                    if (status != 0) throw new S7PlusAgLinkException("symbol cache save", status);
                }
                return ReadCache(cachePath);
            } finally {
                if (root != IntPtr.Zero) release(root);
            }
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
                byte[] bytes = NativePath(path, encoding);
                Pointer = Marshal.AllocHGlobal(bytes.Length);
                Marshal.Copy(bytes, 0, Pointer, bytes.Length);
            }

            public void Dispose() {
                Marshal.FreeHGlobal(Pointer);
            }
        }
    }
}
