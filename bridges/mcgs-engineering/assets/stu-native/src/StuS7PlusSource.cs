using System;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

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

        internal static bool IsProjectFile(string path) {
            string extension = Path.GetExtension(path);
            if (extension.Length <= 3 || !extension.StartsWith(".ap", StringComparison.OrdinalIgnoreCase)) return false;
            for (int i = 3; i < extension.Length; i++)
                if (extension[i] < '0' || extension[i] > '9') return false;
            return true;
        }

        internal static string CopyProjectInputs(string path, string stageDirectory, out bool aliasUsed) {
            string extension = Path.GetExtension(path);
            aliasUsed = String.Equals(extension, ".ap21", StringComparison.OrdinalIgnoreCase);
            string dst = Path.Combine(stageDirectory, "project" + (aliasUsed ? ".ap20" : extension));
            string fromSystem = Path.Combine(Path.GetDirectoryName(path), "System");
            string toSystem = Path.Combine(stageDirectory, "System");
            Directory.CreateDirectory(toSystem);
            CopyVerified(path, dst);
            CopyVerified(Path.Combine(fromSystem, "PEData.idx"), Path.Combine(toSystem, "PEData.idx"));
            CopyVerified(Path.Combine(fromSystem, "PEData.plf"), Path.Combine(toSystem, "PEData.plf"));
            foreach (string part in Directory.GetFiles(fromSystem, "PEData-*.plf", SearchOption.TopDirectoryOnly))
                CopyVerified(part, Path.Combine(toSystem, Path.GetFileName(part)));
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
            bool aliasUsed;
            string isolatedPath = CopyProjectInputs(project, StageDirectory, out aliasUsed);
            AliasUsed = aliasUsed;
            string cachePath = Path.Combine(StageDirectory, "symbols.aglink");
            var loader = Export<LoadProjectFn>("LoadTIAProjectSymbols");
            var writer = Export<SaveCacheFn>("SaveAGLinkSymbolsToFile");
            var release = Export<FreeRootFn>("FreeHandle");
            IntPtr root = IntPtr.Zero;
            try {
                using (var input = new AgLinkPath(isolatedPath)) {
                    int status = loader(input.Pointer, ref root, 0);
                    if (status != 0) throw new S7PlusAgLinkException("project symbol load", status);
                }
                if (root == IntPtr.Zero) throw new InvalidOperationException("AGLink symbol loader returned no root.");
                using (var output = new AgLinkPath(cachePath)) {
                    int status = writer(root, output.Pointer);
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
