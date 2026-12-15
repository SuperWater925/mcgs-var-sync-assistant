using System;
using System.IO;
using System.Linq;

namespace TiaOpennessCollector
{
    // ProjectOpenMode.Primary is not a read-only flag. Only copies created here may be opened.
    internal sealed class Isolation : IDisposable
    {
        private readonly string root;
        internal readonly FileInfo Project;

        internal static bool Overlaps(string first, string second)
        {
            string a = Path.GetFullPath(first).TrimEnd('\\') + "\\";
            string b = Path.GetFullPath(second).TrimEnd('\\') + "\\";
            return a.StartsWith(b, StringComparison.OrdinalIgnoreCase) || b.StartsWith(a, StringComparison.OrdinalIgnoreCase);
        }

        internal static void RejectLinks(string path)
        {
            for (var folder = new DirectoryInfo(path); folder != null; folder = folder.Parent)
                if (folder.Exists && (folder.Attributes & FileAttributes.ReparsePoint) != 0)
                    throw new CollectorException("UNSAFE_PATH", "Linked directory: " + folder.FullName);
        }

        // Check the saved revision using metadata only, without hashing or locking PEData.
        internal static string Revision(string path)
        {
            string system = Path.Combine(Path.GetDirectoryName(path), "System");
            return string.Join("|", new[] { path, Path.Combine(system, "PEData.plf"), Path.Combine(system, "PEData.idx") }
                .Select(p => new FileInfo(p)).Select(f => f.Exists ? f.Length + ":" + f.LastWriteTimeUtc.Ticks : "-"));
        }

        internal Isolation(string project)
        {
            var source = new FileInfo(project);
            if (!File.Exists(Path.Combine(source.DirectoryName, "System", "PEData.plf")))
                throw new CollectorException("PROJECT_INCOMPLETE", "Missing System/PEData.plf.");
            string parent = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, ".snapshots");
            if (Overlaps(parent, source.DirectoryName)) throw new CollectorException("UNSAFE_PATH", parent);
            RejectLinks(parent);
            RejectLinks(source.DirectoryName);
            root = Path.Combine(parent, Guid.NewGuid().ToString("N"));
            string destination = Path.Combine(root, source.Directory.Name);
            Project = new FileInfo(Path.Combine(destination, source.Name));
            try
            {
                CopyTree(source.Directory, destination);
                if (!Project.Exists) throw new IOException("Missing isolated project.");
            }
            catch { Dispose(); throw; }
        }

        private static void CopyTree(DirectoryInfo source, string destination)
        {
            Directory.CreateDirectory(destination);
            foreach (var entry in source.EnumerateFileSystemInfos())
            {
                if ((entry.Attributes & FileAttributes.ReparsePoint) != 0)
                    throw new CollectorException("UNSAFE_PATH", "Linked project entry: " + entry.FullName);
                string target = Path.Combine(destination, entry.Name);
                if (entry is DirectoryInfo child) CopyTree(child, target);
                else File.Copy(entry.FullName, target);
            }
        }

        public void Dispose()
        {
            try { if (Directory.Exists(root)) Directory.Delete(root, true); }
            catch (Exception ex) { Console.Error.WriteLine("Isolated copy retained: " + root + " " + ex.Message); }
        }
    }
}
