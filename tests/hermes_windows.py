"""Run the real -ReadBack command on Windows. Only synthetic data and local programs."""
import concurrent.futures
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

SCRIPT = Path(__file__).resolve().parents[1] / 'machines/windows/Export-HermesRestore.ps1'

# Native children matter here. In particular, a child can keep the output pipe open
# after the process whose exit code PowerShell reads has already exited.
FAKE = r"""
using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Threading;

class Fixture {
    static string root = Environment.GetEnvironmentVariable("CASE_DIR");
    static string mode = Path.GetFileName(root);
    static string FileAt(string name) { return Path.Combine(root, name); }
    static void Record(string step) { File.AppendAllText(FileAt("events"), step + "\n"); }

    static void Stall() {
        using (var held = File.Open(FileAt("alive"), FileMode.Create, FileAccess.Write, FileShare.None)) {
            Console.WriteLine("FIXTURE_OUTPUT");
            Console.Error.WriteLine("FIXTURE_ERROR");
            Thread.Sleep(120000); // Independent backstop for a failed test.
        }
    }

    static int Main(string[] args) {
        string self = Process.GetCurrentProcess().MainModule.FileName;
        string tool = Path.GetFileNameWithoutExtension(self);
        string last = args[args.Length-1];
        if (last == "child") { Stall(); return 0; }
        if (tool == "git") {
            // Empty export isolates the transport from git, LFS and encryption.
            if (args[0] == "ls-remote") Console.WriteLine(new string('a',40) + "\trefs/heads/main");
            if (Array.IndexOf(args, "clone") >= 0) {
                Record("clone");
                Directory.CreateDirectory(last);
                File.WriteAllText(Path.Combine(last, "manifest.json"), "{\"schema_version\":3,\"components\":{}}");
            }
            if (Array.IndexOf(args, "rev-parse") >= 0) Console.WriteLine(new string('a',40));
            return 0;
        }
        if (tool == "scp") {
            Record("copy");
            if (mode == "copy" && !File.Exists(FileAt("alive"))) Stall();
            using (var hash = SHA256.Create()) {
                byte[] bytes = hash.ComputeHash(File.ReadAllBytes("EXPORT.json"));
                File.WriteAllText(FileAt("digest"), BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant());
            }
        } else if (last.EndsWith("--import-prepare")) {
            Record("prepare");
            Console.WriteLine("  age1" + new string('q',58));
        } else if (last.Contains("mktemp")) {
            Record("mktemp");
            Console.WriteLine("/tmp/hermes-read-back.Abcdef0123");
        } else if (last.StartsWith("mkdir ")) {
            Record("mkdir");
            if (mode == "stdin") {
                if (Console.In.Read() != -1) return 1;
                Record("eof");
            }
            if (mode == "stuck") Stall();
            if (mode == "child") {
                Process.Start(new ProcessStartInfo(self, "child") { UseShellExecute = false });
            }
        } else if (last.EndsWith("--target scratch")) {
            Record("compare");
            Console.WriteLine("  Export SHA-256       " + File.ReadAllText(FileAt("digest")) +
                              " (compare with what Export-HermesRestore.ps1 printed)");
            Console.WriteLine("  Read back            3 files, 0 links and 1 databases, exactly as backed up");
        } else if (last.StartsWith("rm -f ")) {
            Record("cleanup");
            if (mode == "cleanup") Stall();
        } else return 2;
        return 0;
    }
}
"""


def exercise(folder):
    folder.mkdir()
    (folder / 'events').touch()
    identity = folder / 'placeholder'
    identity.touch()
    env = dict(os.environ, CASE_DIR=str(folder), PATH=str(folder.parent) + os.pathsep + os.environ['PATH'],
               TEMP=str(folder), TMP=str(folder))
    args = ['pwsh', '-NoProfile', '-NonInteractive', '-File', str(SCRIPT), '-ReadBack',
            '-Server', 'fixture', '-Repository', 'j3w1/fixture', '-Identity', str(identity), '-Url', 'file:///fixture']
    # Leave the input pipe OPEN. communicate() would inadvertently supply EOF.
    with (folder / 'console').open('w') as output, subprocess.Popen(
            args, env=env, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT) as pc:
        try:
            code = pc.wait(timeout=95)
        except subprocess.TimeoutExpired:
            pc.kill()
            events = (folder / 'events').read_text().splitlines()
            raise AssertionError(f'outer timeout after {events}') from None
    events = (folder / 'events').read_text().splitlines()
    out = (folder / 'console').read_text(encoding='utf-8')
    if 'mkdir' not in events:
        step = next((s for s in out.splitlines() if s.startswith('FAILED at:')), 'no result')
        raise AssertionError(f'fixture did not reach mkdir: exit {code}, {step}, {events}')
    assert 'FIXTURE_' not in out, 'raw transport output appeared'
    assert 'mkdir' in events and events[-1] == 'cleanup', events
    if folder.name == 'stdin':
        assert 'eof' in events, events
    else:
        # Opening this file fails if the deliberately stuck process still owns it.
        with (folder / 'alive').open('rb'):
            pass
    if folder.name in ('child', 'stuck'):
        assert code == 1 and 'timed out' in out and 'FAILED at: copying to the server' in out, events
        assert 'copy' not in events and 'PASSED' not in out
    else:
        assert code == 0 and 'PASSED: 3 files read back and compared' in out, events
        if folder.name == 'copy':
            assert events.count('copy') == 2 and 'Trying file 1 again in 5 seconds' in out
        if folder.name == 'cleanup':
            assert 'could not confirm' in out.lower()
    assert 'Making a folder on the server' in out
    if 'compare' in events:
        assert 'The server is comparing' in out


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        src = root / 'fixture.cs'
        src.write_text(FAKE)
        compiler = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
        subprocess.run([compiler, '/nologo', '/out:' + str(root / 'ssh.exe'), str(src)], check=True)
        for tool in ('scp', 'git', 'age'):
            shutil.copyfile(root / 'ssh.exe', root / (tool + '.exe'))
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            cases = {pool.submit(exercise, root / name): name for name in ('stdin', 'stuck', 'child', 'copy', 'cleanup')}
            failed = []
            for future in concurrent.futures.as_completed(cases):
                name = cases[future]
                if future.exception():
                    failed.append(name)
                    print(name, type(future.exception()).__name__, str(future.exception()), flush=True)
                else:
                    print(name, 'passed', flush=True)
            if failed:
                raise SystemExit('Failed Windows cases: ' + ', '.join(failed))
