using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

internal static class ImportedPipHealth
{
    private const string Name = @"[a-zA-Z0-9][a-zA-Z0-9._-]*";
    private static readonly Regex PipIssue = new(@"^(?<owner>" + Name + @") \S+ (?:requires (?<dependency>" + Name
        + @"), which is not installed\.|has requirement .+, but you have (?<dependency>" + Name
        + @") \S+\.|is not supported on this platform\.?)$", RegexOptions.CultureInvariant);

    internal static Task<string[]> CaptureAsync(LauncherConfig config, CancellationToken ct) =>
        ReadCheckAsync(config, ["-I", "-B", "-m", "pip", "check"], ct);

    internal static Task<string[]> FromRepairBackupAsync(LauncherConfig config, string backup, CancellationToken ct)
    {
        // Read the verified pre-repair snapshot even when upgrading a half-finished
        // install from an older launcher. Python -S never executes the backup's .pth
        // startup hooks. pip reads distributions from this one site-packages tree.
        const string script = """
import os, runpy, sys
site = sys.argv[1]
sys.path[:] = [site] + [p for p in sys.path if p and os.path.basename(p).lower() not in ('site-packages', 'dist-packages')]
sys.argv = ['pip', 'check']
runpy.run_module('pip', run_name='__main__')
""";
        var site = Path.Combine(backup, "python", "Lib", "site-packages");
        if (!File.Exists(Path.Combine(site, "pip", "__init__.py"))) return Task.FromResult(Array.Empty<string>());
        return ReadCheckAsync(config, ["-I", "-B", "-S", "-c", script, site], ct);
    }

    private static async Task<string[]> ReadCheckAsync(LauncherConfig config, string[] arguments, CancellationToken ct)
    {
        try
        {
            await Commands.Run(config.Python, arguments, config.ComfyRoot, null, ct, timeout: TimeSpan.FromMinutes(2));
            return [];
        }
        catch (CommandFailureException error) when (error.ExitCode == 1 && string.IsNullOrWhiteSpace(error.StandardError))
        {
            var issues = error.StandardOutput.Split(['\n', '\r'], StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            if (issues.Length == 0 || issues.Any(line => !PipIssue.IsMatch(line))) throw;
            return issues.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToArray();
        }
    }

    internal static async Task ValidateAsync(LauncherConfig config, ComfyDependencySnapshot plan, CancellationToken ct, Action<string>? log = null,
        IDictionary<string, string>? environment = null)
    {
        if (config.ExternalEnvironmentMode != "repair" || plan.ImportedPipBaseline is null || plan.ImportedPipRoots is null)
        {
            await Commands.Run(config.Python, ["-m", "pip", "check"], config.ComfyRoot, log, ct, environment);
            return;
        }
        var actual = await CaptureAsync(config, ct);
        if (actual.Length == 0) return;
        var roots = plan.ImportedPipRoots.Concat(plan.Packages.Select(package => package.Name));
        if (plan.EnvironmentPackages.Length > 0)
        {
            var original = DependencyPlans.Versions(plan.EnvironmentPackages);
            var installed = DependencyPlans.Versions(await DependencyPlans.InventoryAsync(config, ct));
            roots = roots.Concat(installed.Keys.Union(original.Keys)
                .Where(name => installed.GetValueOrDefault(name) != original.GetValueOrDefault(name)));
        }
        var scope = (await WorkbenchDependencies.PipScopeAsync(config, roots, ct)).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var baseline = plan.ImportedPipBaseline.ToHashSet(StringComparer.Ordinal);
        var blocking = new List<string>();
        foreach (var line in actual)
        {
            var matched = PipIssue.Match(line);
            bool Selected(string field) => matched.Groups[field].Success && scope.Contains(ComfyDependencyResolver.NormalizeName(matched.Groups[field].Value));
            if (!baseline.Contains(line) || Selected("owner") || Selected("dependency")) blocking.Add(line);
            else log?.Invoke("原环境已有的其他插件依赖问题：" + line);
        }
        if (blocking.Count > 0) throw new InvalidOperationException("安装后发现新增问题或本次所选依赖仍有冲突：\n" + string.Join("\n", blocking));
    }
}
