using System;
using System.Collections.Generic;
using System.IO;

namespace TiaOpennessCollector
{
    // Stage outside the four trees consumed by the manifest reader. Publish receipt last.
    internal sealed class OutputBatch : IDisposable
    {
        private readonly string root, staging;
        private readonly List<string> changes = new List<string>();
        private bool retain;
        private readonly HashSet<string> recover = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

        internal OutputBatch(string root)
        {
            this.root = root;
            staging = Path.Combine(root, ".stage-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(staging);
        }

        internal string Stage(string relative)
        {
            changes.Add(relative);
            string path = Path.Combine(staging, relative);
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            return path;
        }

        internal void Discard(string relative)
        {
            string partial = Path.Combine(staging, relative);
            if (File.Exists(partial)) File.Delete(partial);
            changes.Remove(relative);
        }

        internal void Remove(string relative, bool preserve = false)
        {
            changes.Add(relative);
            if (preserve) recover.Add(relative);
        }

        internal void Commit()
        {
            var undo = new Stack<Action>();
            string recovery = Path.Combine(root, ".recovered-" + Guid.NewGuid().ToString("N"));
            try
            {
                foreach (string relative in changes)
                {
                    string target = Path.Combine(root, relative);
                    string staged = Path.Combine(staging, relative);
                    Isolation.RequireChild(root, target);
                    string previous = recover.Contains(relative) ? Path.Combine(recovery, relative + ".old") : staged + ".previous";
                    if (File.Exists(target))
                    {
                        Directory.CreateDirectory(Path.GetDirectoryName(previous));
                        File.Move(target, previous);
                        undo.Push(() => File.Move(previous, target));
                    }
                    if (File.Exists(staged))
                    {
                        File.Move(staged, target);
                        undo.Push(() => File.Move(target, staged));
                    }
                }
            }
            catch
            {
                while (undo.Count != 0)
                {
                    try { undo.Pop()(); }
                    catch (Exception ex) { retain = true; Console.Error.WriteLine("Rollback failed, retained " + staging + ": " + ex.Message); }
                }
                throw;
            }
        }

        public void Dispose()
        {
            if (retain) return;
            try { Directory.Delete(staging, true); }
            catch (Exception ex) { Console.Error.WriteLine("Staging retained: " + ex.Message); }
        }
    }
}
