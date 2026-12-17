using System;
using System.IO;
using System.Text;
using System.Runtime.InteropServices;

internal static class AgLinkProbe
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool SetDllDirectory(string path);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_LoadTIAProjectSymbols(string path, out IntPtr root, uint options);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_LoadAGLinkSymbolsFromFile(string path, out IntPtr root);

    [DllImport("AGLink40.dll", ExactSpelling = true, CharSet = CharSet.Ansi, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_SaveAGLinkSymbolsToFile(IntPtr root, string path);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_GetChildCount(IntPtr root, out uint count);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_Symbolic_FreeHandle(IntPtr root);

    [DllImport("AGLink40.dll", ExactSpelling = true, CallingConvention = CallingConvention.StdCall)]
    private static extern uint AGL_GetErrorCodeName(uint code, out IntPtr name);

    private static string StatusName(uint code)
    {
        IntPtr name;
        return AGL_GetErrorCodeName(code, out name) == 0 && name != IntPtr.Zero
            ? Marshal.PtrToStringAnsi(name)
            : "(unnamed)";
    }

    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern uint GetShortPathName(string path, StringBuilder result, int capacity);

    // The vendor uses ANSI filenames. Keep all filesystem work in Unicode,
    // then pass an 8.3 path or a path relative to the private job folder.
    static string AnsiPath(string file)
    {
        string parent = Path.GetDirectoryName(file), leaf = Path.GetFileName(file);
        var shortName = new StringBuilder(32768);
        uint size = GetShortPathName(parent, shortName, shortName.Capacity);
        string candidate = size > 0 && size < shortName.Capacity ? Path.Combine(shortName.ToString(), leaf) : file;
        if (Encoding.Default.GetString(Encoding.Default.GetBytes(candidate)) == candidate) return candidate;
        string current = Environment.CurrentDirectory.TrimEnd('\\') + "\\";
        if (file.StartsWith(current, StringComparison.OrdinalIgnoreCase))
        {
            string relative = file.Substring(current.Length);
            if (Encoding.Default.GetString(Encoding.Default.GetBytes(relative)) == relative) return relative;
        }
        throw new IOException("AGLink requires an ANSI-compatible working directory.");
    }

    static int Main(string[] args)
    {
        if (args.Length != 5 || (args[0] != "project" && args[0] != "cache"))
        {
            Console.Error.WriteLine("Usage: AgLinkProbe.exe project|cache <dll-dir> <input> <output> <options>");
            return 2;
        }

        string input = Path.GetFullPath(args[2]);
        string output = Path.GetFullPath(args[3]);
        if (!File.Exists(input) || File.Exists(output) || Directory.Exists(output) ||
            !SetDllDirectory(Path.GetFullPath(args[1])))
            throw new IOException("Input/DLL directory missing or output exists.");

        IntPtr root;
        uint status;
        uint options = UInt32.Parse(args[4]);
        Console.WriteLine("mode={0} input={1} options={2}", args[0], input, options);
        Environment.CurrentDirectory = Path.GetDirectoryName(input);
        if (args[0] == "project")
            status = AGL_Symbolic_LoadTIAProjectSymbols(AnsiPath(input), out root, options);
        else
            status = AGL_Symbolic_LoadAGLinkSymbolsFromFile(AnsiPath(input), out root);
        try
        {
            Console.WriteLine("load=0x{0:X8} root_nonnull={1} name={2}", status, root != IntPtr.Zero, StatusName(status));
            if (status != 0 || root == IntPtr.Zero)
                return 3;
            uint children;
            uint childStatus = AGL_Symbolic_GetChildCount(root, out children);
            Console.WriteLine("child_count=0x{0:X8} count={1}", childStatus, children);
            if (childStatus != 0 || children == 0 || File.Exists(output) || Directory.Exists(output))
                return 4;
            Environment.CurrentDirectory = Path.GetDirectoryName(output);
            uint saveStatus = AGL_Symbolic_SaveAGLinkSymbolsToFile(root, AnsiPath(output));
            FileInfo saveFile = new FileInfo(output);
            Console.WriteLine("save=0x{0:X8} output_exists={1} output_bytes={2}",
                saveStatus, saveFile.Exists, saveFile.Exists ? saveFile.Length : 0);
            if (saveStatus != 0 || !saveFile.Exists || saveFile.Length == 0)
                return 4;
        }
        finally
        {
            if (root != IntPtr.Zero)
            {
                uint freed = AGL_Symbolic_FreeHandle(root);
                Console.WriteLine("free=0x{0:X8}", freed);
                if (freed != 0) throw new InvalidDataException("AGLink cache release failed");
            }
        }
        return 0;
    }
}
