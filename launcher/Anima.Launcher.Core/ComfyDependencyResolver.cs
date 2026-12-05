using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

public static class ComfyDependencyResolver
{
    private static readonly Regex IncludeLine = new(@"(?m)^(\s*(?:-r\s*|--requirement[= ]+|-c\s*|--constraint[= ]+))([^\r\n]+)$", RegexOptions.Compiled);
    public static IReadOnlyList<string> ExistingNodeRequirements(LauncherConfig config)
    {
        var custom = Path.Combine(config.ComfyRoot, "custom_nodes");
        if (!Directory.Exists(custom)) return [];
        return Directory.EnumerateDirectories(custom).Where(path => !Path.GetFileName(path).StartsWith('.')
            && !Path.GetFileName(path).EndsWith(".disabled", StringComparison.OrdinalIgnoreCase)
            && (File.GetAttributes(path) & FileAttributes.Hidden) == 0)
            .Select(path => Path.Combine(path, "requirements.txt")).Where(File.Exists).Order(StringComparer.OrdinalIgnoreCase).ToArray();
    }

    private static string? IncludePath(string source, string value)
    {
        value = Regex.Replace(value, @"\s+#.*$", "").Trim().Trim('"', '\'');
        if (Uri.TryCreate(value, UriKind.Absolute, out var uri) && uri.Scheme is "https" or "http") return null;
        return Path.GetFullPath(Path.Combine(Path.GetDirectoryName(source)!, value));
    }

    public static IReadOnlyList<string> RequirementFiles(IEnumerable<string> requirements)
    {
        var files = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        void Read(string path)
        {
            path = Path.GetFullPath(path);
            if (!files.Add(path)) return;
            foreach (Match include in IncludeLine.Matches(File.ReadAllText(path)))
                if (IncludePath(path, include.Groups[2].Value) is { } child) Read(child);
        }
        foreach (var file in requirements) Read(file);
        return files.Order(StringComparer.OrdinalIgnoreCase).ToArray();
    }
    public static string NormalizeName(string name) => Regex.Replace(name, "[-_.]+", "-").ToLowerInvariant();

    internal static string ConflictDetail(CommandFailureException failure)
    {
        // pip puts its dependency explanation on stdout and the summary on stderr.
        var lines = failure.StandardOutput.Replace("\r", "").Split('\n');
        var marker = Array.FindIndex(lines, line => line.Contains("The conflict is caused by:", StringComparison.OrdinalIgnoreCase));
        var requirements = marker < 0 ? [] : lines.Skip(marker + 1).TakeWhile(line => line.Trim().Length > 0)
            .Select(line => line.Trim()).Take(12).ToArray();
        return requirements.Length == 0 ? failure.Message : string.Join("；", requirements);
    }
    public static string[] MergeConstraints(IEnumerable<string> installed, JsonElement report)
    {
        var pins = new SortedDictionary<string, string>(StringComparer.Ordinal);
        foreach (var line in installed)
        {
            var split = line.Split("==", 2);
            if (split.Length == 2 && Regex.IsMatch(split[0], "^[A-Za-z0-9_.-]+$") && Regex.IsMatch(split[1], "^[A-Za-z0-9.+!-]+$"))
                pins[NormalizeName(split[0])] = split[1];
        }
        foreach (var item in report.GetProperty("install").EnumerateArray())
        {
            var metadata = item.GetProperty("metadata");
            pins[NormalizeName(metadata.GetProperty("name").GetString()!)] = metadata.GetProperty("version").GetString()!;
        }
        return pins.Select(pair => pair.Key + "==" + pair.Value).ToArray();
    }

