using System.Text.Json;

namespace Anima.Launcher.Core;

public sealed record ProbeResult(string Root, string Python, Dictionary<string, string[]> Paths);
public sealed record ModelStatus(ModelItem Model, string State, string? FoundPath, string Destination)
{
    public bool Missing => State is "缺失" or "大小异常" or "哈希异常" or "文件不完整" or "目录待确认";
}
public sealed record NodeStatus(string Name, string State, string Commit, string Path = "");

public static class Inventory
{
    public static string[] Loras(ProbeResult probe) => (probe.Paths.GetValueOrDefault("loras") ?? [])
        .Where(Directory.Exists)
        .SelectMany(dir => Directory.EnumerateFiles(dir, "*", new EnumerationOptions { RecurseSubdirectories = true, IgnoreInaccessible = true, AttributesToSkip = FileAttributes.ReparsePoint }))
        .Where(file => new[] { ".safetensors", ".ckpt", ".pt", ".bin" }.Contains(Path.GetExtension(file), StringComparer.OrdinalIgnoreCase))
        .Distinct(StringComparer.OrdinalIgnoreCase).Order().ToArray();
    public static string NormalizeRoot(string selected)
    {
        var path = InstallLocation(selected);
        return FindExistingRoot(path) ?? throw new InvalidDataException(
            "未识别 ComfyUI。请选择秋叶整合包的解压目录、含绘世启动器的目录，或包含 main.py 和 folder_paths.py 的 ComfyUI 目录。\n所选位置：" + path);
    }

    public static string? FindExistingRoot(string selected)
    {
        if (!Path.IsPathFullyQualified(selected) || selected.StartsWith(@"\\", StringComparison.Ordinal)) return null;
        var path = Path.TrimEndingDirectorySeparator(Path.GetFullPath(selected));
        if (!Directory.Exists(path)) return null;
        if (IsComfyDirectory(path)) return path;
        if (AkiPackageLayout.SourceDirectory(path) is { } source) return source;
        var child = Path.Combine(path, "ComfyUI");
        if (IsComfyDirectory(child)) return child;
        return AkiPackageLayout.FindUnderWrapper(path);
    }

    public static string? ConflictingInstallRoot(string installRoot)
    {
        var found = FindExistingRoot(installRoot);
        if (found is null) return null;
        var target = Path.Combine(Path.GetFullPath(installRoot), "ComfyUI");
        if (found.Equals(target, StringComparison.OrdinalIgnoreCase) && File.Exists(Path.Combine(found, ".anima-revision.json"))
            && !AkiPackageLayout.IsPackageForRoot(installRoot, found)) return null;
        return found;
    }

    public static bool SameImportSelection(string previous, string selected)
    {
        previous = previous.Trim().Trim('"');
        selected = selected.Trim().Trim('"');
        if (previous.Equals(selected, StringComparison.OrdinalIgnoreCase)) return true;
        try
        {
            return FindExistingRoot(previous) is { } root && root.Equals(FindExistingRoot(selected), StringComparison.OrdinalIgnoreCase);
        }
        catch (Exception ex) when (ex is IOException or InvalidDataException or ArgumentException or UnauthorizedAccessException) { return false; }
    }
    public static string InstallLocation(string selected)
    {
        var input = selected.Trim().Trim('"');
        if (!Path.IsPathFullyQualified(input)) throw new InvalidDataException("请输入完整的安装或导入路径。");
        var path = Path.GetFullPath(input);
        if (OperatingSystem.IsWindows())
        {
            if (path.StartsWith(@"\\", StringComparison.Ordinal))
                throw new InvalidDataException("此位置为网络共享。请先映射为驱动器盘符，或选择本地磁盘。");
            var drive = new DriveInfo(Path.GetPathRoot(path)!);
            if (!drive.IsReady) throw new IOException($"磁盘 {drive.Name} 尚未就绪，请连接该磁盘后重试或更换目录。");
        }
        return path;
    }

