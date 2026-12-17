using System;
using System.IO;
using System.Collections.Generic;
using Microsoft.Win32.SafeHandles;
using System.Runtime.InteropServices;
using System.Text;
using System.Linq;

namespace TiaOpennessCollector
{
    // ProjectOpenMode.Primary is not a read-only flag. Only copies created here may be opened.
    internal sealed class Isolation : IDisposable
    {
        private readonly string root;
        internal readonly FileInfo Project;

        internal string Root => root;
        internal bool Archive => Project.Extension.StartsWith(".zap", StringComparison.OrdinalIgnoreCase);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern SafeFileHandle CreateFile(string name, uint access, FileShare share, IntPtr security,
            FileMode mode, uint flags, IntPtr template);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern uint GetFinalPathNameByHandle(SafeFileHandle file, StringBuilder path, uint length, uint flags);

        private static string DisplayPath(string path)
        {
            if (path.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase)) return @"\\" + path.Substring(8);
            if (path.StartsWith(@"\\?\", StringComparison.Ordinal) && path.Length > 5 && path[5] == ':') return path.Substring(4);
            return path;
        }

        // Resolve the closest existing ancestor, including directory junctions
        // and mapped drives. Some shared folders do not expose final paths.
        internal static string Canonical(string path)
        {
            string full = Path.GetFullPath(path);
            string current = full;
            while (current != null && !Directory.Exists(current) && !File.Exists(current))
                current = Path.GetDirectoryName(current);
            if (current == null) return DisplayPath(full);
            const uint BackupSemantics = 0x02000000;
            using (var handle = CreateFile(current, 0, FileShare.ReadWrite | FileShare.Delete,
                IntPtr.Zero, FileMode.Open, BackupSemantics, IntPtr.Zero))
            {
                if (!handle.IsInvalid)
                {
                    var buffer = new StringBuilder(512);
                    uint n = GetFinalPathNameByHandle(handle, buffer, (uint)buffer.Capacity, 0);
                    if (n >= buffer.Capacity)
                    {
                        buffer.EnsureCapacity(checked((int)n + 1));
                        n = GetFinalPathNameByHandle(handle, buffer, (uint)buffer.Capacity, 0);
                    }
                    if (n > 0 && n < buffer.Capacity)
                        return Path.Combine(DisplayPath(buffer.ToString()), full.Substring(current.Length).TrimStart('\\'));
                }
            }
            return DisplayPath(full);
        }

        internal static bool SamePath(string a, string b) =>
            string.Equals(Canonical(a), Canonical(b), StringComparison.OrdinalIgnoreCase);

        private static string Prefix(string path) => Canonical(path).TrimEnd('\\') + "\\";

        internal static bool Overlaps(string first, string second)
        {
            string a = Prefix(first), b = Prefix(second);
            return a.StartsWith(b, StringComparison.OrdinalIgnoreCase) || b.StartsWith(a, StringComparison.OrdinalIgnoreCase);
        }

        internal static void RequireChild(string parent, string path)
        {
            if (!Canonical(path).StartsWith(Prefix(parent), StringComparison.OrdinalIgnoreCase))
                throw new CollectorException("UNSAFE_PATH", "Path escapes its working directory: " + path);
        }

        // Check the saved revision using metadata only, without hashing or locking PEData.
        internal static string FileRevision(string path)
        {
            var file = new FileInfo(path);
            return file.Exists ? file.Length + ":" + file.LastWriteTimeUtc.Ticks : "-";
        }

        internal static string Revision(string path)
        {
            string system = Path.Combine(Path.GetDirectoryName(path), "System");
            if (Path.GetExtension(path).StartsWith(".zap", StringComparison.OrdinalIgnoreCase)) return FileRevision(path);
            return string.Join("|", new[] { path, Path.Combine(system, "PEData.plf"), Path.Combine(system, "PEData.idx") }
                .Select(FileRevision));
        }

        internal Isolation(string project)
        {
            var source = new FileInfo(project);
            string configured = Environment.GetEnvironmentVariable("TIA_SNAPSHOT_DIR");
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            var candidates = new[] { configured, Path.Combine(Path.GetTempPath(), "TiaOpennessCollector"),
                string.IsNullOrEmpty(local) ? null : Path.Combine(local, "TiaOpennessCollector", "Snapshots") };
            bool archive = source.Extension.StartsWith(".zap", StringComparison.OrdinalIgnoreCase);
            foreach (string candidate in candidates.Where(p => !string.IsNullOrWhiteSpace(p)))
            {
                string proposed = Path.Combine(Path.GetFullPath(candidate), Guid.NewGuid().ToString("N"));
                if (!archive && Overlaps(proposed, source.DirectoryName)) continue;
                try { root = Directory.CreateDirectory(proposed).FullName; break; }
                catch (Exception ex) when (ex is IOException || ex is UnauthorizedAccessException)
                { Console.Error.WriteLine("Snapshot directory: " + ex.Message); }
            }
            if (root == null) throw new CollectorException("UNSAFE_PATH", "No writable snapshot location outside the project.");
            string destination = Path.Combine(root, "input");
            Project = new FileInfo(Path.Combine(destination, source.Name));
            try
            {
                if (archive)
                {
                    Directory.CreateDirectory(destination);
                    File.Copy(source.FullName, Project.FullName);
                    Project.IsReadOnly = false;
                }
                else CopyTree(source.Directory, destination, new HashSet<string>(StringComparer.OrdinalIgnoreCase));
                if (!Project.Exists) throw new IOException("Missing isolated project.");
            }
            catch { Dispose(); throw; }
        }

        // Copy bytes into ordinary files. Never recreate a junction inside the
        // working copy that would give a headless editor access to its target.
        private void CopyTree(DirectoryInfo source, string destination, HashSet<string> ancestors)
        {
            var origin = Canonical(source.FullName);
            if (!ancestors.Add(origin) || Overlaps(origin, root))
                throw new CollectorException("UNSAFE_PATH", "Recursive snapshot: " + source.FullName);
            Directory.CreateDirectory(destination);
            foreach (var entry in source.EnumerateFileSystemInfos())
            {
                string target = Path.Combine(destination, entry.Name);
                if (entry is DirectoryInfo child) CopyTree(child, target, ancestors);
                else
                {
                    File.Copy(entry.FullName, target);
                    var copy = new FileInfo(target);
                    if (copy.IsReadOnly) copy.IsReadOnly = false;
                }
            }
            ancestors.Remove(origin);
        }

        public void Dispose()
        {
            try { if (Directory.Exists(root)) Directory.Delete(root, true); }
            catch (Exception ex) { Console.Error.WriteLine("Isolated copy retained: " + root + " " + ex.Message); }
        }
    }
}
