using System.Collections.Immutable;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Contracts;

namespace Anima.Launcher.Core;

public sealed class ExternalRepairBinding
{
    public LauncherConfig Previous { get; private set; }
    public bool Published { get; private set; }
    private readonly LauncherConfig target;

    private ExternalRepairBinding(LauncherConfig previous, LauncherConfig target)
    { Previous = previous.Clone(); this.target = target.Clone(); }

    public static ExternalRepairBinding? Begin(LauncherConfig active, LauncherConfig? candidate)
    {
        if (candidate?.ExternalEnvironmentMode != "repair") return null;
        if (active.ExternalEnvironmentMode == "repair" && SetupRouting.TargetsMatch(active, candidate, false)
            && !string.IsNullOrWhiteSpace(active.Python) && LauncherUpdateStore.SamePath(active.Python, candidate.Python)
            && active.ComfyPort == candidate.ComfyPort && active.WebPort == candidate.WebPort) return null;
        return new(active, candidate);
    }

    public void RememberDownloadSettings(LauncherConfig settings) => Previous = DownloadIntegrationPolicy.WithDownloadSettings(Previous, settings);

    public static void SaveActive(string file, LauncherConfig config, ExternalRepairBinding? repair)
    {
        if (repair is not { Published: false }) JsonFile.WriteLauncherConfiguration(file, config);
    }

    public void Publish(string file, LauncherConfig candidate, SetupRuntimeReadinessReport report, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        if (!report.RequiredReady || candidate.ExternalEnvironmentMode != "repair" || !SetupRouting.TargetsMatch(target, candidate, false)
            || !LauncherUpdateStore.SamePath(target.Python, candidate.Python)) throw new InvalidOperationException("环境修复及工作台身份尚未验证，保留原环境。");
        candidate.Validate();
        JsonFile.WriteLauncherConfiguration(file, candidate);
        Published = true;
    }
}

/// <summary>Owns only the launcher's Python and package cache. The ComfyUI interpreter is its service identity.</summary>
public static class ExternalWorkbench
{
    // Legacy managed snapshots keep their installation and rollback contracts.
    // Current payloads also run outside the managed ComfyUI .venv.
    public static bool UsesIsolatedRuntime(LauncherConfig config) =>
        config.HasIsolatedWorkbench || config.ManagedComfy && ServiceManager.SupportsLocalWorkbench(config);

    // Installation drafts may still name an interpreter from an earlier
    // environment. A dependency probe already executes it.
    internal static void RequireWorkbenchRuntime(LauncherConfig config)
    {
        if (config.InstallPending && (!UsesIsolatedRuntime(config) || RuntimePolicies.MissingEnvironmentDecision(config)))
            throw new IOException("安装尚未完成，无法确认此工作台的运行环境。请先在安装向导中核对并完成设置，再重试。");
    }

    public static (string Id, string Title)[] ConnectionStages() =>
        [("external-service", "确认已有 ComfyUI 服务身份"), ("workbench", "准备并验证独立工作台"), ("verify", "检查可用功能")];
    public static async Task<SetupRuntimeReadinessReport> VerifyAndSaveConnectionAsync(LauncherConfig candidate, string configurationFile,
        Func<CancellationToken, Task<SetupRuntimeReadinessReport>> verify, CancellationToken ct)
    {
        if (!candidate.ReadOnlyConnection) throw new InvalidOperationException("此操作仅用于已确认的只读接入。");
        candidate.Validate();
        var report = await verify(ct);
        ct.ThrowIfCancellationRequested();
        if (!report.RequiredReady) throw new IOException("运行检查未通过：\n" + string.Join("\n", report.RequiredIssues.Select(issue => issue.Message)));
        JsonFile.WriteLauncherConfiguration(configurationFile, candidate);
        return report;
    }