    public static bool IsComfyDirectory(string path) => !string.IsNullOrWhiteSpace(path) && File.Exists(Path.Combine(path, "main.py"))
        && File.Exists(Path.Combine(path, "folder_paths.py"));

    public static string[] UnavailableEnvironmentVolumes(params string[] paths)
    {
        if (!OperatingSystem.IsWindows()) return [];
        var volumes = paths.Where(Path.IsPathFullyQualified).Select(Path.GetPathRoot)
            .OfType<string>().Where(root => root.Length == 3 && root[1] == ':').Distinct(StringComparer.OrdinalIgnoreCase);
        return volumes.Where(root => !new DriveInfo(root).IsReady).ToArray();
    }

    public static string FindPython(string root, string manual, bool explicitSelection = false)
    {
        if (explicitSelection)
        {
            var path = manual.Trim().Trim('"');
            if (!Path.IsPathFullyQualified(path) || !File.Exists(path))
                throw new FileNotFoundException("手动指定的 Python 不存在，请重新选择该环境的 python.exe，或清空以自动识别。", path);
            return Path.GetFullPath(path);
        }
        return FindAutomaticPython(root, manual)
            ?? throw new FileNotFoundException("已找到 ComfyUI，但未找到其 Python。请展开「手动指定 Python」选择原启动器使用的 python.exe。");
    }

    public static string? FindAutomaticPython(string root, string previous)
    {
        if (!Path.IsPathFullyQualified(root)) return null;
        var parent = Path.GetDirectoryName(Path.TrimEndingDirectorySeparator(root));
        var candidates = new List<string>();
        var aki = parent is not null && AkiPackageLayout.IsPackageForRoot(parent, root);
        if (aki) candidates.Add(Path.Combine(parent!, "python", "python.exe"));
        candidates.Add(Path.Combine(root, ".venv", "Scripts", "python.exe"));
        candidates.Add(Path.Combine(root, "venv", "Scripts", "python.exe"));
        foreach (var directory in new[] { parent, root }.OfType<string>())
            foreach (var name in new[] { "python_embeded", "python_embedded" })
                candidates.Add(Path.Combine(directory, name, "python.exe"));
        // Legacy configurations can carry a custom interpreter from before PythonExplicit.
        // Use it only when this non-Aki target has no recognized local interpreter.
        if (!aki && Path.IsPathFullyQualified(previous)) candidates.Add(previous);
        return candidates.FirstOrDefault(File.Exists);
    }
    public static async Task<ProbeResult> Probe(string root, string python, string script, CancellationToken ct, IEnumerable<string>? arguments = null)
    {
        var result = await Commands.Run(python, new[] { "-B", script, root }.Concat(arguments ?? []).ToArray(), root, null, ct, timeout: TimeSpan.FromSeconds(30));
        return JsonSerializer.Deserialize<ProbeResult>(result, JsonFile.Options) ?? throw new InvalidDataException("模型路径探测失败。");
    }
    public static Task<List<ModelStatus>> Scan(ProbeResult probe, ModelManifest manifest, bool hashes, CancellationToken ct, bool reuseVerified = false) =>
        Scan(probe, manifest, hashes, ct, new ModelDirectoryIndex(manifest.Models), reuseVerified);

