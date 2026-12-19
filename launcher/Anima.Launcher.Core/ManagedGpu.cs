namespace Anima.Launcher.Core;

/// <summary>Only a new managed root takes the current GPU preset.
/// A resumed install can add nodes while retaining the originally reviewed wheels.</summary>
internal static class ManagedGpu
{
    private static readonly string[] Names = ["torch", "torchvision", "torchaudio"];

    private static bool IsGpuPin(string line) =>
        Names.Contains(line.Split("==", 2)[0], StringComparer.OrdinalIgnoreCase);

    private static Dictionary<string, string> Pins(IEnumerable<string> lines) =>
        DependencyPlans.Versions(lines.Where(IsGpuPin));

    private static InvalidOperationException UnknownGpu(string name) => new(
        $"无法确认当前环境的 PyTorch 组件 {name} 版本，已停止操作。请核对 Python 路径，或用原环境的安装方式修复后重试。");

    public static async Task VerifyInstalledAsync(LauncherConfig config, string[] gpu, bool requireTorch, CancellationToken ct)
    {
        var actual = Pins(gpu);
        if (requireTorch && !actual.ContainsKey("torch")) throw UnknownGpu("torch");
        foreach (var (name, version) in actual)
            if (string.IsNullOrWhiteSpace(version) || version == "None") throw UnknownGpu(name);
        if (actual.Count == Names.Length) return;

        // Explicit repair may fill a genuinely absent module. Do not treat a
        // surviving installation with missing metadata as an empty environment.
        var file = Path.Combine(config.ComfyRoot, ".anima-constraints.txt");
        if (File.Exists(file))
            foreach (var name in Pins(File.ReadLines(file)).Keys)
                if (!actual.ContainsKey(name)) throw UnknownGpu(name);
        const string probe = "import importlib.util as u, sys; print(','.join(n for n in sys.argv[1:] if u.find_spec(n) is not None))";
        var found = await Commands.Run(config.Python, ["-B", "-c", probe, .. Names.Where(n => !actual.ContainsKey(n))],
            config.ComfyRoot, null, ct, timeout: TimeSpan.FromSeconds(30));
        if (!string.IsNullOrWhiteSpace(found)) throw UnknownGpu(found.Trim());
    }

    public static async Task<string> InstalledPinsAsync(LauncherConfig config, bool requireTorch, CancellationToken ct)
    {
        var (_, _, gpu) = await DependencyPlans.ReadEnvironmentAsync(config, ct);
        await VerifyInstalledAsync(config, gpu, requireTorch, ct);
        return string.Join('\n', gpu);
    }

    public static void CheckTargets(ComfyDependencySnapshot snapshot, IEnumerable<string> gpu)
    {
        var locked = Pins(snapshot.Constraints);
        var installed = Pins(gpu);
        foreach (var (name, version) in installed)
            if (locked.GetValueOrDefault(name) != version || snapshot.Packages.Any(package =>
                    ComfyDependencyResolver.NormalizeName(package.Name) == name && package.Version != version))
                throw new InvalidDataException($"固定依赖计划与已安装的 {name} 版本不同，已保留原环境。请重新检查依赖。");
    }

    public static void RequireSamePins(IEnumerable<string> left, IEnumerable<string> right)
    {
        var a = Pins(left);
        var b = Pins(right);
        if (a.Count != b.Count || a.Any(p => b.GetValueOrDefault(p.Key) != p.Value))
            throw new InvalidDataException("续装记录中的 GPU 组件版本不一致，请恢复原安装计划或导入已有环境。");
    }

    public static RuntimeManifest Retain(RuntimeManifest current, RuntimeManifest saved) => current with
    {
        TorchIndex = saved.TorchIndex,
        TorchVersion = saved.TorchVersion,
        TorchVisionVersion = saved.TorchVisionVersion,
        TorchAudioVersion = saved.TorchAudioVersion,
        TorchWheels = saved.TorchWheels,
        PythonConstraints = [.. current.PythonConstraints.Where(line => !IsGpuPin(line)), .. saved.PythonConstraints.Where(IsGpuPin)],
    };

    public static void CheckDestination(string root, RuntimeManifest runtime)
    {
        // A reviewed plan may be reopened against a changed or restored directory.
        // Verify the old pins before starting Python or replacing any constraints.
        var expected = Pins(runtime.PythonConstraints);
        var file = Path.Combine(root, ".anima-constraints.txt");
        if (File.Exists(file))
        {
            var previous = Pins(File.ReadLines(file));
            if (previous.Any(p => expected.GetValueOrDefault(p.Key) != p.Value))
                throw new InvalidDataException("目录原有的 GPU 锁定版本与计划不符，已停止续装。请检查原环境。");
        }
        var site = Path.Combine(root, ".venv", "Lib", "site-packages");
        if (!Directory.Exists(site)) return;
        foreach (var name in Names)
        {
            var metadata = Directory.GetDirectories(site, name + "-*.dist-info");
            if (metadata.Length == 0)
            {
                if (Directory.Exists(Path.Combine(site, name)))
                    throw new InvalidDataException($"无法核对已安装的 {name} 版本，已停止续装。请先核对原环境。");
                continue;
            }
            var path = Path.Combine(metadata[0], "METADATA");
            if (metadata.Length != 1 || !File.Exists(path))
                throw new InvalidDataException($"目录中的 {name} 安装记录不完整或存在多份，已停止续装。");
            var versions = File.ReadLines(path).TakeWhile(line => line.Length > 0)
                .Where(line => line.StartsWith("Version:", StringComparison.OrdinalIgnoreCase))
                .Select(line => line["Version:".Length..].Trim()).ToArray();
            if (versions.Length != 1 || versions[0] != expected.GetValueOrDefault(name))
                throw new InvalidDataException($"已安装的 {name} 与续装计划不同，已保留原环境。请核对后重试。");
        }
    }

    public static void CheckPreset(RuntimeManifest runtime, ComfyDependencySnapshot? dependencies)
    {
        if (dependencies is not null) RequireSamePins(runtime.PythonConstraints, dependencies.Constraints);
        var expected = Pins(runtime.PythonConstraints);
        var wheels = runtime.TorchWheels;
        if (expected.Count != Names.Length || wheels.Length != Names.Length ||
            !Names.All(name => wheels.Count(w => w.Id == name) == 1))
            throw new InvalidDataException("续装记录缺少完整的 GPU 组件，已保留原目录，请核对安装计划。");

        var versions = new[] { runtime.TorchVersion, runtime.TorchVisionVersion, runtime.TorchAudioVersion };
        var index = runtime.TorchIndex.TrimEnd('/');
        var build = index.Split('/')[^1];
        foreach (var (name, version) in Names.Zip(versions))
        {
            var wheel = wheels.Single(w => w.Id == name);
            var target = version + "+" + build;
            if (expected.GetValueOrDefault(name) != target ||
                !wheel.Executable.StartsWith(name + "-" + target + "-", StringComparison.Ordinal) ||
                Uri.UnescapeDataString(wheel.Url) != index + "/" + wheel.Executable)
                throw new InvalidDataException($"安装计划里的 {name} 下载记录与锁定版本不符，请核对原安装计划。");
        }
    }
}
