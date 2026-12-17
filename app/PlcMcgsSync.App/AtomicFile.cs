using System;
using System.IO;
using System.Threading;

namespace PlcMcgsSync.App;

internal static class AtomicFile
{
    // Windows can briefly deny a rename when a reader opens either file without
    // delete sharing. Retry only the rename, never truncate or remove the target.
    internal static void Replace(string temporary, string destination)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                File.Move(temporary, destination, overwrite: true);
                return;
            }
            catch (Exception ex) when (attempt < 3 && OperatingSystem.IsWindows() &&
                ex is IOException or UnauthorizedAccessException &&
                (ex.HResult & 0xffff) is 5 or 32 or 33)
            {
                Thread.Sleep(5 << attempt);
            }
        }
    }
}
