"""Windows standard I/O bridge between the Store app and the Python adapter."""

import os
from pathlib import Path
import subprocess

_SHIM = r"""
using System;
using System.Diagnostics;
using System.Linq;
using System.IO;
using System.Text;
using System.Threading.Tasks;
class Shim {
    // Windows CreateProcess command-line quoting.
    static string Quote(string value) {
        var result = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in value) {
            if (c == '\\') { slashes++; continue; }
            if (c == '"') {
                result.Append('\\', 2 * slashes + 1);
                result.Append(c);
            } else {
                result.Append('\\', slashes);
                result.Append(c);
            }
            slashes = 0;
        }
        result.Append('\\', 2 * slashes);
        result.Append('"');
        return result.ToString();
    }
    static void Pump(Stream from, Stream to) {
        byte[] bytes = new byte[8192];
        int length;
        while ((length = from.Read(bytes, 0, bytes.Length)) > 0) {
            to.Write(bytes, 0, length);
            to.Flush();
        }
    }
    static int Main(string[] args) {
        var pi = new ProcessStartInfo {
            FileName = Environment.GetEnvironmentVariable("HANDOFF_PYTHON"),
            Arguments = String.Join(" ", new[] {
                "-E", "-s", Quote(Environment.GetEnvironmentVariable("HANDOFF_ADAPTER"))
            }.Concat(args.Select(Quote))),
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        using (var child = Process.Start(pi)) {
            var input = Task.Run(() => {
                try { Pump(Console.OpenStandardInput(), child.StandardInput.BaseStream); }
                catch (System.IO.IOException) { }
                finally { child.StandardInput.Close(); }
            });
            var output = Task.Run(() => Pump(child.StandardOutput.BaseStream, Console.OpenStandardOutput()));
            var error = Task.Run(() => Pump(child.StandardError.BaseStream, Console.OpenStandardError()));
            child.WaitForExit();
            Task.WaitAll(output, error);
            return child.ExitCode;
        }
    }
}
"""


def make_shim(directory):
    source = directory / "shim.cs"
    target = directory / "codex.exe"
    source.write_text(_SHIM, encoding="utf-8")
    compiler = (
        Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    )
    subprocess.run(
        [str(compiler), "/nologo", "/target:exe", "/out:" + str(target), str(source)],
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True,
    )
    return target


# No shell or model process receives the credential via its environment.
_READER = r"""
using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;
class Reader {
    static int Main(string[] args) {
        var file = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "access.dat");
        try {
            if (args.Length == 1 && args[0] == "--store") {
                if (!Console.IsInputRedirected) return 1;
                var key = Console.In.ReadToEnd();
                if (!System.Text.RegularExpressions.Regex.IsMatch(key, @"\A[A-Za-z0-9._-]{16,256}\z")) return 2;
                var data = ProtectedData.Protect(Encoding.ASCII.GetBytes(key), null, DataProtectionScope.CurrentUser);
                using (var stream = new FileStream(file, FileMode.CreateNew, FileAccess.Write))
                    stream.Write(data, 0, data.Length);
                return 0;
            }
            if (args.Length != 0 || !Console.IsOutputRedirected) return 3;
            var saved = ProtectedData.Unprotect(File.ReadAllBytes(file), null, DataProtectionScope.CurrentUser);
            Console.WriteLine(Encoding.ASCII.GetString(saved));
            return 0;
        } catch { return 4; }
    }
}
"""


def make_reader(directory, key):
    source = directory / "reader.cs"
    target = directory / "reader.exe"
    source.write_text(_READER, encoding="utf-8")
    compiler = (
        Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    )
    subprocess.run(
        [
            str(compiler),
            "/nologo",
            "/target:exe",
            "/r:System.Security.dll",
            "/out:" + str(target),
            str(source),
        ],
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        capture_output=True,
    )
    subprocess.run(
        [target, "--store"],
        input=key.encode("ascii"),
        capture_output=True,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        timeout=10,
    )
    return target
