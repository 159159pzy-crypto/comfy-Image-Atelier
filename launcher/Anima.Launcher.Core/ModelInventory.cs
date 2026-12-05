namespace Anima.Launcher.Core;

internal static class ModelInventory
{
    private sealed record Candidate(string Path, string RuntimeName, int RootIndex, bool Exact, string State);

    private static readonly EnumerationOptions scanOptions = new()
    {
        RecurseSubdirectories = true,
        IgnoreInaccessible = true,
        AttributesToSkip = FileAttributes.ReparsePoint
    };

    internal static async Task<List<ModelStatus>> ScanAsync(ProbeResult probe, ModelManifest manifest, bool hashes,
        CancellationToken ct, bool reuseVerified, bool verifyPackages)
    {
        var results = new List<ModelStatus>(manifest.Models.Length);
        var wanted = manifest.Models.Where(model => !model.IsPackage)
            .SelectMany(model => model.Aliases.Prepend(model.RelativePath)).Select(BaseName)
            .ToHashSet(StringComparer.OrdinalIgnoreCase);
        var indexes = new Dictionary<string, ILookup<string, string>>(StringComparer.OrdinalIgnoreCase);

        ILookup<string, string> Index(string root)
        {
            if (indexes.TryGetValue(root, out var existing)) return existing;
            IEnumerable<string> Files()
            {
                if (!Directory.Exists(root)) yield break;
                foreach (var file in Directory.EnumerateFiles(root, "*", scanOptions))
                {
                    ct.ThrowIfCancellationRequested();
                    if (wanted.Contains(Path.GetFileName(file))) yield return file;
                }
            }
            return indexes[root] = Files().Order(StringComparer.OrdinalIgnoreCase).ToLookup(file => Path.GetFileName(file),
                StringComparer.OrdinalIgnoreCase);
        }

        foreach (var model in manifest.Models)
        {
            ct.ThrowIfCancellationRequested();
            var options = probe.Paths.GetValueOrDefault(model.Category);
            var roots = Normalize(options ?? (model.IsPackage ? [] : [Path.Combine(probe.Root, "models", model.Category)]));
            var relative = model.RelativePath.Replace('\\', '/');
            if (model.IsPackage)
            {
                results.Add(await ScanPackageAsync(model, roots, hashes || verifyPackages, reuseVerified, ct));
                continue;
            }
            if (model.Category == "ultralytics" && relative.Split('/') is [var detector, _, ..] && detector is "bbox" or "segm")
            {
                roots = Normalize((probe.Paths.GetValueOrDefault("ultralytics_" + detector) ?? [])
                    .Concat(roots.Select(root => Path.Combine(root, detector))));
                relative = relative[(detector.Length + 1)..];
            }
            if (roots.Length == 0) { results.Add(new(model, "目录待确认", null, "")); continue; }

            var names = model.Aliases.Select(alias => model.Category == "ultralytics" ? BaseName(alias) : alias).Prepend(relative)
                .Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            var candidates = new List<Candidate>();
            var states = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            async Task Check(string path, int rootIndex, bool exact)
            {
                ct.ThrowIfCancellationRequested();
                if (!states.TryGetValue(path, out var state))
                    states.Add(path, state = await InspectFileAsync(model, path, hashes, reuseVerified, ct));
                if (state != "缺失") candidates.Add(new(path, Path.GetRelativePath(roots[rootIndex], path), rootIndex, exact, state));
            }

            for (var i = 0; i < roots.Length; i++)
                foreach (var name in names)
                    await Check(Safety.Under(roots[i], name), i, exact: true);

            // ComfyUI uses the first configured directory for a new file and resolves duplicate relative names in root order.
            var destination = Safety.Under(roots[0], relative);
            var selected = Effective(candidates).FirstOrDefault(candidate => Usable(candidate.State));
            if (selected is null || hashes && !reuseVerified)
            {
                var basenames = names.Select(BaseName).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
                for (var i = 0; i < roots.Length; i++)
                {
                    var exact = names.Select(name => Safety.Under(roots[i], name)).ToHashSet(StringComparer.OrdinalIgnoreCase);
                    foreach (var name in basenames)
                        foreach (var path in Index(roots[i])[name])
                            if (!exact.Contains(path)) await Check(path, i, exact: false);
                }

                var matches = Effective(candidates).Where(candidate => Usable(candidate.State)).Take(2).ToArray();
                selected = matches.FirstOrDefault(candidate => candidate.Exact) ?? (matches.Length == 1 ? matches[0] : null);
                if (selected is null && candidates.Any(candidate => Usable(candidate.State)))
                {
                    results.Add(new(model, "目录待确认", null, "") { Candidates = Details(candidates) });
                    continue;
                }
            }
            selected ??= candidates.FirstOrDefault();
            results.Add(new(model, selected?.State ?? "缺失", selected?.Path, destination) { Candidates = Details(candidates) });
        }
        return results;
    }