    public static string ResourceBindingsFile(string stateDirectory, LauncherConfig config)
    {
        if (!config.HasIsolatedWorkbench) return Path.Combine(stateDirectory, "resource-paths.json");
        var identity = Path.TrimEndingDirectorySeparator(Path.GetFullPath(config.ComfyRoot)).ToUpperInvariant() + "\n" + config.ComfyPort;
        var hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(identity)));
        return Path.Combine(stateDirectory, "workbench-runtime", "bindings", hash + ".json");
    }

    public static string RuntimeRoot(string stateDirectory, string comfyRoot)
    {
        var root = Path.GetFullPath(Path.Combine(stateDirectory, "workbench-runtime"));
        if (InsideEnvironment(root, comfyRoot))
            throw new InvalidOperationException("只读接入需要独立于 ComfyUI 的启动器状态目录。请调整 ANIMA_LAUNCHER_HOME。");
        return root;
    }

    internal static string ResolveDirectory(string value)
    {
        var full = Path.GetFullPath(value);
        var current = Path.GetPathRoot(full)!;
        foreach (var part in full[current.Length..].Split(Path.DirectorySeparatorChar, StringSplitOptions.RemoveEmptyEntries))
        {
            var directory = new DirectoryInfo(Path.Combine(current, part));
            current = directory.LinkTarget is null ? directory.FullName : directory.ResolveLinkTarget(true)!.FullName;
        }
        return Path.TrimEndingDirectorySeparator(current);
    }

    public static bool InsideEnvironment(string path, string comfyRoot)
    {
        if (string.IsNullOrWhiteSpace(comfyRoot)) return false;
        var relative = Path.GetRelativePath(ResolveDirectory(comfyRoot), ResolveDirectory(path));
        return !Path.IsPathRooted(relative) && relative != ".." && !relative.StartsWith(".." + Path.DirectorySeparatorChar, StringComparison.Ordinal);
    }

    internal static void ValidateDataDirectory(LauncherConfig config)
    {
        WorkbenchDataPair.ValidateRoot(config.DataDir);
        if (config.ReadOnlyConnection && !string.IsNullOrWhiteSpace(config.DataDir) && !string.IsNullOrWhiteSpace(config.ComfyRoot)
            && InsideEnvironment(config.DataDir, config.ComfyRoot))
            throw new InvalidDataException($"工作台数据目录位于只读环境中：{config.DataDir}。请将工作台数据目录移至此环境之外，再重新连接。");
    }

    public static string Backend(JsonElement stats)
    {
        if (!stats.TryGetProperty("devices", out var devices) || devices.ValueKind != JsonValueKind.Array) return "未识别";
        var backends = new HashSet<string>();
        foreach (var device in devices.EnumerateArray())
        {
            var type = device.TryGetProperty("type", out var t) ? t.ToString().ToLowerInvariant() : "";
            var name = device.TryGetProperty("name", out var n) ? n.ToString().ToLowerInvariant() : "";
            backends.Add(type switch
            {
                "hip" or "rocm" => "ROCm",
                "cuda" when name.Contains("amd") || name.Contains("radeon") || name.Contains("hip") => "ROCm",
                "cuda" => "CUDA", "xpu" => "XPU", "cpu" => "CPU", _ => type.Length > 0 ? type : "未识别"
            });
        }
        return backends.Count == 0 ? "未识别" : string.Join("、", backends);
    }

    public static async Task<InstallationPlan> ReviewConnectionAsync(LauncherConfig config, RuntimeManifest manifest,
        string stateDirectory, CancellationToken ct, ILaunchPermissionStore? launchPermissions = null)
    {
        if (!config.ReadOnlyConnection) throw new InvalidOperationException("请选择只读连接。");
        config.Validate();
        ValidateDataDirectory(config);
        var root = RuntimeRoot(stateDirectory, config.ComfyRoot);
        string[] findings;
        if (!await ServiceManager.CheckComfyReuseAsync(config, ct))
        {
            var request = await new ServiceManager(stateDirectory, _ => { }, launchPermissions: launchPermissions)
                .RequireLaunchAsync(config, ct);
            findings = ["已核对目录、Python 和仅启动授权。服务尚未启动，连接时再核对设备与节点。", request.Preview];
        }
        else
        {
            var stats = await ServiceManager.Json(config.ComfyUrl + "/system_stats", ct)
                ?? throw new IOException("无法读取所选 ComfyUI 的设备信息。");
            var nodes = await ServiceManager.Json(config.ComfyUrl + "/object_info", ct);
            if (nodes is not { ValueKind: JsonValueKind.Object })
                throw new IOException("ComfyUI 节点清单尚未就绪。");
            findings = RuntimeCapabilities.StartupClasses(manifest).Where(id => !nodes.Value.TryGetProperty(id, out _))
                .Select(id => "需要此节点的功能暂不可用：" + id).Prepend("已连接的计算后端：" + Backend(stats)).ToArray();
        }
        return new(JsonSerializer.Serialize(config, JsonFile.Options), config.ComfyRoot, root, config.SelectedProfile, false,
            0, 0, 0, ConnectionStages().Select(stage => stage.Title).ToImmutableArray())
        {
            Purpose = "external-connection", ResourcePolicyVersion = SetupFeatures.PolicyVersion, ResolvedRuntime = manifest,
            Features = ["base"], DependencyReviewIssues = findings
        };
    }

    internal static string EnvironmentIdentity(LauncherConfig config, RuntimeManifest manifest)
    {
        var runtime = PythonRuntimeInstallation.Resolve(manifest);
        var project = File.ReadAllBytes(Path.Combine(config.AppRoot, "pyproject.toml"));
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(Path.GetFullPath(config.AppRoot).ToUpperInvariant()
            + "\n" + Convert.ToHexString(SHA256.HashData(project)) + "\n" + runtime.Artifact.Sha256))).ToLowerInvariant();
    }

    internal static string ExpectedPython(LauncherConfig config, RuntimeManifest manifest, string stateDirectory) =>
        Path.Combine(RuntimeRoot(stateDirectory, config.ComfyRoot), "envs", EnvironmentIdentity(config, manifest)[..20], "Scripts", "python.exe");

    // Local access must not provision packages, start an external interpreter or
    // use the missing ComfyUI installation as the dependency probe's working directory.
    internal static async Task<string> LocalPythonAsync(LauncherConfig config, RuntimeManifest manifest, string stateDirectory,
        CancellationToken ct)
    {
        RequireWorkbenchRuntime(config);
        var probe = config.Clone();
        if (UsesIsolatedRuntime(config))
        {
            probe.Python = ExpectedPython(config, manifest, stateDirectory);
            probe.ComfyRoot = Path.GetDirectoryName(Path.GetDirectoryName(probe.Python))!;
            var receipt = Path.Combine(probe.ComfyRoot, ".workbench-ready");
            if (!File.Exists(receipt) || await File.ReadAllTextAsync(receipt, ct) != EnvironmentIdentity(config, manifest))
                throw new IOException("尚未准备此版本的独立工作台。请先在安装向导中完成运行时准备。");
        }
        else
        {
            probe.ComfyRoot = config.AppRoot;
            if (!Path.IsPathFullyQualified(config.Python) || InsideEnvironment(config.Python, config.ComfyRoot))
                throw new IOException("未找到独立工作台运行时。请先准备独立运行时，或从已有 Python 环境使用 --local-only。");
        }
        if (!File.Exists(probe.Python)) throw new IOException("本机工作台 Python 缺失，请从安装向导检查独立运行时。");
        await WorkbenchDependencies.ValidateAsync(probe, ct);
        return probe.Python;
    }

    public static async Task<LauncherConfig> PrepareAsync(LauncherConfig config, RuntimeManifest manifest, string stateDirectory,
        Downloads downloads, Action<string> log, CancellationToken ct)
    {
        if (!UsesIsolatedRuntime(config)) return config;
        var root = RuntimeRoot(stateDirectory, config.ComfyRoot);
        using var lease = await EnvironmentOperationLease.AcquireAsync(root, true, ct);
        var runtime = PythonRuntimeInstallation.Resolve(manifest);
        var identity = EnvironmentIdentity(config, manifest);
        var directory = Path.Combine(root, "envs", identity[..20]);
        var target = config.Clone();
        target.RuntimeRoot = root;
        target.ComfyRoot = directory;
        target.Python = Path.Combine(directory, "Scripts", "python.exe");
        var receipt = Path.Combine(directory, ".workbench-ready");
        if (File.Exists(target.Python) && File.Exists(receipt) && File.ReadAllText(receipt) == identity)
        {
            var report = await WorkbenchDependencies.InspectWorkbenchAsync(target, ct);
            if (report.Ready) return target;
        }

        log("正在准备启动器独立工作台 Python：" + directory);
        Directory.CreateDirectory(root);
        // A managed installation already has a verified base Python and uv in
        // the launcher runtime. Never borrow packages or the ComfyUI venv.
        var toolsRoot = root;
        if (config.ManagedComfy && !config.HasIsolatedWorkbench)
        {
            var managed = InstallationPlanner.ResolveRuntimeRoot(config, stateDirectory);
            if (!InsideEnvironment(managed, config.ComfyRoot) && PythonRuntimeInstallation.IsReady(managed, runtime))
                toolsRoot = managed;
        }
        target.RuntimeRoot = toolsRoot;
        var manager = new Installer(stateDirectory, manifest, downloads, log, null);
        var uv = await manager.Tool("uv", target, ct);
        var env = new Dictionary<string, string> { ["PYTHONHOME"] = "", ["PYTHONPATH"] = "", ["PYTHONNOUSERSITE"] = "1",
            ["PIP_CONSTRAINT"] = "", ["UV_NO_CONFIG"] = "1", ["UV_CACHE_DIR"] = Path.Combine(root, "cache", "uv") };
        NetworkPolicySnapshot.Capture(config).AddEnvironment(env);
        var python = PythonRuntimeInstallation.ExecutablePath(toolsRoot, runtime);
        if (!PythonRuntimeInstallation.IsReady(toolsRoot, runtime))
        {
            var archive = await ArtifactCache.FetchAsync(toolsRoot, runtime.Artifact, config, downloads, null, ct);
            python = await PythonRuntimeInstallation.InstallAsync(uv, toolsRoot, runtime, archive, log, ct, env);
        }
        if (!File.Exists(target.Python))
            await Commands.Run(python, ["-I", "-m", "venv", directory], root, log, ct, env);
        await Commands.Run(target.Python, ["-Im", "ensurepip"], directory, log, ct, env);
        var seed = new ComfyDependencySnapshot(identity[..40], "", "", []) { ComfySourceKind = "requirements" };
        var plan = await ComfyDependencyResolver.ResolveAsync(target, seed, Path.Combine(root, "cache"), ct,
            log, environment: env, includeWorkbench: true);
        await DependencyInstallation.InstallAsync(target, plan, root, downloads, env, _ => Task.FromResult<string?>(uv), ct, log);
        await WorkbenchDependencies.ValidateAsync(target, ct);
        await File.WriteAllTextAsync(receipt, identity, ct);
        return target;
    }
}
