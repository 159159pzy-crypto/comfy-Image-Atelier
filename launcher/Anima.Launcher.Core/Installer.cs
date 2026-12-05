using System.Diagnostics;
using System.IO.Compression;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

public sealed record InstallJournal(string Root, string Stage, string Status, DateTime UpdatedUtc, string? Error = null)
{
    public int SchemaVersion { get; init; } = 1;
}
public sealed record NodeInstallPlan(Repository Repository, string Directory, bool PreserveExisting);

public sealed class Installer(string stateDir, RuntimeManifest manifest, Downloads downloads, Action<string> log, IProgress<DownloadProgress>? progress, Action<string>? stageChanged = null, Action<SetupProgress>? setupProgress = null,
    Action<DependencyProgress>? dependencyProgress = null, Func<IDisposable?>? optionalDownloadScope = null)
{
    public static IReadOnlyList<NodeInstallPlan> PlanNodes(string root, RuntimeManifest runtime)
    {
        var directories = Inventory.ResolveNodeDirectories(root, runtime);
        return runtime.Nodes.Select(repo => new NodeInstallPlan(repo, directories[repo.Id], Directory.Exists(directories[repo.Id]) && !File.Exists(Path.Combine(directories[repo.Id], ".anima-revision.json")))).ToArray();
    }
    private bool featureScoped;
    private bool includeWorkbenchDependencies = true;
    private bool featureDependencyCheckpoint;
    public List<SetupRuntimeIssue> OptionalFailures { get; } = [];
    private string? git;
    private string? uv;
    private ComfyDependencySnapshot? activeDependencies;
    private string[]? importedPipBaseline;
    private string? installationDependenciesPath;
    private Dictionary<string, string> Env(LauncherConfig config, string? destination = null)
    {
        var environment = new Dictionary<string, string>
        {
        ["PATH"] = (git is null ? "" : Path.GetDirectoryName(git) + Path.PathSeparator) + Environment.GetEnvironmentVariable("PATH"),
        ["UV_PYTHON_INSTALL_DIR"] = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "python"),
        ["UV_PYTHON_BIN_DIR"] = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "bin"),
        ["UV_CACHE_DIR"] = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache", "uv"),
        ["TEMP"] = InstallationTemporaryDirectory.CurrentPath(InstallationPlanner.ResolveRuntimeRoot(config, stateDir)),
        ["TMP"] = InstallationTemporaryDirectory.CurrentPath(InstallationPlanner.ResolveRuntimeRoot(config, stateDir)),
        ["PIP_CACHE_DIR"] = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache", "pip"),
        ["PIP_INDEX_URL"] = DownloadSources.PipIndexes(config)[0],
        ["PIP_EXTRA_INDEX_URL"] = "",
        ["PIP_CONFIG_FILE"] = OperatingSystem.IsWindows() ? "NUL" : "/dev/null",
        ["UV_DEFAULT_INDEX"] = DownloadSources.PipIndexes(config)[0],
        ["UV_EXTRA_INDEX_URL"] = "",
        ["UV_INDEX"] = "",
        ["UV_HTTP_TIMEOUT"] = "30",
        ["UV_HTTP_RETRIES"] = "1",
        ["GIT_HTTP_LOW_SPEED_LIMIT"] = "1024",
        ["GIT_HTTP_LOW_SPEED_TIME"] = "30",
        ["PIP_CONSTRAINT"] = new Uri(Path.GetFullPath(Path.Combine(config.ComfyRoot, ".anima-constraints.txt"))).AbsoluteUri,
        ["COMFYUI_PATH"] = config.ComfyRoot,
        ["COMFYUI_MODEL_PATH"] = Path.Combine(config.ComfyRoot, "models"),
        ["GIT_CONFIG_COUNT"] = DownloadSources.GitCandidates("https://github.com/", config)[0] != "https://github.com/" ? "2" : "1",
        ["GIT_CONFIG_KEY_0"] = "core.longpaths",
        ["GIT_CONFIG_VALUE_0"] = "true",
        ["GIT_CONFIG_KEY_1"] = "url." + DownloadSources.GitCandidates("https://github.com/", config)[0] + ".insteadOf",
        ["GIT_CONFIG_VALUE_1"] = "https://github.com/"
        };
        NetworkPolicySnapshot.Capture(config).AddEnvironment(environment, destination is null ? null : new Uri(destination));
        return environment;
    }
    public static void ConfigureGitEnvironment(IDictionary<string, string> environment, string source)
    {
        environment["GIT_CONFIG_COUNT"] = source == "https://github.com/" ? "1" : "2";
        environment["GIT_CONFIG_KEY_0"] = "core.longpaths";
        environment["GIT_CONFIG_VALUE_0"] = "true";
        environment["GIT_CONFIG_KEY_1"] = "url." + source + ".insteadOf";
        environment["GIT_CONFIG_VALUE_1"] = "https://github.com/";
    }
    public static void ExtractZip(string zip, string destination, CancellationToken ct = default)
    {
        Directory.CreateDirectory(destination);
        using var archive = ZipFile.OpenRead(zip);
        foreach (var entry in archive.Entries)
        {
            ct.ThrowIfCancellationRequested();
            var path = Safety.Under(destination, entry.FullName);
            if (((entry.ExternalAttributes >> 16) & 0xF000) == 0xA000) throw new InvalidDataException("压缩包包含符号链接。");
            if (entry.FullName.EndsWith('/')) { Directory.CreateDirectory(path); continue; }
            Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            entry.ExtractToFile(path, true);
        }
    }
    internal async Task<string> Tool(string name, LauncherConfig config, CancellationToken ct)
    {
        var tool = manifest.Tools.Single(t => t.Id == name);
        var runtime = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        var target = ToolInstallation.DirectoryFor(runtime, tool);
        var exe = Safety.Under(target, tool.Executable);
        if (await Task.Run(() => ToolInstallation.IsReady(runtime, tool, ct), ct)) return exe;
        var zip = BundledTools.Contains(tool) && BundledTools.IsAvailable(tool)
            ? await BundledTools.MaterializeArchiveAsync(tool, runtime, ct)
            : await ArtifactCache.FetchAsync(runtime, tool, config, downloads, progress, ct);
        return await ToolInstallation.InstallVerifiedArchive(runtime, tool, zip, ct);
    }
    private async Task Stage(LauncherConfig config, string stageId, string name, Func<Task> action)
    {
        stageChanged?.Invoke(name);
        setupProgress?.Invoke(new(stageId, name, SetupStageStatus.Running));
        var file = Path.Combine(stateDir, "install-state.json");
        try
        {
            JsonFile.WriteRecoverable(file, new InstallJournal(config.ComfyRoot, name, "running", DateTime.UtcNow)); log(name);
            await action();
            InstallationPlanner.MarkStageComplete(config, manifest, stateDir, name);
            JsonFile.WriteRecoverable(file, new InstallJournal(config.ComfyRoot, name, "complete", DateTime.UtcNow));
            setupProgress?.Invoke(new(stageId, name, SetupStageStatus.Complete));
        }
        catch (Exception ex)
        {
            setupProgress?.Invoke(new(stageId, name + "：" + ex.Message,
                ex is OperationCanceledException ? SetupStageStatus.Paused : SetupStageStatus.Failed));
            try { JsonFile.WriteRecoverable(file, new InstallJournal(config.ComfyRoot, name, "interrupted", DateTime.UtcNow, DiagnosticRedaction.Text(ex.Message))); }
            catch (Exception recordError) when (recordError is IOException or UnauthorizedAccessException or InvalidDataException)
            { log("无法保存安装中断记录，已保留上次检查点：" + recordError.Message); }
            throw;
        }
    }
    private async Task Clone(Repository repo, string target, LauncherConfig config, CancellationToken ct, bool externalRepair = false)
    {
        ct.ThrowIfCancellationRequested();
        Safety.Commit(repo.Commit);
        var marker = Path.Combine(target, ".anima-revision.json");
        if (File.Exists(marker))
        {
            await ValidateClone(repo, target, config, ct);
            if (repo.Id == ForbiddenVisionCompatibility.NodeId)
                await ForbiddenVisionCompatibility.CheckOrApply(config, stateDir, target, true, ct);
            return;
        }
        if (Directory.Exists(target) && Directory.EnumerateFileSystemEntries(target).Any()) throw new IOException($"目标已存在，不能覆盖：{target}");
        var portableLora = externalRepair && repo.Id == "ComfyUI-Lora-Manager";
        var staging = target + ".anima-installing";
        if (portableLora || repo.Id == ForbiddenVisionCompatibility.NodeId) staging = DisabledNodeStage(staging, repo);
        Directory.CreateDirectory(staging);
        var stageMarker = Path.Combine(staging, ".anima-install.json");
        // A crash between writing the revision marker and moving the directory leaves
        // a completed clone behind; adopt it instead of demanding manual cleanup.
        var finalized = File.Exists(Path.Combine(staging, ".anima-revision.json")) && !File.Exists(stageMarker);
        if (!finalized)
        {
            if (!File.Exists(stageMarker) && Directory.EnumerateFileSystemEntries(staging).Any()) throw new IOException("临时安装目录已被其他内容占用。");
            if (File.Exists(stageMarker)) ValidateRepositoryIdentity(JsonFile.Read<Repository>(stageMarker), repo, staging);
            JsonFile.Write(stageMarker, repo);
            await Commands.Run(git!, ["init"], staging, log, ct);
            var sourceCache = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache");
            string? fetchedSource = null;
            await WithSources("Git " + repo.Id, InstallationSourcePreferences.GitRepositories(sourceCache, repo.Url, config), async source =>
            {
                var env = Env(config, source);
                ConfigureGitEnvironment(env, "https://github.com/");
                await GitFetchRecovery.RunTransfer(git!, ["fetch", "--progress", "--depth", "1", source, repo.Commit], staging, log, ct, env);
                fetchedSource = source;
            }, ct, config);
            await Commands.Run(git!, ["checkout", "--detach", "FETCH_HEAD"], staging, log, ct, Env(config));
            var actual = (await Commands.Run(git!, ["rev-parse", "HEAD"], staging, null, ct)).Trim();
            if (actual != repo.Commit) throw new InvalidDataException("Git 来源提交与锁定版本不同。");
            if (fetchedSource is not null) InstallationSourcePreferences.RememberRepository(sourceCache, config, repo.Url, fetchedSource, log);
            var modulesPath = Path.Combine(staging, ".gitmodules");
            var pendingModules = File.Exists(modulesPath) && InstallationSourcePreferences.HasPendingGitHubSubmodules(
                File.ReadAllText(modulesPath), await Commands.Run(git!, ["submodule", "status", "--recursive"], staging, null, ct, Env(config)));
            if (File.Exists(modulesPath)) await WithSources("Git 子模块", InstallationSourcePreferences.GitBases(sourceCache, config), async source =>
            {
                var env = Env(config, source);
                ConfigureGitEnvironment(env, source);
                await Commands.Run(git!, ["submodule", "update", "--init", "--recursive"], staging, log, ct, env);
                if (pendingModules) InstallationSourcePreferences.RememberGitBase(sourceCache, config, source, log);
            }, ct, config);
            JsonFile.Write(Path.Combine(staging, ".anima-revision.json"), repo);
            await ValidateClone(repo, staging, config, ct);
            File.Delete(stageMarker);
        }
        else await ValidateClone(repo, staging, config, ct);
        if (repo.Id == ForbiddenVisionCompatibility.NodeId)
            await ForbiddenVisionCompatibility.CheckOrApply(config, stateDir, staging, true, ct);
        if (portableLora) PreparePortableLoraSettings(staging);
        ct.ThrowIfCancellationRequested();
        if (Directory.Exists(target)) Directory.Delete(target); // Only an empty target reaches this point.
        Directory.Move(staging, target);
    }

    private static string DisabledNodeStage(string legacy, Repository repo)
    {
        // ComfyUI skips .disabled during both prestartup and node discovery.
        var disabled = legacy + ".disabled";
        ComfyUpdateCoordinator.CheckParents(Path.GetDirectoryName(legacy)!, legacy);
        if (Directory.Exists(disabled)) ComfyUpdateCoordinator.RejectLink(disabled);
        if (!Directory.Exists(legacy)) return disabled;
        ComfyUpdateCoordinator.RejectLink(legacy);
        if (!Directory.EnumerateFileSystemEntries(legacy).Any()) return disabled;
        var markers = ReadStageMarkers(legacy);
        if (markers.Count == 0) throw new IOException($"旧版 {repo.Id} 暂存目录没有安装记录，请先核对：{legacy}");
        foreach (var marker in markers) ValidateRepositoryIdentity(marker, repo, legacy);
        if (Directory.Exists(disabled) || File.Exists(disabled))
            throw new IOException($"发现两个 {repo.Id} 暂存目录，请先核对：{legacy}、{disabled}");
        Directory.Move(legacy, disabled);
        return disabled;
    }

    // Only initialize a new staged plugin. The plugin reads this file even when
    // the original third-party launcher starts ComfyUI without our environment.
    private static void PreparePortableLoraSettings(string staging)
    {
        var path = Path.Combine(staging, "settings.json");
        if (File.Exists(path)) return;
        ComfyUpdateCoordinator.RejectLink(staging);
        var temporary = Path.Combine(staging, ".anima-settings-" + Guid.NewGuid().ToString("N") + ".tmp");
        try
        {
            File.WriteAllText(temporary, "{\"use_portable_settings\": true}\n");
            try { File.Move(temporary, path); }
            catch (IOException) when (File.Exists(path)) { } // A concurrently supplied setting takes precedence.
        }
        finally { File.Delete(temporary); }
    }

    private static void ValidateRepositoryIdentity(Repository saved, Repository requested, string path)
    {
        if (saved.Id != requested.Id || saved.Commit != requested.Commit || saved.Url != requested.Url)
            throw new InvalidDataException($"安装目录的仓库身份或锁定提交与当前清单不同，已保留：{path}。请使用原清单恢复或另选空目录。");
    }

    internal static string? PreserveSupersededNodeStage(InstallationPlan plan, NodeInstallPlan node)
    {
        var next = node.Repository;
        var old = plan.SupersededNodeVersions.SingleOrDefault(item => item.Id == next.Id);
        if (old is null || node.PreserveExisting || Directory.Exists(node.Directory) || File.Exists(node.Directory)
            || InstallationPlanner.SupportsInstallCommit(old) || !InstallationPlanner.SupportsInstallCommit(next)
            || !plan.NodeVersions.Any(item => item.Id == next.Id && item.Url == next.Url && item.Commit == next.Commit)) return null;
        Safety.Commit(old.Commit);
        if (!NodeReleases.RepositoryName(old.Url).Equals(NodeReleases.RepositoryName(next.Url), StringComparison.OrdinalIgnoreCase)) return null;
        var target = Safety.Under(plan.ComfyRoot, "custom_nodes/" + next.Id);
        if (!target.Equals(Path.GetFullPath(node.Directory), StringComparison.OrdinalIgnoreCase)) return null;
        var staging = target + ".anima-installing";
        if (next.Id == ForbiddenVisionCompatibility.NodeId && Directory.Exists(staging + ".disabled"))
        {
            ComfyUpdateCoordinator.CheckParents(plan.ComfyRoot, staging);
            if (Directory.Exists(staging))
            {
                ComfyUpdateCoordinator.RejectLink(staging);
                if (Directory.EnumerateFileSystemEntries(staging).Any())
                    throw new IOException($"发现两个 {next.Id} 暂存目录，请先核对：{staging}、{staging}.disabled");
            }
            staging += ".disabled";
        }
        if (!Directory.Exists(staging)) return null;
        ComfyUpdateCoordinator.CheckParents(plan.ComfyRoot, staging);
        ComfyUpdateCoordinator.RejectLink(staging);
        var markers = ReadStageMarkers(staging);
        if (markers.All(item => item.Id == next.Id && item.Url == next.Url && item.Commit == next.Commit)) return null;
        foreach (var marker in markers) ValidateRepositoryIdentity(marker, old, staging);
        var backup = target + "." + old.Commit[..12] + "." + Guid.NewGuid().ToString("N") + ".disabled";
        Directory.Move(staging, backup);
        return backup;
    }

    private static List<Repository> ReadStageMarkers(string staging)
    {
        var markers = new List<Repository>();
        foreach (var name in new[] { ".anima-install.json", ".anima-revision.json" })
        {
            var path = Path.Combine(staging, name);
            if (!File.Exists(path)) continue;
            ComfyUpdateCoordinator.RejectLink(path);
            markers.Add(JsonFile.Read<Repository>(path));
        }
        return markers;
    }

    private async Task ValidateClone(Repository repo, string path, LauncherConfig config, CancellationToken ct)
    {
        ValidateRepositoryIdentity(JsonFile.Read<Repository>(Path.Combine(path, ".anima-revision.json")), repo, path);
        // rev-parse HEAD alone may accidentally inspect a containing repository.
        var root = (await Commands.Run(git!, ["rev-parse", "--show-toplevel"], path, null, ct)).Trim();
        if (!Path.TrimEndingDirectorySeparator(Path.GetFullPath(root)).Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(path)), StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException($"目录不是独立的受管理 Git 仓库：{path}");
        var head = (await Commands.Run(git!, ["rev-parse", "HEAD"], path, null, ct)).Trim();
        if (head != repo.Commit) throw new InstallationLocalRepairException($"受管理仓库的版本已被手动更改：{path}\n计划提交 {repo.Commit}，当前提交 {head}。请先备份本地修改并恢复计划提交，或将当前版本作为现有环境接入。");
        var changes = await Commands.Run(git!, ["status", "--porcelain", "--untracked-files=no", "--ignore-submodules=untracked"], path, null, ct);
        if (!string.IsNullOrWhiteSpace(changes))
        {
            if (repo.Id == ForbiddenVisionCompatibility.NodeId && ForbiddenVisionCompatibility.IsOnlyCompatibilityChange(changes)
                && ForbiddenVisionCompatibility.HasReceipt(path))
                await ForbiddenVisionCompatibility.ValidateTrackedChangesAsync(config, git!, path, ct);
            else if (repo.Id == PromptAssistantCompatibility.NodeId && PromptAssistantCompatibility.IsOnlyCompatibilityChange(changes))
                await PromptAssistantCompatibility.CheckOrApply(config, stateDir, path, false, ct);
            else
                throw new InstallationLocalRepairException($"受管理仓库有源代码修改，已保留：{path}。请先备份处理后再继续安装。");
        }
        var submodules = await Commands.Run(git!, ["submodule", "status", "--recursive"], path, null, ct);
        if (submodules.Split('\n', StringSplitOptions.RemoveEmptyEntries).Any(line => line[0] != ' '))
            throw new InvalidDataException($"子模块尚未完成或与锁定提交不同，已保留：{path}。请先恢复子模块后继续安装。");
    }
    /// <summary>Pin any SAM2 source line in a requirements file to the locked commit. Returns the rewritten content, or null when no SAM2 line exists.</summary>
    public static string? PinSam2(string content, string commit) => KnownDependencyRequirements.PinSam2(content, commit);
    private bool ManagedRoot(LauncherConfig config) => File.Exists(Path.Combine(config.ComfyRoot, ".anima-revision.json"));
    /// <summary>The pip constraint file mirrors the full lock for managed installs and freezes only the imported torch ABI otherwise.</summary>
    public static string[] ConstraintsFor(bool managedRoot, RuntimeManifest manifest, string importedPins) => managedRoot ? manifest.PythonConstraints : importedPins.Replace("\r", "").Split('\n', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
    private void EnsureConstraints(LauncherConfig config, string importedPins)
    {
        var file = Path.Combine(config.ComfyRoot, ".anima-constraints.txt");
        File.WriteAllLines(file, activeDependencies?.Constraints ?? ConstraintsFor(ManagedRoot(config), manifest, importedPins));
    }
    private async Task Pip(LauncherConfig config, IEnumerable<string> args, CancellationToken ct)
    {
        var baseArgs = new List<string> { "-m", "pip", "install", "--disable-pip-version-check" };
        var arguments = args.ToArray();
        for (var i = 0; i + 1 < arguments.Length; i++)
        {
            if (arguments[i] != "-r") continue;
            var requirements = arguments[i + 1];
            var rewritten = ComfyDependencyResolver.PrepareNodeRequirements(requirements,
                Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache", "requirements"), manifest.Sam2Commit);
            if (rewritten != requirements)
            {
                arguments[i + 1] = rewritten;
                if (!baseArgs.Contains("--no-build-isolation")) baseArgs.Add("--no-build-isolation");
            }
        }
        var requirementsFiles = arguments.Where((arg, i) => i > 0 && arguments[i - 1] == "-r").ToArray();
        var needsGit = arguments.Any(arg => arg.StartsWith("git+https://github.com/", StringComparison.OrdinalIgnoreCase))
            || ComfyDependencyResolver.RequirementFiles(requirementsFiles).Any(path => File.ReadAllText(path).Contains("git+https://github.com/", StringComparison.OrdinalIgnoreCase));
        var reuseSource = activeDependencies?.TransportIdentity == DependencyPlans.TransportIdentity(config);
        await ComfyDependencyResolver.WithPackageSourcesAsync(DependencyInstallation.Prefer(DownloadSources.PipIndexes(config), reuseSource ? activeDependencies?.PackageIndex ?? "" : ""),
            needsGit ? DependencyInstallation.Prefer(DownloadSources.GitCandidates("https://github.com/", config), reuseSource ? activeDependencies?.GitSource ?? "" : "") : ["https://github.com/"], async (source, gitSource) =>
        {
            log("Python 包 · 来源：" + source);
            var env = Env(config, source);
            env["PIP_INDEX_URL"] = source;
            env["UV_DEFAULT_INDEX"] = source;
            ConfigureGitEnvironment(env, gitSource);
            await Commands.Run(config.Python, baseArgs.Concat(["--timeout", "20", "--retries", "1"]).Concat(arguments), config.ComfyRoot, log, ct, env);
            return true;
        }, ct, log, config);
    }

    public static bool IsSourceFailure(Exception error)
    {
        if (error is CommandFailureException command) return command.Kind is ProcessFailureKind.Transport or ProcessFailureKind.ServerUnavailable
            or ProcessFailureKind.RateLimited or ProcessFailureKind.MissingResource or ProcessFailureKind.PackageUnavailable;
        if (error is TimeoutException or HttpRequestException) return true;
        if (error is not InvalidOperationException) return false;
        var message = error.Message.ToLowerInvariant();
        if (new[] { "no space left", "not enough space", "disk full", "permission denied", "access is denied", "being used by another process",
            "filename too long", "file name too long", "winerror 206", "checkout failed", "resolutionimpossible", "conflicting dependencies", "dependency conflict" }.Any(message.Contains)) return false;
        // A requirement's https URL is not an HTTP error. pip often repeats that URL in
        // local build failures; only transport evidence permits trying another mirror.
        return new[] { "timed out", "timeout", "operation too slow", "connection", "resolve host", "name resolution", "network is unreachable", "ssl", "tls",
            "could not find a version", "no matching distribution", "remote end hung", "early eof", "fetch failed", "failed to download", "not our ref" }.Any(message.Contains)
            || Regex.IsMatch(message, @"(?:http(?: error)?(?: status(?: code)?)?\s*[:=]?\s*|returned error:\s*|status code:?\s*)[45]\d\d\b|\b[45]\d\d\s+(?:client|server)\s+error\b");
    }

    public static bool IsPublicGitMirrorFailure(Exception error, string source, LauncherConfig config)
    {
        if (!DownloadSources.PreferChina(config) || !string.IsNullOrWhiteSpace(config.GitMirror)
            || !string.IsNullOrWhiteSpace(config.CustomRepository) || NetworkPolicy.Direct
            || error is not CommandFailureException command
            || command.Kind is not (ProcessFailureKind.AuthenticationRequired or ProcessFailureKind.Forbidden)) return false;
        var gitFailure = Path.GetFileNameWithoutExtension(command.Executable).StartsWith("git", StringComparison.OrdinalIgnoreCase)
            || command.StandardError.Contains("https://gh-proxy.com/https://github.com/", StringComparison.OrdinalIgnoreCase)
                && Regex.IsMatch(command.StandardError, @"(?im)(?:^\s*fatal:|\bgit(?:\.exe)?\s+(?:clone|fetch)\b)");
        if (!gitFailure) return false;
        return Uri.TryCreate(source, UriKind.Absolute, out var uri) && uri.Scheme == "https" && uri.Host == "gh-proxy.com"
            && uri.AbsolutePath.StartsWith("/https://github.com/", StringComparison.Ordinal) && uri.UserInfo.Length == 0
            && uri.Query.Length == 0 && uri.Fragment.Length == 0;
    }

    private async Task WithSources(string name, IEnumerable<string> sources, Func<string, Task> action, CancellationToken ct, LauncherConfig? gitConfig = null)
    {
        var candidates = sources.Distinct().ToArray();
        for (var i = 0; i < candidates.Length; i++)
        {
            ct.ThrowIfCancellationRequested();
            log($"{name} · 来源：{candidates[i]}");
            try { await action(candidates[i]); return; }
            catch (Exception ex) when (!ct.IsCancellationRequested && i + 1 < candidates.Length
                && (IsSourceFailure(ex) || gitConfig is not null && IsPublicGitMirrorFailure(ex, candidates[i], gitConfig)))
            {
                log($"{name} 当前来源不可用，切换下一来源：{DiagnosticRedaction.Text(ex.Message)}");
                await Task.Delay(ex is CommandFailureException { Kind: ProcessFailureKind.RateLimited } ? TimeSpan.FromSeconds(15)
                    : TimeSpan.FromSeconds(Math.Min(8, 1 << i)), ct);
            }
        }
    }

    private async Task InstallPython(LauncherConfig config, CancellationToken ct)
    {
        var runtimeRoot = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        var runtime = PythonRuntimeInstallation.Resolve(manifest);
        config.Python = Path.Combine(config.ComfyRoot, ".venv", "Scripts", "python.exe");
        config.PythonExplicit = false;
        if (manifest.BootstrapConstraints is not null)
            await PythonRuntimeInstallation.ValidateManagedVenvAsync(config, runtime, ct);
        var installedPython = PythonRuntimeInstallation.ExecutablePath(runtimeRoot, runtime);
        if (!await Task.Run(() => PythonRuntimeInstallation.IsReady(runtimeRoot, runtime), ct))
        {
            var archive = await ArtifactCache.FetchAsync(runtimeRoot, runtime.Artifact, config, downloads, progress, ct);
            installedPython = await PythonRuntimeInstallation.InstallAsync(uv!, runtimeRoot, runtime, archive, log, ct, Env(config));
        }
        // A failed --seed can leave python.exe but no pip behind; rerun seeding on retry.
        await WithSources("Python 基础包", DownloadSources.PipIndexes(config), async source =>
        {
            var env = Env(config, source);
            env["UV_DEFAULT_INDEX"] = source;
            env["PIP_INDEX_URL"] = source;
            env["UV_PYTHON_DOWNLOADS"] = "never";
            env["UV_PYTHON"] = installedPython;
            if (!File.Exists(config.Python))
                await Commands.Run(uv!, ["venv", "--seed", "--no-config", "--no-python-downloads", "--python", installedPython, Path.Combine(config.ComfyRoot, ".venv")], stateDir, log, ct, env);
            else
            {
                try { await Commands.Run(config.Python, ["-m", "pip", "--version"], config.ComfyRoot, null, ct, env); }
                catch (InvalidOperationException) { await Commands.Run(uv!, ["pip", "install", "--python", config.Python, "pip"], stateDir, log, ct, env); }
            }
        }, ct);
    }

    public async Task RepairDependencies(LauncherConfig config, ComfyDependencySnapshot? dependencies, CancellationToken ct,
        IReadOnlyList<NodeInstallPlan>? nodeUpdates = null)
    {
        if (nodeUpdates?.Any(node => NvidiaRuntimePreparation.IsDlssNode(node.Repository.Id, node.Directory)) == true)
            throw new InstallationPlanChangedException(NvidiaRuntimePreparation.DlssProvenanceMessage);
        config.RequireEnvironmentWrite();
        // Node update already holds the core lease while running its dependency callback.
        using var environmentLease = nodeUpdates is null ? await ExternalRepairBackup.AcquireEnvironmentAsync(config, ct) : null;
        ExternalRepairBackup.RequireNoPending(config, stateDir);
        importedPipBaseline = null;
        featureDependencyCheckpoint = false;
        includeWorkbenchDependencies = !config.HasIsolatedWorkbench;
        installationDependenciesPath = null;
        config.Validate();
        await ImportedPython.ValidateForWriteAsync(config, ct);
        manifest = nodeUpdates is null ? InstallationPlanner.PreserveExistingNodeVersions(config.ComfyRoot, NvidiaRuntimePreparation.WithoutDlssNode(manifest))
            : manifest with { Nodes = nodeUpdates.Select(node => node.Repository).ToArray() };
        await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
        if (await ServiceManager.PortOpen(config.ComfyPort, ct) || OwnedComfyRunning())
            throw new IOException("修复依赖前请先停止此环境的 ComfyUI，避免运行中改动 Python 包。");
        Directory.CreateDirectory(stateDir);
        var runtime = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        using var temporary = InstallationTemporaryDirectory.Enter(runtime);
        log("安装临时目录：" + temporary.Path);
        git = await ResolveGit(config, ct);
        var gpuPins = await Commands.Run(config.Python, ["-B", "-c", "import importlib.metadata as m; print(chr(10).join(n+'=='+m.version(n) for n in ['torch','torchvision','torchaudio'] if m.packages_distributions().get(n)))"], config.ComfyRoot, null, ct);
        activeDependencies = dependencies;
        await InstallCombinedDependencies(config, gpuPins, requiredManager: true, ct);
        await CompleteNodeInstallers(config, nodeUpdates ?? PlanNodes(config.ComfyRoot, manifest).Where(node => Directory.Exists(node.Directory)).ToArray(), ct);
        await SesquiRuntimePreparation.PrepareAsync(config, manifest, runtime, downloads, log, progress, ct);
        if (nodeUpdates is null)
        {
            // Explicit advanced maintenance retains the historical optional repairs.
            // Node updates prepare resources only for their frozen updated nodes, without adding Triton.
            await RepairOptionalDependencies(config, ct);
        }
        await Commands.Run(config.Python, ["-m", "pip", "check"], config.ComfyRoot, log, ct);
    }

    /// <summary>Prepare exactly the reviewed update graph in the external cache, without changing installed packages or root configuration.</summary>
    public async Task<PreparedDependencyInstallation> PrepareComfyUpdateDependenciesAsync(LauncherConfig config,
        ComfyDependencySnapshot dependencies, CancellationToken ct)
    {
        config.RequireEnvironmentWrite();
        config.Validate();
        await ImportedPython.ValidateForWriteAsync(config, ct);
        await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
        await ValidateComfyUpdateInputsAsync(config, dependencies, ct);
        var runtime = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        ValidateComfyUpdateRuntimeRoot(config, runtime);
        using var temporary = InstallationTemporaryDirectory.Enter(runtime);
        Directory.CreateDirectory(stateDir);
        git = await ResolveGit(config, ct);
        return await DependencyInstallation.PrepareAsync(config, dependencies, runtime,
            downloads, Env(config), ct, log, dependencyProgress);
    }

    /// <summary>Apply prepared core dependencies only; node installers, models and optional accelerators belong to explicit maintenance.</summary>
    public async Task InstallComfyUpdateDependenciesAsync(LauncherConfig config, PreparedDependencyInstallation prepared, CancellationToken ct)
    {
        config.RequireEnvironmentWrite();
        config.Validate();
        await ImportedPython.ValidateForWriteAsync(config, ct);
        await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
        var dependencies = prepared.Snapshot;
        await ValidateComfyUpdateInputsAsync(config, dependencies, ct);
        static string Normalize(string text) => text.Replace("\r\n", "\n").TrimEnd();
        if (Normalize(File.ReadAllText(Path.Combine(config.ComfyRoot, "requirements.txt"))) != Normalize(dependencies.RequirementsText)
            || Normalize(File.ReadAllText(Path.Combine(config.ComfyRoot, "manager_requirements.txt"))) != Normalize(dependencies.ManagerRequirementsText))
            throw new InvalidDataException("当前源码依赖与已准备更新计划不同，未安装依赖。");
        var runtime = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        using var temporary = InstallationTemporaryDirectory.Enter(runtime);
        await DependencyInstallation.ApplyPreparedAsync(config, prepared, runtime, Env(config),
            async token => uv ??= await Tool("uv", config, token), ct, log, dependencyProgress);
        // ApplyPrepared verifies the complete reviewed inventory and pip check. The
        // original declarations above bind that graph to this checkout; importing
        // Manager or reinterpreting raw URL directives would add unrelated side effects.
    }

    private async Task ValidateComfyUpdateInputsAsync(LauncherConfig config, ComfyDependencySnapshot dependencies, CancellationToken ct)
    {
        if (!dependencies.Resolved || dependencies.PlanVersion != 1)
            throw new InvalidDataException("更新需要已解析的固定依赖文件计划，请重新准备同一目标版本。");
        foreach (var package in dependencies.Packages.Where(package => package.Kind == "directory"))
        {
            var source = Path.TrimEndingDirectorySeparator(Path.GetFullPath(package.SourceDirectory));
            var python = Path.GetFullPath(config.Python);
            if (python.StartsWith(source + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("目录依赖包含当前 Python 环境，无法轻量准备；请将该依赖源码移到独立目录：" + package.Name);
        }
        var nodes = ComfyDependencyResolver.ExistingNodeRequirements(config);
        if (dependencies.NodeRequirementsIdentity != ComfyDependencyResolver.NodeRequirementsIdentity(nodes, manifest.Sam2Commit))
            throw new InvalidOperationException("节点依赖声明在检查后已变化，请重新检查固定更新计划。");
        if (dependencies.WorkbenchDependencyContractVersion > 0)
        {
            var current = await WorkbenchDependencies.ReadAsync(config, ct);
            if (current.Identity != dependencies.WorkbenchRequirementsIdentity || current.RequirementsText != dependencies.WorkbenchRequirementsText)
                throw new InvalidOperationException("工作台依赖声明在检查后已变化，请重新检查固定更新计划。");
        }
    }

    private static void ValidateComfyUpdateRuntimeRoot(LauncherConfig config, string runtime)
    {
        var full = Path.TrimEndingDirectorySeparator(Path.GetFullPath(runtime));
        foreach (var protectedRoot in new[] { config.ComfyRoot, ComfyUpdateCoordinator.IndependentPythonDirectory(config) })
        {
            var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(protectedRoot));
            if (full.Equals(root, StringComparison.OrdinalIgnoreCase) || full.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new InvalidOperationException("更新依赖缓存必须位于 ComfyUI 源码和 Python 环境目录之外。");
        }
    }

    private async Task InstallCombinedDependencies(LauncherConfig config, string gpuPins, bool requiredManager, CancellationToken ct)
    {
        var startedAt = DateTimeOffset.UtcNow;
        void PublishDependencyProgress(DependencyProgress value) => dependencyProgress?.Invoke(value with { StartedAt = startedAt });
        var reporter = new DependencyProgressReporter(PublishDependencyProgress, log);
        // Resolving and installing artifacts are substeps. Only the final runtime
        // validation below may complete the shared dependency stage.
        void IntermediateProgress(DependencyProgress value) => reporter.Report(
            value.Status == DependencyProgressStatus.Complete ? value with { Status = DependencyProgressStatus.Running } : value);
        try { await ResolveAndInstallDependencies(config, gpuPins, requiredManager, reporter, IntermediateProgress, ct); }
        catch (OperationCanceledException) { reporter.Pause("依赖处理已暂停"); throw; }
        catch (Exception error)
        {
            reporter.Fail("依赖处理失败：" + DiagnosticRedaction.Text(error.Message));
            throw;
        }
    }

    private async Task ResolveAndInstallDependencies(LauncherConfig config, string gpuPins, bool requiredManager,
        DependencyProgressReporter reporter, Action<DependencyProgress> intermediateProgress, CancellationToken ct)
    {
        var requirements = Path.Combine(config.ComfyRoot, "requirements.txt");
        var manager = Path.Combine(config.ComfyRoot, "manager_requirements.txt");
        if (!File.Exists(manager))
        {
            const string message = "此版本未提供 Manager 依赖清单，请先更新 ComfyUI 稳定版。";
            if (requiredManager) throw new InvalidOperationException(message);
            log(message + " 已保留原环境，继续补齐其他依赖。");
        }
        var nodes = ComfyDependencyResolver.ExistingNodeRequirements(config);
        if (featureScoped)
        {
            var selectedRoots = Inventory.ResolveNodeDirectories(config.ComfyRoot, manifest).Values.Select(Path.GetFullPath).ToHashSet(StringComparer.OrdinalIgnoreCase);
            nodes = nodes.Where(file => selectedRoots.Contains(Path.GetDirectoryName(Path.GetFullPath(file))!)).ToArray();
        }
        if (activeDependencies is null && RuntimeDependencies.NodeCommit(config.ComfyRoot) is { } commit)
            activeDependencies = new(commit, File.ReadAllText(requirements), File.Exists(manager) ? File.ReadAllText(manager) : "", []);
        if (importedPipBaseline is not null)
            activeDependencies ??= FeatureDependencyCheckpoint.SourceArchiveSnapshot(File.ReadAllText(requirements), File.Exists(manager) ? File.ReadAllText(manager) : "");
        if (featureDependencyCheckpoint)
        {
            activeDependencies ??= FeatureDependencyCheckpoint.SourceArchiveSnapshot(File.ReadAllText(requirements), File.Exists(manager) ? File.ReadAllText(manager) : "");
            if (activeDependencies.Resolved)
            {
                FeatureDependencyCheckpoint.ValidateInputs(activeDependencies, config, nodes, manifest.Sam2Commit);
                DependencyPlans.ValidateEnvironment(activeDependencies, await DependencyPlans.InventoryAsync(config, ct));
            }
        }
        // Keep the already installed GPU ABI and any explicitly reviewed managed bootstrap
        // versions fixed while allowing other compatible requirements to resolve together.
        var bootstrap = activeDependencies?.BootstrapConstraints ?? [];
        var baseConstraints = activeDependencies?.ManagedBaseConstraints ?? [];
        var restoreBootstrap = Array.Empty<string>();
        if (bootstrap.Length == 0 && config.ManagedComfy && !config.HasIsolatedWorkbench && manifest.BootstrapConstraints is not null)
        {
            var installed = await DependencyPlans.InventoryAsync(config, ct);
            bootstrap = ManagedRuntimeBaseline.ExistingBootstrap(config, manifest, installed);
            if (activeDependencies is { Resolved: true } frozen)
                ManagedRuntimeBaseline.RequireVersions(bootstrap, frozen.Constraints, allowMissing: false,
                    "现有依赖计划未保留已安装的引导依赖版本，请重新检查");
            else if (activeDependencies is { } pending && bootstrap.Length > 0)
                activeDependencies = pending with { BootstrapConstraints = bootstrap };
            var installedVersions = DependencyPlans.Versions(installed);
            restoreBootstrap = bootstrap.Where(pin => !installedVersions.ContainsKey(pin.Split("==", 2)[0])).ToArray();
            if (restoreBootstrap.Length > 0)
            {
                var runtime = PythonRuntimeInstallation.Resolve(manifest);
                var runtimeRoot = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
                if (!PythonRuntimeInstallation.IsReady(runtimeRoot, runtime))
                    throw new InstallationPlanChangedException("不能核对由启动器安装的基础 Python，已保留当前引导依赖。");
                var scoped = config.Clone();
                scoped.RuntimeRoot = runtimeRoot;
                await PythonRuntimeInstallation.ValidateManagedVenvAsync(scoped, runtime, ct);
            }
        }
        var dependencyConstraints = ConstraintsFor(false, manifest, gpuPins).Concat(bootstrap);
        File.WriteAllLines(Path.Combine(config.ComfyRoot, ".anima-constraints.txt"), baseConstraints.Length == 0 ? dependencyConstraints
            : ManagedRuntimeBaseline.CombineConstraints(dependencyConstraints.Concat(baseConstraints)));
        if (restoreBootstrap.Length > 0) await Pip(config, restoreBootstrap, ct);
        if (ComfyDependencyResolver.RequirementFiles(nodes).Any(file => PinSam2(File.ReadAllText(file), manifest.Sam2Commit) is not null))
            await Pip(config, ["setuptools", "wheel"], ct);
        await Stage(config, "dependencies", "安装 ComfyUI 依赖", async () =>
        {
            if (activeDependencies is not null)
            {
                activeDependencies = await ComfyDependencyResolver.ResolveAsync(config, activeDependencies,
                    Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache"), ct, log, nodes, Env(config), manifest.Sam2Commit,
                    dependencyProgress: intermediateProgress, includeWorkbench: includeWorkbenchDependencies);
                if (importedPipBaseline is { Length: > 0 })
                {
                    var inputs = new[] { requirements, manager }.Where(File.Exists).Concat(nodes);
                    try
                    {
                        var roots = await WorkbenchDependencies.PipRootsAsync(config, inputs, manifest.Sam2Commit, ct);
                        activeDependencies = activeDependencies with { ImportedPipBaseline = importedPipBaseline, ImportedPipRoots = roots };
                    }
                    catch (Exception error) when (error is CommandFailureException or InvalidDataException)
                    {
                        log("无法核对所选声明的完整依赖范围，将执行严格的 pip check：" + error.Message);
                        activeDependencies = activeDependencies with { ImportedPipBaseline = null, ImportedPipRoots = null };
                    }
                }
                else activeDependencies = activeDependencies with { ImportedPipBaseline = null, ImportedPipRoots = null };
                EnsureConstraints(config, gpuPins);
                if (installationDependenciesPath is not null) JsonFile.Write(installationDependenciesPath, activeDependencies);
            }
            else log("此环境没有可验证的 Git 提交；使用现有源码依赖联合安装并保留 GPU 版本，不复用依赖快照。");
            if (activeDependencies is { PlanVersion: 1 } resolved)
                await DependencyInstallation.InstallAsync(config, resolved, InstallationPlanner.ResolveRuntimeRoot(config, stateDir), downloads, Env(config),
                    async token => uv ??= await Tool("uv", config, token), ct, log, intermediateProgress);
            else
            {
                reporter.Phase("installing", "正在按原固定计划安装依赖（兼容模式）");
                var args = new List<string> { "-r", requirements };
                if (File.Exists(manager)) { args.Add("-r"); args.Add(manager); }
                foreach (var node in nodes) { args.Add("-r"); args.Add(node); }
                if (includeWorkbenchDependencies)
                {
                    var contract = await WorkbenchDependencies.ReadAsync(config, ct);
                    args.Add("-r");
                    args.Add(WorkbenchDependencies.WriteRequirements(contract, Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "cache")));
                }
                await Pip(config, args, ct);
            }
            reporter.Phase("verifying", "正在验证 Manager 与环境依赖");
            if (File.Exists(manager)) await RuntimeDependencies.ValidateManager(config, ct);
            if (includeWorkbenchDependencies) await WorkbenchDependencies.ValidateAsync(config, ct);
            reporter.Complete("ComfyUI 依赖已安装并通过校验");
        });
    }

    private async Task CompleteNodeInstallers(LauncherConfig config, IEnumerable<NodeInstallPlan> nodes, CancellationToken ct)
    {
        var probe = await RuntimeDependencies.Probe(config, ct);
        var commit = activeDependencies?.ComfyCommit ?? RuntimeDependencies.NodeCommit(config.ComfyRoot) ?? manifest.Comfy.Commit;
        foreach (var node in nodes)
        {
            await Stage(config, "nodes", "验证节点 " + node.Repository.Id, async () =>
            {
                var complete = Path.Combine(node.Directory, ".anima-dependencies-complete");
                var install = Path.Combine(node.Directory, "install.py");
                if (!node.PreserveExisting && File.Exists(install) && !RuntimeDependencies.NodeReceiptMatches(complete, config, node.Directory, commit))
                {
                    await ValidateClone(node.Repository, node.Directory, config, ct);
                    try { await Commands.Run(config.Python, [install], node.Directory, log, ct, Env(config)); }
                    catch (CommandFailureException error) when (error.Kind == ProcessFailureKind.DependencyConflict)
                    {
                        throw new InvalidOperationException($"节点 {node.Repository.Id} 与已确认的 Python 版本约束冲突：{ComfyDependencyResolver.ConflictDetail(error)}\n节点：{install}\n约束：{Path.Combine(config.ComfyRoot, ".anima-constraints.txt")}", error);
                    }
                }
                JsonFile.Write(complete, RuntimeDependencies.CreateNodeReceipt(config, node.Directory, probe, commit));
            });
        }
    }

    private async Task WithInstallationCheckpoint(LauncherConfig config, Func<Task> action)
    {
        if (installationDependenciesPath is null || activeDependencies is not { PlanVersion: 1 })
        {
            await action();
            return;
        }
        await InstallationDependencyRecovery.CheckpointAsync(config, activeDependencies, installationDependenciesPath, action,
            updated => activeDependencies = updated);
    }

    public async Task RepairOptionalDependencies(LauncherConfig config, CancellationToken ct)
    {
        config.RequireEnvironmentWrite();
        await ImportedPython.ValidateForWriteAsync(config, ct);
        await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
        if (await ServiceManager.PortOpen(config.ComfyPort, ct) || OwnedComfyRunning())
            throw new IOException("修复可选依赖前请先停止 ComfyUI。");
        var runtime = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        using var temporary = InstallationTemporaryDirectory.Enter(runtime);
        var statusPath = Path.Combine(runtime, "optional-dependencies.json");
        try
        {
            var probe = await RuntimeDependencies.Probe(config, ct);
            if (probe.TritonImportable)
            {
                try
                {
                    await RuntimeDependencies.ValidateTriton(config, runtime, ct, log);
                    var detail = $"现有 Triton {probe.Triton} GPU kernel 验证通过，已保留原版本。";
                    log(detail);
                    JsonFile.Write(statusPath, new OptionalDependencyStatus("PatchTritonVAE", true, detail));
                    return;
                }
                catch (Exception ex) when (ex is not OperationCanceledException && ex is not InsufficientSpaceException)
                { log("现有 Triton 验证失败，检查可用的锁定修复包：" + ex.Message); }
            }
            var wheel = RuntimeDependencies.SelectTriton(probe, out var reason);
            if (wheel is null)
            {
                log(reason);
                JsonFile.Write(statusPath, new OptionalDependencyStatus("PatchTritonVAE", false, reason));
                return;
            }
            // The existing package was absent or failed a real GPU kernel. Reinstall even
            // when its metadata already matches, so missing files are actually repaired.
            {
                var cache = Path.Combine(runtime, "cache", "wheels");
                Directory.CreateDirectory(cache);
                var destination = Path.Combine(cache, wheel.Filename);
                if (!await Downloads.Verify(destination, wheel.Size, wheel.Sha256, ct))
                {
                    if (File.Exists(destination)) File.Move(destination, destination + ".invalid-" + Guid.NewGuid().ToString("N"));
                    var requirement = Path.Combine(cache, "triton-" + wheel.Python + ".txt");
                    await File.WriteAllTextAsync(requirement, $"triton-windows=={wheel.Version} --hash=sha256:{wheel.Sha256}\n", ct);
                    await WithSources("Triton Windows", DownloadSources.PipIndexes(config), async source =>
                    {
                        var env = Env(config);
                        env["PIP_INDEX_URL"] = source;
                        env["PIP_CONSTRAINT"] = "";
                        await Commands.Run(config.Python, ["-m", "pip", "download", "--no-deps", "--only-binary=:all:", "--require-hashes", "--timeout", "20", "--retries", "1", "-r", requirement, "--dest", cache], config.ComfyRoot, log, ct, env);
                    }, ct);
                    if (!await Downloads.Verify(destination, wheel.Size, wheel.Sha256, ct)) throw new InvalidDataException("Triton wheel 大小或 SHA-256 不符。");
                }
                var installEnv = Env(config);
                installEnv["PIP_CONSTRAINT"] = "";
                await Commands.Run(config.Python, ["-m", "pip", "install", "--force-reinstall", "--no-deps", destination], config.ComfyRoot, log, ct, installEnv);
            }
            await RuntimeDependencies.ValidateTriton(config, runtime, ct, log);
            JsonFile.Write(statusPath, new OptionalDependencyStatus("PatchTritonVAE", true, "Triton GPU kernel 已验证；重启后检查节点加载。"));
        }
        catch (Exception ex) when (ex is not OperationCanceledException && ex is not InsufficientSpaceException)
        {
            var message = "可选节点 PatchTritonVAE 未就绪：" + ex.Message + "；基础生图不受影响，可在环境页重试修复。";
            log(message);
            JsonFile.Write(statusPath, new OptionalDependencyStatus("PatchTritonVAE", false, message));
        }
    }
    /// <summary>True when a ComfyUI owned by this launcher is still running; its venv must not be modified underneath it.</summary>
    private bool OwnedComfyRunning()
    {
        try
        {
            var file = Path.Combine(stateDir, "processes.json");
            if (!File.Exists(file)) return false;
            return JsonFile.Read<OwnedProcess[]>(file).Where(r => r.Role == "ComfyUI").Any(r =>
            {
                try { var p = Process.GetProcessById(r.Pid); return !p.HasExited && p.StartTime.ToUniversalTime().Ticks == r.StartTimeUtcTicks; }
                catch { return false; }
            });
        }
        catch { return false; }
    }
    private async Task<string> ResolveGit(LauncherConfig config, CancellationToken ct)
    {
        var found = Commands.Find("git.exe");
        if (found is not null)
        {
            try { await Commands.Run(found, ["--version"], stateDir, null, ct, timeout: TimeSpan.FromSeconds(30)); return found; }
            catch (Exception ex) when (ex is not OperationCanceledException) { log($"PATH 中的 Git 不可用（{ex.Message}），改用隔离工具。"); }
        }
        var resolved = await Tool("git", config, ct);
        await Commands.Run(resolved, ["--version"], stateDir, null, ct, timeout: TimeSpan.FromSeconds(30));
        return resolved;
    }
    public async Task Install(LauncherConfig config, bool fresh, CancellationToken ct)
    {
        config.RequireEnvironmentWrite();
        // Resolve ambiguous/incomplete Anima Tools installations before Python discovery
        // or preflight, preserving the established fail-fast contract of this entrypoint.
        var target = fresh && !string.IsNullOrWhiteSpace(config.InstallRoot) ? Path.Combine(config.InstallRoot, "ComfyUI") : config.ComfyRoot;
        if (!string.IsNullOrWhiteSpace(target)) PlanNodes(target, manifest);
        var installed = await Install(InstallationPlanner.Create(config, manifest, stateDir, fresh), ct);
        config.InstallRoot = installed.InstallRoot;
        config.RuntimeRoot = installed.RuntimeRoot;
        config.ComfyRoot = installed.ComfyRoot;
        config.Python = installed.Python;
        config.PythonExplicit = installed.PythonExplicit;
        config.ManagedComfy = installed.ManagedComfy;
        config.ComfyArguments = installed.ComfyArguments;
    }
    public async Task<LauncherConfig> Install(InstallationPlan plan, CancellationToken ct)
    {
        RuntimeArtifactPlanning.ValidateIdentity(plan);
        importedPipBaseline = null;
        var config = plan.CreateConfig();
        config.RequireEnvironmentWrite();
        using var environmentLease = await ExternalRepairBackup.AcquireEnvironmentAsync(config, ct);
        featureDependencyCheckpoint = FeaturePreparation.IsFeaturePlan(plan);
        includeWorkbenchDependencies = plan.WorkbenchDependencyContractVersion > 0 && !config.HasIsolatedWorkbench;
        installationDependenciesPath = null;
        featureScoped = plan.ResourcePolicyVersion > 0;
        OptionalFailures.Clear();
        plan = await InstallationPlanner.ResolveStableAsync(plan, manifest, stateDir, ct);
        manifest = NvidiaRuntimePreparation.WithoutDlssNode(plan.ResolvedRuntime ?? manifest);
        plan = await RuntimeArtifactPlanning.PrepareAsync(plan, manifest, ct);
        await RuntimeArtifactPlanning.ValidateHostAsync(plan, manifest, ct);
        activeDependencies = plan.Dependencies;
        config = plan.CreateConfig();
        var fresh = plan.Fresh;
        var managedBootstrap = fresh ? manifest.BootstrapConstraints : null;
        var managedBase = fresh ? manifest.ManagedBaseConstraints ?? [] : [];
        var fixedGpu = fresh ? ManagedRuntimeBaseline.GpuConstraints(manifest) : [];
        if (managedBootstrap is not null)
        {
            var hardware = await ManagedCudaHardware.CheckAsync(config, manifest, ct);
            if (hardware.Any(issue => issue.Blocking))
                throw new InstallationPlanChangedException(string.Join("\n", hardware.Where(issue => issue.Blocking).Select(issue => issue.Message)));
            if (activeDependencies is null || !ManagedRuntimeBaseline.SameConstraints(activeDependencies.BootstrapConstraints, managedBootstrap)
                || !ManagedRuntimeBaseline.SameConstraints(activeDependencies.ManagedBaseConstraints, managedBase))
                throw new InstallationPlanChangedException("安装计划缺少新建受管环境的固定引导依赖或基础依赖，请重新检查。");
            config.Python = Path.Combine(config.ComfyRoot, ".venv", "Scripts", "python.exe");
            await PythonRuntimeInstallation.ValidateManagedVenvAsync(config, PythonRuntimeInstallation.Resolve(manifest), ct);
            if (File.Exists(config.Python))
                ManagedRuntimeBaseline.RequireVersions(fixedGpu, await DependencyPlans.InventoryAsync(config, ct), allowMissing: true,
                    "当前虚拟环境含不同的 GPU 运行时，已保留原环境");
        }
        if (featureDependencyCheckpoint)
        {
            installationDependenciesPath = FeatureDependencyCheckpoint.Open(plan, stateDir);
            if (File.Exists(installationDependenciesPath))
            {
                activeDependencies = JsonFile.Read<ComfyDependencySnapshot>(installationDependenciesPath);
                if (!activeDependencies.Resolved || activeDependencies.PlanVersion != 1)
                    throw new InvalidDataException("功能准备的固定依赖记录不完整，已保留原文件，请重新检查。");
            }
        }
        else if (fresh && activeDependencies is not null)
        {
            installationDependenciesPath = InstallationDependencyRecovery.CheckpointPath(config.ComfyRoot, activeDependencies.ComfyCommit, stateDir);
            if (File.Exists(installationDependenciesPath))
            {
                var savedDependencies = JsonFile.Read<ComfyDependencySnapshot>(installationDependenciesPath);
                InstallationDependencyRecovery.ValidateInputs(savedDependencies, activeDependencies);
                if (plan.ReviewedDependencyAdditions is { } approval)
                {
                    savedDependencies = InstallationDependencyRecovery.Apply(savedDependencies, approval,
                        await InstallationDependencyRecovery.CurrentEnvironment(config, savedDependencies, ct));
                    JsonFile.Write(installationDependenciesPath, savedDependencies);
                }
                activeDependencies = savedDependencies;
            }
        }
        config.Validate();
        Safety.ValidateRuntime(manifest);
        if (string.IsNullOrWhiteSpace(config.ComfyRoot)) throw new InvalidDataException("请先选择文件夹。新建环境请选择安装位置，导入请选择整合包或 ComfyUI 目录。");
        config.ComfyRoot = Path.GetFullPath(config.ComfyRoot);
        var externalRepair = !fresh && config.ExternalEnvironmentMode == "repair";
        if (!externalRepair) ExternalRepairBackup.RequireNoPending(config, stateDir);
        else if (ComfyUpdateCoordinator.RequiresRecovery(new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").Previous(config))
            || new NodeUpdateCoordinator(stateDir, git ?? "git.exe").Previous(config)?.Status is "updating" or "restoring" or "rollback-failed")
            throw new InvalidOperationException("请先处理上次 ComfyUI 或节点更新的恢复记录。外部环境尚未更改。");
        // Resolve aliases before any external command or install mutation. An existing
        // ZIP install must never trigger a second clone into the canonical folder.
        var nodePlans = PlanNodes(config.ComfyRoot, manifest);
        var facePlan = nodePlans.SingleOrDefault(node => node.Repository.Id == ForbiddenVisionCompatibility.NodeId);
        if (facePlan is not null && Directory.Exists(facePlan.Directory))
            await ForbiddenVisionCompatibility.IsPatchedAsync(config, facePlan.Directory, ct);
        await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
        if (await ServiceManager.PortOpen(config.ComfyPort, ct) || OwnedComfyRunning()) throw new IOException("安装依赖前请先停止此环境的 ComfyUI，避免运行过程中改动 Python 包。");
        var preflight = await InstallationPlanner.PreflightAsync(plan, ct);
        if (!preflight.CanInstall) throw new InvalidOperationException(string.Join(Environment.NewLine, preflight.Issues.Where(i => i.Blocking).Select(i => i.Message)));
        if (externalRepair)
        {
            var backup = await ExternalRepairBackup.EnsureAsync(plan, nodePlans, preflight.Volumes, log, ct);
            log("外部环境修复备份：" + backup);
            try
            {
                importedPipBaseline = await ImportedPipHealth.FromRepairBackupAsync(config, backup, ct);
                foreach (var issue in importedPipBaseline) log("修复前备份记录的 Python 依赖问题：" + issue);
            }
            catch (CommandFailureException error)
            {
                log("修复前备份无法提供可核对的依赖检查记录，将执行严格的 pip check：" + error.Message);
                importedPipBaseline = [];
            }
            // Copying the complete interpreter may take minutes. Recheck that nobody
            // restarted the original environment before any installation writes.
            await new ComfyUpdateCoordinator(stateDir, git ?? "git.exe").EnsureStoppedAsync(config, ct);
            if (await ServiceManager.PortOpen(config.ComfyPort, ct)) throw new IOException("备份期间 ComfyUI 已启动。请停止服务后继续修复。");
            await ExternalRepairBackup.BeginTransactionAsync(plan, stateDir, backup, ct);
        }
        var runtimeDirectory = InstallationPlanner.ResolveRuntimeRoot(config, stateDir);
        Directory.CreateDirectory(runtimeDirectory);
        using var temporary = InstallationTemporaryDirectory.Enter(runtimeDirectory);
        log("安装临时目录：" + temporary.Path);
        Directory.CreateDirectory(Path.Combine(runtimeDirectory, "bin"));
        InstallationPlanner.PreserveCompletedStages(config, manifest, stateDir);
        var file = Path.Combine(stateDir, "install-state.json");
        if (File.Exists(file))
        {
            try
            {
                var last = JsonFile.Read<InstallJournal>(file);
                if (last.SchemaVersion == 1 && last.Status is "running" or "interrupted" && LauncherUpdateStore.SamePath(last.Root, config.ComfyRoot))
                    log($"上次安装未完成于「{last.Stage}」，本次重新校验并复用已验证的步骤。");
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or InvalidDataException or System.Text.Json.JsonException)
            { log("上次安装记录无法读取，重新校验冻结计划及现有文件：" + error.Message); }
        }
        if (!fresh)
        {
            if (string.IsNullOrWhiteSpace(config.Python)) throw new InvalidDataException("未找到 Python，请先选择该环境的 python.exe。");
            await ImportedPython.ValidateForWriteAsync(config, ct);
            // Fail fast on a bad interpreter instead of at the first pip call.
            await Commands.Run(config.Python, ["--version"], config.ComfyRoot, log, ct, timeout: TimeSpan.FromSeconds(30));
        }
        await Stage(config, "tools", "准备隔离安装工具", async () => { git = await ResolveGit(config, ct); if (fresh) uv = await Tool("uv", config, ct); });
        var importedPins = "";
        if (fresh)
        {
            await Stage(config, "comfy", "拉取锁定版本的 ComfyUI", () => Clone(manifest.Comfy with { Url = config.CustomRepository.Length > 0 ? config.CustomRepository : manifest.Comfy.Url }, config.ComfyRoot, config, ct));
            if (activeDependencies is not null)
            {
                static string Normalize(string text) => text.Replace("\r\n", "\n").Trim();
                if (Normalize(File.ReadAllText(Path.Combine(config.ComfyRoot, "requirements.txt"))) != Normalize(activeDependencies.RequirementsText)
                    || Normalize(File.ReadAllText(Path.Combine(config.ComfyRoot, "manager_requirements.txt"))) != Normalize(activeDependencies.ManagerRequirementsText))
                    throw new InvalidDataException("检出的 ComfyUI 依赖文件与已检查的稳定版快照不同，已停止安装。");
            }
            await Stage(config, "python", "安装 Python 并创建独立虚拟环境", () => InstallPython(config, ct));
            config.ManagedComfy = true;
            EnsureConstraints(config, importedPins); // PIP_CONSTRAINT is injected into every pip call; the file must exist first.
            await Stage(config, "torch", "安装锁定 CUDA / PyTorch", async () =>
            {
                await Pip(config, managedBootstrap is null ? ["setuptools", "wheel"]
                    : managedBootstrap.Concat(managedBase.Where(pin => pin.StartsWith("pip==", StringComparison.Ordinal))), ct);
                var wheels = new List<string>();
                foreach (var wheel in manifest.TorchWheels)
                {
                    var destination = await ArtifactCache.FetchAsync(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), wheel, config, downloads, progress, ct);
                    wheels.Add(destination);
                }
                await Pip(config, wheels, ct);
                if (managedBootstrap is not null)
                {
                    ManagedRuntimeBaseline.RequireVersions(fixedGpu.Concat(managedBootstrap), await DependencyPlans.InventoryAsync(config, ct),
                        allowMissing: false, "安装结果与固定 GPU 和引导依赖版本不同");
                    await ManagedCudaHardware.VerifyRuntimeAsync(config, manifest, ct);
                }
            });
            importedPins = await Commands.Run(config.Python, ["-B", "-c", "import importlib.metadata as m; print(chr(10).join(n+'=='+m.version(n) for n in ['torch','torchvision','torchaudio'] if m.packages_distributions().get(n)))"], config.ComfyRoot, null, ct);
            if (!config.LaunchArgumentsConfigured && !ComfyLaunchArguments.ManagerEnabled(config.ComfyArguments)) config.ComfyArguments.Add("--enable-manager");
        }
        else
        {
            // Adding a missing node must not silently replace an imported GPU runtime.
            importedPins = await Commands.Run(config.Python, ["-c", "import importlib.metadata as m; print(chr(10).join(n+'=='+m.version(n) for n in ['torch','torchvision','torchaudio'] if m.packages_distributions().get(n)))"], config.ComfyRoot, null, ct);
            File.WriteAllLines(Path.Combine(config.ComfyRoot, ".anima-constraints.txt"), ConstraintsFor(false, manifest, importedPins));
        }
        var custom = Path.Combine(config.ComfyRoot, "custom_nodes");
        Directory.CreateDirectory(custom);
        // Supported by Impact's installers and prestartup; avoid unselected model downloads.
        var skip = Path.Combine(custom, "skip_download_model");
        var hadSkip = File.Exists(skip);
        if (!hadSkip) File.WriteAllText(skip, "Model downloads are managed by Comfy Image Atelier.\n");
        Task InstallNode(NodeInstallPlan node) => Stage(config, "nodes", "安装节点 " + node.Repository.Id, async () =>
        {
            if (node.PreserveExisting)
            {
                log($"保留已有节点源码 {node.Repository.Id}：{node.Directory}");
                if (node.Repository.Id == ForbiddenVisionCompatibility.NodeId)
                    await ForbiddenVisionCompatibility.CheckOrApply(config, stateDir, node.Directory, true, ct);
            }
            else
            {
                ct.ThrowIfCancellationRequested();
                if (PreserveSupersededNodeStage(plan, node) is { } backup) log("已保留旧提交的节点暂存目录：" + backup);
                await Clone(node.Repository, node.Directory, config, ct, externalRepair: !fresh && config.ExternalEnvironmentMode == "repair");
            }
        });
        if (featureDependencyCheckpoint)
        {
            // Every explicitly requested feature is required here. Resolve the whole
            // selected graph once; replaying earlier optional groups could undo later pins.
            foreach (var node in nodePlans)
                await InstallNode(node);
            await InstallCombinedDependencies(config, importedPins, ComfyLaunchArguments.ManagerEnabled(config.ComfyArguments), ct);
            await WithInstallationCheckpoint(config, async () =>
            {
                await CompleteNodeInstallers(config, nodePlans, ct);
                await SesquiRuntimePreparation.PrepareAsync(config, manifest, runtimeDirectory, downloads, log, progress, ct);
                if (manifest.Nodes.Any(node => node.Id == PromptAssistantCompatibility.NodeId)
                    && PromptAssistantCompatibility.ResolveDirectory(config.ComfyRoot) is { } assistant)
                    await PromptAssistantCompatibility.CheckOrApply(config, stateDir, assistant, true, ct);
                if (plan.Features.Contains("nvidia"))
                {
                    var native = await NvidiaRuntimePreparation.PrepareAsync(config, runtimeDirectory, downloads, log, progress, ct, plan.Features);
                    if (!native.Ready) throw new InvalidOperationException(native.Detail);
                }
            });
        }
        else if (featureScoped)
        {
            var selectedRuntime = manifest;
            var coreFeatures = fresh && config.SelectedProfile == "anima" ? new[] { "sesqui" } : Array.Empty<string>();
            var baseline = SetupFeatures.SelectRuntime(selectedRuntime, coreFeatures);
            async Task PrepareNodes(RuntimeManifest scope, IEnumerable<NodeInstallPlan> planned)
            {
                manifest = scope;
                var items = planned.ToArray();
                foreach (var node in items)
                    await InstallNode(node);
                await InstallCombinedDependencies(config, importedPins, fresh || ComfyLaunchArguments.ManagerEnabled(config.ComfyArguments), ct);
                await WithInstallationCheckpoint(config, () => CompleteNodeInstallers(config, items, ct));
            }
            await PrepareNodes(baseline, nodePlans.Where(node => baseline.Nodes.Any(item => item.Id == node.Repository.Id)));
            if (baseline.Nodes.Any(node => node.Id == "SesquiLSR"))
            {
                await SesquiRuntimePreparation.PrepareAsync(config, baseline, runtimeDirectory, downloads, log, progress, ct);
                if (selectedRuntime.MossSesqui)
                    await PrepareOptional("sesqui", () => SesquiRuntimePreparation.PrepareAsync(config, selectedRuntime, runtimeDirectory, downloads, log, progress, ct));
            }
            async Task PrepareOptional(string feature, Func<Task> prepare)
            {
                try
                {
                    using var optionalScope = optionalDownloadScope?.Invoke();
                    await prepare();
                }
                catch (OperationCanceledException) { throw; }
                catch (Exception error) when (error is IOException or InvalidDataException or InvalidOperationException or UnauthorizedAccessException or System.ComponentModel.Win32Exception)
                {
                    var issue = new SetupRuntimeIssue(feature, "可选功能尚未准备：" + feature + "：" + DiagnosticRedaction.Text(error.Message), SetupFeatures.Prefix + feature);
                    OptionalFailures.Add(issue);
                    log(issue.Message);
                }
            }
            foreach (var group in nodePlans.Where(node => !baseline.Nodes.Any(item => item.Id == node.Repository.Id))
                .GroupBy(node => SetupFeatures.NodeFeature(node.Repository.Id)!))
            {
                await PrepareOptional(group.Key, async () =>
                {
                    var scope = selectedRuntime with { Nodes = baseline.Nodes.Concat(group.Select(node => node.Repository)).DistinctBy(node => node.Id).ToArray() };
                    await PrepareNodes(scope, group);
                    if (group.Key == "sesqui") await SesquiRuntimePreparation.PrepareAsync(config, selectedRuntime, runtimeDirectory, downloads, log, progress, ct);
                    if (group.Key == "prompt-assistant" && PromptAssistantCompatibility.ResolveDirectory(config.ComfyRoot) is { } assistant)
                        await PromptAssistantCompatibility.CheckOrApply(config, stateDir, assistant, true, ct);
                    if (group.Key == "nvidia")
                    {
                        await WithInstallationCheckpoint(config, async () =>
                        {
                            var native = await NvidiaRuntimePreparation.PrepareAsync(config, runtimeDirectory, downloads, log, progress, ct, [group.Key]);
                            if (!native.Ready) throw new InvalidOperationException(native.Detail);
                        });
                    }
                });
            }
            manifest = selectedRuntime;
        }
        else
        {
            foreach (var node in nodePlans)
                await InstallNode(node);
            await InstallCombinedDependencies(config, importedPins, fresh || ComfyLaunchArguments.ManagerEnabled(config.ComfyArguments), ct);
            await WithInstallationCheckpoint(config, () => CompleteNodeInstallers(config, nodePlans, ct));
            if (plan.RuntimeArtifactsIdentity.Length > 0)
                await Stage(config, "nodes", "验证潜空间放大权重",
                    () => SesquiRuntimePreparation.PrepareAsync(config, manifest, runtimeDirectory, downloads, log, progress, ct));
            await WithInstallationCheckpoint(config, () => Stage(config, "nodes", "检查可选 Triton 加速依赖", () => RepairOptionalDependencies(config, ct)));
            var assistantDirectory = PromptAssistantCompatibility.ResolveDirectory(config.ComfyRoot);
            if (assistantDirectory is not null)
                await Stage(config, "nodes", "验证提示词助手纯模板兼容", () => PromptAssistantCompatibility.CheckOrApply(config, stateDir, assistantDirectory, true, ct));
            if (plan.RuntimeArtifactsIdentity.Length > 0 && manifest.Nodes.Any(node => node.Id == "nvidia-rtx-vsr-pro"))
                await WithInstallationCheckpoint(config, () => Stage(config, "nodes", "准备并验证 NVIDIA 运行库",
                    async () =>
                    {
                        var native = await NvidiaRuntimePreparation.PrepareAsync(config, runtimeDirectory, downloads, log, progress, ct, ["nvidia"]);
                        if (native.Supported && !native.Ready) throw new InvalidOperationException(native.Detail);
                    }));
        }
        setupProgress?.Invoke(new("nodes", "必要节点已准备就绪", SetupStageStatus.Complete));
        await Stage(config, "validation", "验证运行依赖", async () =>
        {
            await Commands.Run(config.Python, ["-c", "import aiohttp,yaml,torch; print('PyTorch:',torch.__version__); print('GPU:',torch.cuda.is_available())" + (fresh ? "; assert torch.cuda.is_available()" : "")], config.ComfyRoot, log, ct);
            if (managedBootstrap is not null)
            {
                var installed = await DependencyPlans.InventoryAsync(config, ct);
                ManagedRuntimeBaseline.RequireVersions(fixedGpu.Concat(managedBootstrap), installed,
                    allowMissing: false, "最终环境与固定 GPU 和引导依赖版本不同");
                ManagedRuntimeBaseline.RequireVersions(managedBase, installed, allowMissing: true, "最终环境与固定基础依赖版本不同");
            }
            // New feature installs validate their resolved dependency scope and the
            // running core. A failed optional package must not become a global gate.
            if (fresh && !featureScoped) await Commands.Run(config.Python, ["-m", "pip", "check"], config.ComfyRoot, log, ct);
            if (importedPipBaseline is not null && activeDependencies is { } health)
                await ImportedPipHealth.ValidateAsync(config, health, ct, log);
        });
        InstallationPlanner.MarkStableInstallComplete(config, stateDir);
        if (externalRepair) await ExternalRepairBackup.CompleteTransactionAsync(config, stateDir, plan.ExternalRepairBackupId, ct);
        return config;
    }
}