    internal static async Task<List<ModelStatus>> Scan(ProbeResult probe, ModelManifest manifest, bool hashes,
        CancellationToken ct, ModelDirectoryIndex directories, bool reuseVerified = false)
    {
        var results = new List<ModelStatus>();
        foreach (var item in manifest.Models)
        {
            ct.ThrowIfCancellationRequested();
            if (item.IsPackage)
            {
                var packageRoots = probe.Paths.GetValueOrDefault(item.Category) ?? [];
                if (packageRoots.Length != 1)
                {
                    results.Add(new(item, "目录待确认", null, ""));
                    continue;
                }
                var packagePath = Safety.Under(packageRoots[0], item.RelativePath);
                var packageState = await ModelPackages.State(item, packagePath, ct, forceVerification: hashes && !reuseVerified);
                results.Add(new(item, packageState, Directory.Exists(packagePath) ? packagePath : null, packagePath));
                continue;
            }
            var dirs = probe.Paths.GetValueOrDefault(item.Category) ?? [Path.Combine(probe.Root, "models", item.Category)];
            var relative = item.RelativePath;
            if (item.Category == "ultralytics" && relative.Replace('\\', '/').Split('/') is [var detector, ..] && detector is "bbox" or "segm")
            {
                dirs = (probe.Paths.GetValueOrDefault("ultralytics_" + detector) ?? [])
                    .Concat(dirs.Select(dir => Path.Combine(dir, detector))).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
                relative = relative[(detector.Length + 1)..];
            }
            var destination = Safety.Under(Path.Combine(probe.Root, "models"), item.Category + "/" + item.RelativePath);
            // New downloads use ComfyUI's first configured path, including is_default paths.
            if (dirs.Length > 0) destination = Safety.Under(dirs[0], relative);
            string? found = null;
            foreach (var dir in dirs)
            {
                foreach (var name in item.Aliases.Select(alias => item.Category == "ultralytics" ? Path.GetFileName(alias.Replace('\\', '/')) : alias).Prepend(relative))
                {
                    var exact = Safety.Under(dir, name);
                    if (File.Exists(exact)) { found = exact; break; }
                    // Subfolders remain valid; identity is the full relative name returned to ComfyUI.
                    found = directories.UniqueFile(dir, Path.GetFileName(name), ct);
                    if (found is not null) break;
                }
                if (found is not null) break;
            }
            var state = "缺失";
            if (found is not null)
            {
                var file = new FileInfo(found);
                state = item.Size > 0 && file.Length != item.Size ? "大小异常" : "已存在";
                if (state == "已存在" && item.Sha256.Length == 64)
                {
                    state = hashes ? await ModelFileVerification.CheckAsync(file, item.Size, item.Sha256, !reuseVerified, ct)
                        : ModelFileVerification.LastResult(file, item.Sha256) ?? state;
                }
            }
            results.Add(new(item, state, found, destination));
        }
        return results;
    }
    public static Dictionary<string, string> ResolveNodeDirectories(string root, RuntimeManifest manifest)
    {
        var paths = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (var repo in manifest.Nodes)
        {
            var found = repo.Id.Equals(AnimaToolsDiscovery.NodeId, StringComparison.OrdinalIgnoreCase) ? AnimaToolsDiscovery.Resolve(root)
                : repo.Id.Equals(PromptAssistantCompatibility.NodeId, StringComparison.OrdinalIgnoreCase) ? PromptAssistantCompatibility.ResolveDirectory(root)
                : repo.Id.Equals(ForbiddenVisionCompatibility.NodeId, StringComparison.OrdinalIgnoreCase) ? ForbiddenVisionCompatibility.ResolveDirectory(root)
                : repo.Id.Equals(TaggerRuntime.NodeId, StringComparison.OrdinalIgnoreCase) ? TaggerRuntime.ResolveNode(root) : null;
            paths[repo.Id] = found ?? Path.Combine(Path.GetFullPath(root), "custom_nodes", repo.Id);
        }
        return paths;
    }

    public static async Task<List<NodeStatus>> Nodes(string root, RuntimeManifest manifest, string? git, CancellationToken ct)
    {
        var results = new List<NodeStatus>();
        var paths = ResolveNodeDirectories(root, manifest);
        foreach (var repo in manifest.Nodes)
        {
            var folder = paths[repo.Id];
            if (!Directory.Exists(folder)) { results.Add(new(repo.Id, "缺失", "", folder)); continue; }
            if (!Directory.Exists(Path.Combine(folder, ".git")) || git is null) { results.Add(new(repo.Id, "已有安装，版本未验证", "", folder)); continue; }
            var commit = (await Commands.Run(git, ["rev-parse", "HEAD"], folder, null, ct, timeout: TimeSpan.FromSeconds(10))).Trim();
            results.Add(new(repo.Id, commit == repo.Commit ? "锁定版本" : "已有其他版本（保留）", commit, folder));
        }
        return results;
    }
}
