using System.Diagnostics;
using System.Text.Json;

namespace Anima.Launcher.Core;

internal static class ImportedPython
{
    private static bool Same(string a, string b) => LauncherUpdateStore.SamePath(a, b);

    private static string? AkiPackageForExecutable(string executable)
    {
        if (!Path.IsPathFullyQualified(executable) || !Path.GetFileName(executable).Equals("python.exe", StringComparison.OrdinalIgnoreCase)) return null;
        var directory = Path.GetDirectoryName(executable)!;
        return Path.GetFileName(directory).Equals("python", StringComparison.OrdinalIgnoreCase) ? Path.GetDirectoryName(directory) : null;
    }

    // May be needed between two recovery renames while the original Python is absent.
    internal static bool IsAkiLayout(LauncherConfig config, string directory)
    {
        var package = AkiPackageForExecutable(config.Python);
        if (package is null || !Same(config.Python, Path.Combine(directory, "python.exe"))
            || !AkiPackageLayout.IsPackageForRoot(package, config.ComfyRoot)) return false;
        ComfyUpdateCoordinator.CheckParents(Path.GetPathRoot(directory)!, directory);
        if (Directory.Exists(directory)) ComfyUpdateCoordinator.RejectLink(directory);
        foreach (var sibling in Directory.EnumerateDirectories(package))
        {
            if (Same(directory, sibling)) continue;
            foreach (var candidate in new[] { sibling, Path.Combine(sibling, "ComfyUI") })
                if (!Same(config.ComfyRoot, candidate) && Inventory.IsComfyDirectory(candidate))
                    throw new InvalidOperationException("秋叶整合包中发现多个 ComfyUI，无法确认 Python 专属于所选环境。请使用只读接入。");
        }
        return true;
    }

    internal static bool IsRecoveryDirectory(LauncherConfig config, string directory)
    {
        var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(config.ComfyRoot));
        if (new[] { ".venv", "venv" }.Any(name => Same(directory, Path.Combine(root, name)) &&
            Same(config.Python, Path.Combine(directory, "Scripts", "python.exe")))) return true;
        if (!Same(config.Python, Path.Combine(directory, "python.exe"))) return false;
        return new[] { root, Path.GetDirectoryName(root)! }.Any(parent => new[] { "python_embeded", "python_embedded" }
            .Any(name => Same(directory, Path.Combine(parent, name)))) || IsAkiLayout(config, directory);
    }

    internal static async Task<string> ValidateForWriteAsync(LauncherConfig config, CancellationToken ct)
    {
        var directory = ComfyUpdateCoordinator.IndependentPythonDirectory(config);
        if (AkiPackageForExecutable(config.Python) is null) return directory;
        // Use the real initialized interpreter: a copied python.exe alone does not
        // establish where pip installs or where .pth files load dependencies from.
        const string script = """
import json, os, sys, sysconfig
real = os.path.realpath
paths = [sys.prefix, sys.base_prefix, *sysconfig.get_paths().values(), *sys.path]
print(json.dumps({"executable": real(sys.executable), "prefix": real(sys.prefix),
                  "base": real(sys.base_prefix), "paths": [real(p) for p in paths]}))
""";
        var output = await Commands.Run(config.Python, ["-I", "-B", "-c", script], directory, null, ct, timeout: TimeSpan.FromSeconds(30));
        using var document = JsonDocument.Parse(output.Trim());
        var report = document.RootElement;
        if (!Same(config.Python, report.GetProperty("executable").GetString()!) || !Same(directory, report.GetProperty("prefix").GetString()!)
            || !Same(directory, report.GetProperty("base").GetString()!))
            throw new InvalidOperationException("秋叶 Python 的解释器或安装前缀指向其他环境。请选择只读接入。");
        foreach (var value in report.GetProperty("paths").EnumerateArray())
        {
            var path = value.GetString();
            if (string.IsNullOrEmpty(path) || !Path.IsPathFullyQualified(path) || !(Same(directory, path)
                || Path.GetFullPath(path).StartsWith(Path.TrimEndingDirectorySeparator(directory) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)))
                throw new InvalidOperationException("秋叶 Python 的依赖路径位于所选整合包之外：" + path + "。请选择只读接入。");
        }
        return directory;
    }

    // Apply to all selected interpreter invocations and to uv targeting it.
    // Node install.py children inherit the same pip target and Python search order.
    internal static void BindPackageEnvironment(ProcessStartInfo info)
    {
        var executable = info.FileName;
        if (Path.GetFileNameWithoutExtension(executable).Equals("uv", StringComparison.OrdinalIgnoreCase))
        {
            var index = info.ArgumentList.IndexOf("--python");
            if (index < 0 || index + 1 >= info.ArgumentList.Count) return;
            executable = info.ArgumentList[index + 1];
        }
        var aki = AkiPackageForExecutable(executable) is { } package && AkiPackageLayout.SourceDirectory(package) is not null;
        var args = info.ArgumentList;
        var installing = args.Contains("pip") && (args.Contains("install") || args.Contains("wheel"))
            || args.Contains("ensurepip") || args.Count > 0 && Path.GetFileName(args[0]) == "install.py";
        if (!aki && !installing) return;
        // A caller's pip or uv target can redirect even an absolute venv
        // interpreter. Isolate package writes, preserving normal service launches.
        foreach (var key in new[] { "PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "PYTHONPYCACHEPREFIX", "PYTHONPLATLIBDIR",
            "VIRTUAL_ENV", "CONDA_PREFIX", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_PYTHON", "UV_TARGET", "UV_PREFIX",
            "UV_PROJECT_ENVIRONMENT", "UV_SYSTEM_PYTHON" })
            info.Environment.Remove(key);
        info.Environment["PYTHONNOUSERSITE"] = "1";
        info.Environment["PIP_USER"] = "0";
        info.Environment["PIP_CONFIG_FILE"] = OperatingSystem.IsWindows() ? "NUL" : "/dev/null";
        info.Environment["UV_NO_CONFIG"] = "1";
        info.Environment["UV_PYTHON"] = executable;
        if (!aki) return;
        info.Environment.Remove("PIP_REQUIRE_VIRTUALENV");
        var directory = Path.GetDirectoryName(executable)!;
        info.Environment.TryGetValue("PATH", out var existingPath);
        info.Environment["PATH"] = directory + Path.PathSeparator + Path.Combine(directory, "Scripts") + Path.PathSeparator + existingPath;
    }
}
