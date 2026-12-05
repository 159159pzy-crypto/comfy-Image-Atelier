using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

/// <summary>Version constraints for a new managed environment and its resumable install.</summary>
public static class ManagedRuntimeBaseline
{
    internal static readonly string[] GpuPackages = ["torch", "torchvision", "torchaudio"];

    public static string[] GpuConstraints(RuntimeManifest runtime) => runtime.PythonConstraints
        .Where(pin => GpuPackages.Contains(pin.Split("==", 2)[0], StringComparer.OrdinalIgnoreCase)).ToArray();

    internal static string PackageVersion(RuntimeManifest runtime, string package, string legacyVersion) =>
        DependencyPlans.Versions(GpuConstraints(runtime)).GetValueOrDefault(package, legacyVersion);

    internal static string[] ExistingBootstrap(LauncherConfig config, RuntimeManifest runtime, IEnumerable<string> installed)
    {
        if (!config.ManagedComfy || config.HasIsolatedWorkbench || runtime.BootstrapConstraints is not { } bootstrap
            || !File.Exists(Path.Combine(config.ComfyRoot, ".anima-revision.json"))) return [];
        var gpu = DependencyPlans.Versions(GpuConstraints(runtime));
        if (gpu.Count != GpuPackages.Length) return [];
        var versions = DependencyPlans.Versions(installed);
        if (gpu.Any(pair => !versions.TryGetValue(pair.Key, out var actual) || actual != pair.Value)) return [];
        // A user may independently upgrade a bootstrap package. Preserve its
        // current version. Missing packages may be restored to this exact baseline.
        return bootstrap.Select(pin =>
        {
            var package = pin.Split("==", 2)[0];
            return versions.TryGetValue(package, out var actual) ? package + "==" + actual : pin;
        }).ToArray();
    }

    internal static void Validate(RuntimeManifest runtime)
    {
        if (runtime.ManagedBaseConstraints is not null && runtime.BootstrapConstraints is null)
            throw new InvalidDataException("受管依赖基线缺少固定的引导依赖。");
        if (runtime.BootstrapConstraints is not { } bootstrap) return; // Historical manifests did not lock these tools.
        if (bootstrap.Length == 0 || bootstrap.Any(pin => !Regex.IsMatch(pin, @"^[a-z0-9][a-z0-9.-]*==[A-Za-z0-9.+!-]+$")))
            throw new InvalidDataException("受管环境的引导依赖必须使用明确版本。");
        var versions = DependencyPlans.Versions(bootstrap);
        var packages = DependencyPlans.Versions(runtime.PythonConstraints);
        if (versions.Count != bootstrap.Length || versions.Keys.Any(GpuPackages.Contains)
            || versions.Any(pair => !packages.TryGetValue(pair.Key, out var value) || value != pair.Value))
            throw new InvalidDataException("受管环境的引导依赖与运行时约束不一致。");
        if (runtime.ManagedBaseConstraints is not { } baseConstraints) return;
        if (baseConstraints.Length == 0 || baseConstraints.Any(pin => !Regex.IsMatch(pin, @"^[a-z0-9][a-z0-9.-]*==[A-Za-z0-9.+!-]+$")))
            throw new InvalidDataException("受管环境的基础依赖必须使用明确版本。");
        var basePins = DependencyPlans.Versions(baseConstraints);
        if (basePins.Count != baseConstraints.Length || !basePins.ContainsKey("pip")
            || DependencyPlans.Versions(GpuConstraints(runtime).Concat(bootstrap))
                .Any(pair => !basePins.TryGetValue(pair.Key, out var value) || value != pair.Value))
            throw new InvalidDataException("受管环境的基础依赖必须保留固定的 GPU、pip 和引导依赖版本。");
    }

    internal static bool SameConstraints(IEnumerable<string>? left, IEnumerable<string>? right) =>
        (left ?? []).Order(StringComparer.Ordinal).SequenceEqual((right ?? []).Order(StringComparer.Ordinal));

    internal static string[] CombineConstraints(IEnumerable<string> pins) => DependencyPlans.Versions(pins)
        .OrderBy(pair => pair.Key, StringComparer.Ordinal).Select(pair => $"{pair.Key}=={pair.Value}").ToArray();

    internal static void RequireVersions(IEnumerable<string> expected, IEnumerable<string> current, bool allowMissing, string description)
    {
        var expectedVersions = DependencyPlans.Versions(expected);
        var actualVersions = DependencyPlans.Versions(current);
        var differences = expectedVersions.Where(pair => actualVersions.TryGetValue(pair.Key, out var version)
            ? !string.Equals(version, pair.Value, StringComparison.OrdinalIgnoreCase) : !allowMissing)
            .Select(pair => $"{pair.Key} {actualVersions.GetValueOrDefault(pair.Key, "未安装")}（计划 {pair.Value}）").ToArray();
        if (differences.Length > 0)
            throw new InstallationPlanChangedException(description + "：" + string.Join("、", differences));
    }
}
