using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class AkiPythonTests
{
    public static async Task<int> Run(string work, RuntimeManifest manifest, string? sourcePython = null)
    {
        int count = 0;
        void Check(bool condition, string message)
        {
            if (!condition) throw new Exception(message);
            Console.WriteLine("PASS: " + message);
            count++;
        }
        var package = Directory.CreateDirectory(Path.Combine(work, "秋叶副本")).FullName;
        var core = Directory.CreateDirectory(Path.Combine(package, "ComfyUI")).FullName;
        File.WriteAllText(Path.Combine(package, ".app_path"), "ComfyUI");
        File.WriteAllText(Path.Combine(package, "绘世启动器.exe"), "");
        File.WriteAllText(Path.Combine(core, "main.py"), "");
        File.WriteAllText(Path.Combine(core, "folder_paths.py"), "");
        var python = Path.Combine(package, "python", "python.exe");
        var directory = Path.GetDirectoryName(python)!;
        var state = Path.Combine(work, "aki-state");
        var wheel = Path.Combine(work, "aki_fixture-1.0-py3-none-any.whl");
        // Make a relocatable ordinary CPython, including pip, without copying a user's
        // third-party packages or starting ComfyUI. An explicit source is read only.
        const string make = """
from pathlib import Path
import shutil, sys, zipfile, pip
src, dest = Path(sys.base_prefix), Path(sys.argv[1])
dest.mkdir()
for path in [src/'python.exe', *src.glob('*.dll'), *src.glob('python*.zip')]:
    shutil.copy2(path, dest/path.name)
shutil.copytree(src/'DLLs', dest/'DLLs')
shutil.copytree(src/'Lib', dest/'Lib', ignore=shutil.ignore_patterns('site-packages','test','tests','__pycache__','idlelib','turtledemo','tkinter'))
site = dest/'Lib'/'site-packages'
site.mkdir()
shutil.copytree(Path(pip.__file__).parent, site/'pip', ignore=shutil.ignore_patterns('__pycache__'))
with zipfile.ZipFile(sys.argv[2], 'w') as out:
    files = {'aki_fixture.py':'value = 42', 'aki_fixture-1.0.dist-info/METADATA':'Metadata-Version: 2.1\nName: aki-fixture\nVersion: 1.0\n',
             'aki_fixture-1.0.dist-info/WHEEL':'Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n'}
    files['aki_fixture-1.0.dist-info/RECORD'] = ''.join(k+',,\n' for k in [*files, 'aki_fixture-1.0.dist-info/RECORD'])
    for name, text in files.items(): out.writestr(name, text)
""";
        sourcePython ??= Commands.Find("python.exe") ?? throw new Exception("Python is required for the launcher fixture.");
        await Commands.Run(sourcePython, ["-I", "-B", "-c", make, directory, wheel], work, null, default);
        using var first = new TcpListener(IPAddress.Loopback, 0);
        using var second = new TcpListener(IPAddress.Loopback, 0);
        first.Start(); second.Start();
        var config = new LauncherConfig { ComfyRoot = core, Python = python, RuntimeRoot = Path.Combine(work, "aki-runtime"), ExternalEnvironmentMode = "repair",
            ComfyPort = ((IPEndPoint)first.LocalEndpoint).Port, WebPort = ((IPEndPoint)second.LocalEndpoint).Port };
        first.Stop(); second.Stop();
        Check(await ImportedPython.ValidateForWriteAsync(config, default) == directory, "ordinary Aki Python has local prefixes, import roots and install paths");
        var outside = Directory.CreateDirectory(Path.Combine(work, "outside")).FullName;
        var pth = Path.Combine(directory, "Lib", "site-packages", "external.pth");
        File.WriteAllText(pth, outside);
        try { await ImportedPython.ValidateForWriteAsync(config, default); throw new Exception("outside .pth root accepted"); }
        catch (InvalidOperationException error) when (error.Message.Contains("之外")) { Check(true, "Aki Python shared import path blocks writes"); }
        File.Delete(pth);
        var other = Directory.CreateDirectory(Path.Combine(package, "other")).FullName;
        File.WriteAllText(Path.Combine(other, "main.py"), "");
        File.WriteAllText(Path.Combine(other, "folder_paths.py"), "");
        try { await ImportedPython.ValidateForWriteAsync(config, default); throw new Exception("shared sibling Python accepted"); }
        catch (InvalidOperationException error) when (error.Message.Contains("多个")) { Check(true, "two sibling ComfyUI installations cannot claim the same Python"); }
        File.Delete(Path.Combine(other, "main.py"));
        var poison = new Dictionary<string, string> { ["PIP_TARGET"] = outside, ["PIP_PREFIX"] = outside,
            ["PIP_USER"] = "1", ["PYTHONHOME"] = outside, ["PYTHONPATH"] = outside, ["UV_TARGET"] = outside, ["UV_PREFIX"] = outside };
        var uv = Commands.Info("uv.exe", ["pip", "install", "--python", python, wheel], core, poison);
        Check(!uv.Environment.ContainsKey("UV_TARGET") && !uv.Environment.ContainsKey("UV_PREFIX") && uv.Environment["UV_PYTHON"] == python,
            "uv explicitly targeting Aki ignores inherited destination overrides");
        await Commands.Run(python, ["-B", "-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", wheel], core, null, default, poison);
        var installed = Path.Combine(directory, "Lib", "site-packages", "aki_fixture.py");
        Check(File.Exists(installed) && !Directory.EnumerateFileSystemEntries(outside).Any(), "offline pip wheel installs only inside Aki");
        if (Commands.Find("uv.exe") is { } uvExecutable)
        {
            File.Delete(installed);
            poison["UV_CACHE_DIR"] = Path.Combine(work, "uv-cache");
            await Commands.Run(uvExecutable, ["pip", "install", "--python", python, "--no-config", "--offline", "--no-index", "--no-deps",
                "--no-python-downloads", "--reinstall", "--link-mode", "copy", wheel], core, null, default, poison);
            Check(File.Exists(installed) && !Directory.EnumerateFileSystemEntries(outside).Any(), "offline uv reinstall uses the same Aki site-packages");
        }
        var frozen = manifest with { Nodes = [] };
        var plan = new InstallationPlan(JsonSerializer.Serialize(config, JsonFile.Options), core, config.RuntimeRoot, config.SelectedProfile, false, 0, 0, 0, [])
            { ExternalRepairBackupId = Guid.NewGuid().ToString("N"), ResolvedRuntime = frozen };
        var volume = DownloadDiskSpace.VolumeRoot(config.RuntimeRoot);
        var preflight = await ExternalRepairBackup.ReviewSpaceAsync(plan, new([], [new(volume, 1, null)]), default);
        Check(preflight.CanInstall && preflight.Volumes.Single().RequiredBytes == ComfyUpdateCoordinator.DirectoryBytes(directory) + 1
            && preflight.Issues.Single().Message.Contains(config.RuntimeRoot), "backup preview charges the entire Python to the backup's volume");
        var backup = await ExternalRepairBackup.EnsureAsync(plan, [], [], _ => { }, default);
        Check(File.Exists(Path.Combine(backup, "python", "Lib", "site-packages", "aki_fixture.py")), "external repair snapshot contains the installed wheel and interpreter");
        // Exercise recovery while the old interpreter has already been retired.
        var git = Commands.Find("git.exe") ?? throw new Exception("Git is required.");
        async Task<string> Git(params string[] args) => (await Commands.Run(git, args, core, null, default)).Trim();
        await Git("init");
        await Git("add", "main.py", "folder_paths.py");
        await Git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture");
        var nodeBackup = Directory.CreateDirectory(Path.Combine(config.RuntimeRoot, "node-backups", "fixture")).FullName;
        Directory.CreateDirectory(Path.Combine(nodeBackup, "nodes"));
        ComfyUpdateCoordinator.CopyDirectory(Path.Combine(backup, "python"), Path.Combine(nodeBackup, "python"), default);
        var receipt = new NodeUpdateBackup(core, python, directory, await Git("rev-parse", "HEAD"), [], nodeBackup, "restoring", DateTimeOffset.UtcNow, plan.ConfigurationJson, [], null);
        var identity = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(core.ToUpperInvariant()))).ToLowerInvariant();
        JsonFile.Write(Path.Combine(state, "node-updates", identity + ".json"), receipt);
        Directory.Move(directory, Path.Combine(work, "retired-test-python"));
        await new NodeUpdateCoordinator(state, git).RollbackAsync(config, default);
        Check(await ImportedPython.ValidateForWriteAsync(config, default) == directory &&
            (await Commands.Run(python, ["-I", "-B", "-c", "import aki_fixture;print(aki_fixture.value)"], core, null, default)).Trim() == "42",
            "node rollback restores a missing Aki Python to its recorded location and its packages load");
        return count;
    }
}
