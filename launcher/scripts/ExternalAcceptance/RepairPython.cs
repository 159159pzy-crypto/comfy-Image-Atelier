using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using Anima.Launcher.Core;

internal static partial class Acceptance
{
    private const string Module = "atelier_acceptance_probe";
    private const string Distribution = "atelier-acceptance-probe";

    private static DependencyPackage LocalWheel(string directory)
    {
        var path = Path.Combine(directory, Module + "-1.0-py3-none-any.whl");
        var prefix = Module + "-1.0.dist-info/";
        var entries = new Dictionary<string, byte[]>
        {
            [Module + "/__init__.py"] = "__version__ = '1.0'\n"u8.ToArray(),
            [prefix + "METADATA"] = Encoding.UTF8.GetBytes("Metadata-Version: 2.1\nName: " + Distribution + "\nVersion: 1.0\n\n"),
            [prefix + "WHEEL"] = "Wheel-Version: 1.0\nGenerator: atelier-offline-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n"u8.ToArray()
        };
        var rows = entries.Select(e => e.Key + ",sha256=" + Convert.ToBase64String(SHA256.HashData(e.Value))
            .TrimEnd('=').Replace('+', '-').Replace('/', '_') + "," + e.Value.Length);
        entries[prefix + "RECORD"] = Encoding.UTF8.GetBytes(string.Join("\n", rows) + "\n" + prefix + "RECORD,,\n");
        using (var archive = ZipFile.Open(path, ZipArchiveMode.Create))
            foreach (var entry in entries) { using var stream = archive.CreateEntry(entry.Key).Open(); stream.Write(entry.Value); }
        return new DependencyPackage { Name = Distribution, Version = "1.0", Kind = "wheel", Url = new Uri(path).AbsoluteUri,
            FileName = Path.GetFileName(path), Size = new FileInfo(path).Length, Sha256 = Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(path))) };
    }

    private static async Task RepairPython(LauncherConfig config, string state, CancellationToken ct)
    {
        config.RequireEnvironmentWrite();
        var prior = JsonFile.Read<InstallationPlan>(Path.Combine(state, "frozen-plan.json"));
        var backup = Safety.Under(Path.Combine(config.RuntimeRoot, "external-repair-backups"), prior.ExternalRepairBackupId);
        Check(prior.ComfyRoot == config.ComfyRoot && prior.CreateConfig().Python == config.Python
            && File.Exists(Path.Combine(backup, "manifest.json")) && Directory.Exists(Path.Combine(backup, "python")),
            "existing independent Python backup");
        var pythonRoot = ComfyUpdateCoordinator.IndependentPythonDirectory(config);
        var site = Path.Combine(pythonRoot, "Lib", "site-packages");
        var installed = Path.Combine(site, Module, "__init__.py");
        ComfyUpdateCoordinator.CheckParents(pythonRoot, installed);
        var before = await DependencyPlans.ReadEnvironmentAsync(config, ct);
        var baseline = await ImportedPipHealth.CaptureAsync(config, ct);
        Check(!DependencyPlans.Versions(before.Packages).ContainsKey(Distribution) && !Directory.Exists(Path.GetDirectoryName(installed)),
            $"missing {Distribution}, {before.Packages.Length} existing packages, {baseline.Length} pre-existing pip issues");
        var folder = Directory.CreateDirectory(Path.Combine(state, "local-wheel-" + Guid.NewGuid().ToString("N"))).FullName;
        var wheel = LocalWheel(folder);
        var plan = new ComfyDependencySnapshot(new string('a', 40), Distribution + "==1.0\n", "", [])
        {
            Resolved = true, PlanVersion = 1, ComfySourceKind = "requirements", PythonIdentity = before.Identity,
            EnvironmentPackages = before.Packages, ImportedPipBaseline = baseline, ImportedPipRoots = [Distribution], Packages = [wheel]
        };
        var receipt = Path.Combine(folder, "reviewed-plan.json");
        JsonFile.Write(receipt, plan);
        var env = new Dictionary<string, string> { ["PIP_NO_INDEX"] = "1", ["UV_OFFLINE"] = "1", ["PYTHONNOUSERSITE"] = "1",
            ["PYTHONPATH"] = "", ["PYTHONHOME"] = "", ["PIP_CONFIG_FILE"] = "NUL" };
        using var downloads = new Downloads();
        var calls = 0;
        async Task<string?> Resolve(CancellationToken token)
        {
            calls++;
            return await BundledTools.EnsureAsync("uv", Path.Combine(state, "workbench-runtime"), token);
        }
        async Task Install() => await DependencyInstallation.InstallAsync(config, JsonFile.Read<ComfyDependencySnapshot>(receipt),
            config.RuntimeRoot, downloads, env, Resolve, ct, Console.WriteLine);
        await Install();
        var script = $"import {Module} as probe; print(probe.__version__, probe.__file__)";
        var output = await Commands.Run(config.Python, ["-I", "-B", "-c", script], config.ComfyRoot, null, ct, env);
        Check(output.Trim().Equals("1.0 " + installed, StringComparison.OrdinalIgnoreCase), "real Python imported " + output.Trim());
        var timestamp = File.GetLastWriteTimeUtc(installed);
        await Install();
        var after = await DependencyPlans.ReadEnvironmentAsync(config, ct);
        Check(calls == 1 && timestamp == File.GetLastWriteTimeUtc(installed), "verified repeat without reinstall");
        Check(after.Packages.Except(before.Packages).SequenceEqual([Distribution + "==1.0"])
            && !before.Packages.Except(after.Packages).Any() && before.Gpu.SequenceEqual(after.Gpu)
            && (await ImportedPipHealth.CaptureAsync(config, ct)).SequenceEqual(baseline),
            $"only fixture added; existing packages, pip diagnostics and GPU pins unchanged: {string.Join(", ", after.Gpu)}");
    }
}