    public static string NodeRequirementsIdentity(IEnumerable<string> requirements, string? sam2Commit = null,
        IReadOnlyDictionary<string, string>? logicalPaths = null)
    {
        var files = RequirementFiles(requirements);
        if (files.Count == 0) return "";
        string Logical(string path)
        {
            if (logicalPaths is null) return path;
            foreach (var pair in logicalPaths.OrderByDescending(pair => pair.Key.Length))
            {
                var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(pair.Key));
                if (path.Equals(root, StringComparison.OrdinalIgnoreCase) || path.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                    return Path.GetFullPath(Path.Combine(pair.Value, Path.GetRelativePath(root, path)));
            }
            return path;
        }
        var inputs = files.Select(path => (Path: Logical(path), Text: File.ReadAllText(path))).OrderBy(item => item.Path, StringComparer.OrdinalIgnoreCase).ToArray();
        if (inputs.Select(item => item.Path).Distinct(StringComparer.OrdinalIgnoreCase).Count() != inputs.Length)
            throw new InvalidDataException("节点预检路径映射发生冲突。");
        var input = string.Join("\n", inputs.Select(item => item.Path + "\n" + item.Text)) + "\nSAM2=" + sam2Commit;
        if (inputs.Any(item => NvidiaRuntimePreparation.HasVfxRequirement(item.Text))) input += "\nNVIDIA_VFX=" + NvidiaRuntimePreparation.RequirementsIdentity;
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(input))).ToLowerInvariant();
    }

    public static string PrepareNodeRequirements(string path, string directory, string? sam2Commit, string? sam2Directory = null)
    {
        var files = RequirementFiles([path]);
        if (!files.Any(file => NvidiaRuntimePreparation.HasVfxRequirement(File.ReadAllText(file))
            || sam2Commit is not null && Installer.PinSam2(File.ReadAllText(file), sam2Commit) is not null)) return path;
        Directory.CreateDirectory(directory);
        // Rewrite the include graph only when a source runtime needs pinning. Absolute include paths
        // preserve its original meaning, including nested files and cyclic references.
        var destinations = files.ToDictionary(file => file, file => Path.Combine(directory,
            Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(file)))[..16] + ".txt"), StringComparer.OrdinalIgnoreCase);
        foreach (var file in files)
        {
            var content = File.ReadAllText(file);
            var pinned = sam2Commit is null ? content : Installer.PinSam2(content, sam2Commit) ?? content;
            pinned = NvidiaRuntimePreparation.PinRequirements(pinned);
            if (sam2Directory is not null)
                pinned = pinned.Replace("SAM-2 @ git+" + DependencySources.Sam2Url + "@" + sam2Commit,
                    "SAM-2 @ " + new Uri(Path.GetFullPath(sam2Directory) + Path.DirectorySeparatorChar).AbsoluteUri);
            pinned = IncludeLine.Replace(pinned, match => IncludePath(file, match.Groups[2].Value) is { } child
                ? match.Groups[1].Value + '"' + destinations[child] + '"' : match.Value);
            File.WriteAllText(destinations[file], pinned);
        }
        return destinations[Path.GetFullPath(path)];
    }

    public static async Task<ComfyDependencySnapshot> ResolveAsync(LauncherConfig config, ComfyDependencySnapshot snapshot,
        string cacheRoot, CancellationToken ct, Action<string>? log = null, IEnumerable<string>? nodeRequirements = null,
        IDictionary<string, string>? environment = null, string? sam2Commit = null, IReadOnlyDictionary<string, string>? logicalPaths = null,
        Action<DependencyProgress>? dependencyProgress = null, bool? includeWorkbench = null, RuntimeManifest? managedRuntime = null)
    {
        Safety.Commit(snapshot.ComfyCommit);
        if (snapshot.ComfySourceKind is not ("git" or "requirements")) throw new InvalidDataException("依赖快照的 ComfyUI 来源类型无效。");
        // Existing resolved plans without this field retain their exact reviewed inputs.
        // New installation plans explicitly select this policy, including before resolution.
        var checkWorkbench = includeWorkbench ?? (!config.HasIsolatedWorkbench && (!snapshot.Resolved || snapshot.WorkbenchDependencyContractVersion > 0));
        var workbench = checkWorkbench ? await WorkbenchDependencies.ReadAsync(config, ct) : new WorkbenchDependencyContract("", "");
        if (snapshot.Resolved && snapshot.WorkbenchDependencyContractVersion > 0 && checkWorkbench
            && (snapshot.WorkbenchRequirementsIdentity != workbench.Identity || snapshot.WorkbenchRequirementsText != workbench.RequirementsText))
            throw new InvalidOperationException("工作台依赖声明在检查后已变化，请重新检查依赖计划；原计划保持不变。");
        var workbenchDistribution = checkWorkbench ? await WorkbenchDistribution.PreparePlanAsync(config, ct, cacheRoot) : null;
        if (snapshot.Resolved && checkWorkbench) snapshot = await WorkbenchDistribution.BindAsync(config, snapshot, ct, cacheRoot);
        bool SameWorkbench(ComfyDependencySnapshot value) => value.WorkbenchDependencyContractVersion == (checkWorkbench ? 1 : 0)
            && value.WorkbenchRequirementsIdentity == workbench.Identity && value.WorkbenchRequirementsText == workbench.RequirementsText
            && (!checkWorkbench || value.WorkbenchDistributionScopeVersion == 1
                && value.WorkbenchDistribution?.InputIdentity == workbenchDistribution?.InputIdentity
                && value.WorkbenchDistribution?.Metadata == workbenchDistribution?.Metadata);
        var reporter = new DependencyProgressReporter(dependencyProgress, log);
        reporter.Phase("resolving", "正在检查已安装依赖与固定版本");
        var (identity, installed, gpu) = await DependencyPlans.ReadEnvironmentAsync(config, ct);
        var bootstrap = snapshot.BootstrapConstraints ?? (managedRuntime is null ? [] : ManagedRuntimeBaseline.ExistingBootstrap(config, managedRuntime, installed));
        var baseConstraints = snapshot.ManagedBaseConstraints ?? [];
        ManagedRuntimeBaseline.RequireVersions(bootstrap, installed, allowMissing: false, "受管环境的引导依赖与计划不同");
        ManagedRuntimeBaseline.RequireVersions(baseConstraints, installed, allowMissing: true, "现有安装的基础依赖偏离固定版本");
        ManagedRuntimeBaseline.RequireVersions(baseConstraints, snapshot.Constraints, allowMissing: true, "固定依赖记录与基础版本不同");
        if (bootstrap.Length > 0 && snapshot.BootstrapConstraints is null)
        {
            if (snapshot.Resolved)
                ManagedRuntimeBaseline.RequireVersions(bootstrap, snapshot.Constraints, allowMissing: false, "原依赖计划未保留当前引导依赖版本，请重新检查");
            else snapshot = snapshot with { BootstrapConstraints = bootstrap };
        }
        var bootstrapIdentity = bootstrap.Length == 0 ? "" : "\nMANAGED_BOOTSTRAP=" + string.Join("\n", bootstrap.Order(StringComparer.Ordinal));
        var baseIdentity = baseConstraints.Length == 0 ? "" : "\nMANAGED_BASE=" + string.Join("\n", baseConstraints.Order(StringComparer.Ordinal));
        bool SameManagedLocks(ComfyDependencySnapshot value) => ManagedRuntimeBaseline.SameConstraints(value.BootstrapConstraints, bootstrap)
            && ManagedRuntimeBaseline.SameConstraints(value.ManagedBaseConstraints, baseConstraints);
        var additional = (nodeRequirements ?? []).Select(Path.GetFullPath).Distinct(StringComparer.OrdinalIgnoreCase).Order(StringComparer.OrdinalIgnoreCase).ToArray();
        var nodeIdentity = NodeRequirementsIdentity(additional, sam2Commit, logicalPaths);
        if (snapshot.Resolved)
        {
            if (snapshot.PythonIdentity != identity) throw new InvalidOperationException("Python 或 GPU 版本已变化，请重新检查依赖计划。");
            DependencyPlans.ValidateEnvironment(snapshot, installed);
            if (snapshot.NodeRequirementsIdentity == nodeIdentity && SameWorkbench(snapshot))
            {
                reporter.Complete("已复用固定依赖计划");
                return snapshot;
            }
        }
        var key = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(identity + "\n" + snapshot.ComfyCommit + "\n" + snapshot.RequirementsText + "\n" + snapshot.ManagerRequirementsText
            + (snapshot.ComfySourceKind == "git" ? "" : "\nCOMFY_SOURCE=" + snapshot.ComfySourceKind)
            + (nodeIdentity.Length == 0 ? "" : "\n" + nodeIdentity) + bootstrapIdentity + baseIdentity
            + (checkWorkbench ? "\nWORKBENCH_CONTRACT_V1=" + workbench.Identity + "\n" + workbench.RequirementsText
                + "\nWORKBENCH_DISTRIBUTION_V1=" + WorkbenchDistribution.Identity(workbenchDistribution) : "")))).ToLowerInvariant();
        var root = Path.Combine(cacheRoot, "dependency-plans", key);
        var saved = Path.Combine(root, "resolved.json");
        // Older installers placed both plans and pip downloads one extra level down. Reuse
        // their frozen plan rather than resolving the same reviewed inputs a second time.
        var legacySaved = Path.Combine(cacheRoot, "dependencies", "dependency-plans", key, "resolved.json");
        var existingPath = File.Exists(saved) ? saved : legacySaved;
        if (File.Exists(existingPath))
        {
            var existing = JsonFile.Read<ComfyDependencySnapshot>(existingPath);
            if (checkWorkbench) existing = await WorkbenchDistribution.BindAsync(config, existing, ct, cacheRoot);
            if (!existing.Resolved || existing.PythonIdentity != identity || existing.ComfyCommit != snapshot.ComfyCommit || existing.ComfySourceKind != snapshot.ComfySourceKind
                || existing.NodeRequirementsIdentity != nodeIdentity || !SameWorkbench(existing) || !SameManagedLocks(existing))
                throw new InvalidDataException("已有依赖快照身份不匹配，已保留原文件。");
            try
            {
                DependencyPlans.ValidateEnvironment(existing, installed);
                reporter.Complete("已复用缓存中的固定依赖计划");
                return existing;
            }
            catch (InvalidOperationException) when (!snapshot.Resolved || snapshot.NodeRequirementsIdentity != nodeIdentity || !SameWorkbench(snapshot))
            {
                // A new review may follow a deliberate environment change. Keep the old approved plan,
                // and give the new baseline its own cache key instead of asking to recheck forever.
                key = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(key + "\n" + string.Join("\n", installed)))).ToLowerInvariant();
                root = Path.Combine(cacheRoot, "dependency-plans", key);
                saved = Path.Combine(root, "resolved.json");
                if (File.Exists(saved))
                {
                    var reviewed = JsonFile.Read<ComfyDependencySnapshot>(saved);
                    if (checkWorkbench) reviewed = await WorkbenchDistribution.BindAsync(config, reviewed, ct, cacheRoot);
                    if (reviewed.PythonIdentity != identity || reviewed.NodeRequirementsIdentity != nodeIdentity || reviewed.ComfyCommit != snapshot.ComfyCommit || reviewed.ComfySourceKind != snapshot.ComfySourceKind || !SameWorkbench(reviewed) || !SameManagedLocks(reviewed))
                        throw new InvalidDataException("新检查的依赖快照身份不符。");
                    DependencyPlans.ValidateEnvironment(reviewed, installed);
                    reporter.Complete("已复用当前环境的依赖计划");
                    return reviewed;
                }
            }
        }
        Directory.CreateDirectory(root);
        using var temporary = InstallationTemporaryDirectory.Enter(Path.GetDirectoryName(Path.GetFullPath(cacheRoot))!);
        // Keep pip's transient input paths short. Preserve its working directory so
        // relative source paths in third-party requirements retain their meaning.
        var inputs = Directory.CreateDirectory(Path.Combine(temporary.Path, "r-" + Guid.NewGuid().ToString("N")[..8])).FullName;
        var requirements = Path.Combine(inputs, "requirements.txt");
        var manager = Path.Combine(inputs, "manager_requirements.txt");
        var constraints = Path.Combine(inputs, "gpu-constraints.txt");
        File.WriteAllText(requirements, snapshot.RequirementsText);
        File.WriteAllText(manager, snapshot.ManagerRequirementsText);
        var workbenchRequirements = checkWorkbench ? Path.Combine(inputs, "workbench.txt") : null;
        if (workbenchRequirements is not null) File.WriteAllText(workbenchRequirements, workbench.RequirementsText);
        var gpuPins = gpu.Length > 0 ? gpu : snapshot.Constraints.Where(line => Regex.IsMatch(line, @"^(torch|torchvision|torchaudio)==", RegexOptions.IgnoreCase));
        var pinsForResolution = gpuPins.Concat(bootstrap);
        File.WriteAllLines(constraints, baseConstraints.Length == 0 ? pinsForResolution
            : ManagedRuntimeBaseline.CombineConstraints(pinsForResolution.Concat(baseConstraints)));
        string? sam2Directory = null;
        if (sam2Commit is not null && RequirementFiles(additional).Any(file => Installer.PinSam2(File.ReadAllText(file), sam2Commit) is not null))
        {
            reporter.Phase("preparing", "正在准备固定版本的 SAM-2 源码");
            sam2Directory = await DependencySources.PrepareAsync(DependencySources.Sam2Url, sam2Commit, cacheRoot, config, ct, reporter.Log, environment);
        }
        var additionalFiles = additional.Select(path => PrepareNodeRequirements(path, Path.Combine(inputs, "nodes"), sam2Commit, sam2Directory)).ToArray();
        var needsGit = RequirementFiles(additionalFiles).Any(path => File.ReadAllText(path).Contains("git+https://github.com/", StringComparison.OrdinalIgnoreCase));
        var reportPath = Path.Combine(inputs, "report.json");
        var offline = environment?.TryGetValue("PIP_NO_INDEX", out var noIndex) == true && noIndex == "1";
        var indexes = offline ? DownloadSources.PipIndexes(config) : await DependencyPackageSources.SelectIndexesAsync(config,
            new[] { requirements, manager }.Concat(additionalFiles).Concat(workbenchRequirements is null ? [] : new[] { workbenchRequirements }), ct, reporter.Log);
        var result = await WithPackageSourcesAsync(indexes,
            needsGit ? DownloadSources.GitCandidates("https://github.com/", config) : new[] { "https://github.com/" }, async (index, gitSource) =>
        {
            reporter.Phase("resolving", "正在解析 ComfyUI、Manager 与节点依赖", index);
            reporter.Log("解析当前稳定版依赖（保留已安装 GPU 运行时）：" + index);
            var env = environment is null ? new Dictionary<string, string>() : new Dictionary<string, string>(environment);
            env["PIP_INDEX_URL"] = index; env["PIP_EXTRA_INDEX_URL"] = ""; env["PIP_CONSTRAINT"] = new Uri(constraints).AbsoluteUri;
            env["PIP_CONFIG_FILE"] = OperatingSystem.IsWindows() ? "NUL" : "/dev/null";
            env["PIP_CACHE_DIR"] = Path.Combine(cacheRoot, "pip"); env["TEMP"] = temporary.Path; env["TMP"] = temporary.Path;
            Installer.ConfigureGitEnvironment(env, gitSource);
            NetworkPolicySnapshot.Capture(config).AddEnvironment(env, new Uri(index));
            var arguments = new List<string> { "-m", "pip", "install", "--dry-run", "--disable-pip-version-check", "--timeout", "20", "--retries", "1", "--report", reportPath,
                "--index-url", index, "-r", requirements, "-r", manager };
            if (additionalFiles.Where((file, i) => file != additional[i]).Any()) arguments.Add("--no-build-isolation");
            foreach (var file in additionalFiles) { arguments.Add("-r"); arguments.Add(file); }
            if (workbenchRequirements is not null) { arguments.Add("-r"); arguments.Add(workbenchRequirements); }
            try { await Commands.Run(config.Python, arguments, config.ComfyRoot, reporter.Log, ct, env); }
            catch (CommandFailureException error) when (error.Kind == ProcessFailureKind.DependencyConflict)
            {
                var sources = new List<string> { Path.Combine(config.ComfyRoot, "requirements.txt") };
                if (!string.IsNullOrWhiteSpace(snapshot.ManagerRequirementsText)) sources.Add(Path.Combine(config.ComfyRoot, "manager_requirements.txt"));
                sources.AddRange(additional);
                if (workbenchRequirements is not null && config.AppRoot.Length > 0) sources.Add(Path.Combine(config.AppRoot, "pyproject.toml"));
                throw new InvalidOperationException($"依赖版本冲突：{ConflictDetail(error)}\n参与解析的声明：{string.Join("、", sources)}", error);
            }
            using var report = JsonDocument.Parse(File.ReadAllText(reportPath));
            var pins = MergeConstraints(installed, report.RootElement);
            foreach (var pin in gpu) if (!pins.Contains(pin, StringComparer.OrdinalIgnoreCase)) throw new InvalidOperationException("依赖解析试图改变已有 GPU 版本，已中止。");
            ManagedRuntimeBaseline.RequireVersions(bootstrap, pins, allowMissing: false, "依赖解析试图改变受管引导依赖");
            ManagedRuntimeBaseline.RequireVersions(baseConstraints, pins, allowMissing: true, "依赖解析试图改变受管环境的基础依赖");
            var packages = await DependencyPlans.ReadReportAsync(report.RootElement, ct, sam2Directory, sam2Commit);
            var resolved = snapshot with { Constraints = pins, Resolved = true, PythonIdentity = identity, NodeRequirementsIdentity = nodeIdentity,
                PlanVersion = 1, PackageIndex = index, GitSource = gitSource, EnvironmentPackages = installed, Packages = packages,
                TransportIdentity = DependencyPlans.TransportIdentity(config), WorkbenchDependencyContractVersion = checkWorkbench ? 1 : 0,
                WorkbenchRequirementsText = workbench.RequirementsText, WorkbenchRequirementsIdentity = workbench.Identity };
            if (checkWorkbench) resolved = WorkbenchDistribution.Attach(resolved, workbenchDistribution);
            JsonFile.Write(saved, resolved);
            return resolved;
        }, ct, log, config);
        reporter.Complete("依赖解析完成，已固定版本与文件身份");
        return result;
    }

    public static async Task<T> WithPackageSourcesAsync<T>(IEnumerable<string> indexes, IEnumerable<string> gitSources,
        Func<string, string, Task<T>> action, CancellationToken ct, Action<string>? log = null, LauncherConfig? config = null)
    {
        Exception? last = null;
        var packageCandidates = indexes.Distinct().ToArray();
        var gitCandidates = gitSources.Distinct().ToArray();
        var packageIndex = 0;
        var gitIndex = 0;
        while (packageIndex < packageCandidates.Length && gitIndex < gitCandidates.Length)
        {
            ct.ThrowIfCancellationRequested();
            try { return await action(packageCandidates[packageIndex], gitCandidates[gitIndex]); }
            catch (Exception ex) when (!ct.IsCancellationRequested && (Installer.IsSourceFailure(ex)
                || config is not null && Installer.IsPublicGitMirrorFailure(ex, gitCandidates[gitIndex], config)))
            {
                last = ex;
                var gitFailure = config is not null && Installer.IsPublicGitMirrorFailure(ex, gitCandidates[gitIndex], config)
                    || ex is CommandFailureException command && command.Kind != ProcessFailureKind.PackageUnavailable
                    && (command.Executable.StartsWith("git", StringComparison.OrdinalIgnoreCase)
                        || Regex.IsMatch(command.StandardError, @"(?im)(?:fatal:|unable to access|git (?:clone|fetch).*did not run successfully)"));
                log?.Invoke((gitFailure ? "Git 来源不可用，切换 Git 来源：" : "Python 包来源不可用，切换包来源：") + DiagnosticRedaction.Text(ex.Message));
                if (gitFailure) gitIndex++; else packageIndex++;
            }
        }
        throw new InvalidOperationException("当前稳定版依赖无法在保留 GPU 版本的条件下解析。", last);
    }
}