    private static IEnumerable<Candidate> Effective(IEnumerable<Candidate> candidates) => candidates
        .GroupBy(candidate => candidate.RuntimeName, StringComparer.OrdinalIgnoreCase)
        .Select(group => group.MinBy(candidate => candidate.RootIndex)!)
        .OrderBy(candidate => !candidate.Exact).ThenBy(candidate => candidate.RootIndex);

    private static ModelCandidateStatus[] Details(IEnumerable<Candidate> candidates) => candidates
        .DistinctBy(candidate => candidate.Path, StringComparer.OrdinalIgnoreCase).Select(candidate => new ModelCandidateStatus(candidate.Path, candidate.State)).ToArray();

    private static async Task<ModelStatus> ScanPackageAsync(ModelItem model, string[] roots, bool hashes,
        bool reuseVerified, CancellationToken ct)
    {
        var candidates = new List<ModelCandidateStatus>();
        foreach (var root in roots)
        {
            var path = Safety.Under(root, model.RelativePath);
            string state;
            try
            {
                state = ModelPackagePublication.Pending(path) ? "发布待恢复"
                    : await ModelPackages.State(model, path, ct, forceVerification: hashes && !reuseVerified, verifyContents: hashes);
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { state = "无法读取"; }
            if (state != "缺失") candidates.Add(new(path, state));
        }
        if (roots.Length != 1)
        {
            var found = candidates.FirstOrDefault(candidate => candidate.State == "已校验") ?? candidates.FirstOrDefault();
            return new(model, "目录待确认", found?.Path, "") { Candidates = candidates };
        }
        var entry = candidates.SingleOrDefault();
        return new(model, entry?.State ?? "缺失", entry?.Path, Safety.Under(roots[0], model.RelativePath)) { Candidates = candidates };
    }

    private static async Task<string> InspectFileAsync(ModelItem model, string path, bool hashes, bool reuseVerified, CancellationToken ct)
    {
        try
        {
            if ((File.GetAttributes(path) & FileAttributes.Directory) != 0) return "文件不完整";
            var file = new FileInfo(path);
            if (model.Size > 0 && file.Length != model.Size) return "大小异常";
            if (model.Sha256.Length != 64) return "已存在";
            return hashes ? await ModelFileVerification.CheckAsync(file, model.Size, model.Sha256, !reuseVerified, ct)
                : ModelFileVerification.LastResult(file, model.Sha256) ?? "已存在";
        }
        catch (Exception ex) when (ex is FileNotFoundException or DirectoryNotFoundException) { return "缺失"; }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { return "无法读取"; }
    }

    private static bool Usable(string state) => state is "已校验" or "已存在";

    private static string BaseName(string name) => Path.GetFileName(name.Replace('\\', '/'));

    private static string[] Normalize(IEnumerable<string> roots) => roots.Where(Path.IsPathFullyQualified)
        .Select(path => Path.TrimEndingDirectorySeparator(Path.GetFullPath(path))).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
}
