using System.IO.Enumeration;

namespace Anima.Launcher.Core;

/// <summary>
/// A single inventory pass shares one lazy walk per model root. Retain only requested filenames,
/// never verification results. A second match makes the basename ambiguous, regardless of file size.
/// </summary>
internal sealed class ModelDirectoryIndex
{
    private static readonly StringComparer Comparer = OperatingSystem.IsWindows()
        ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
    private static readonly EnumerationOptions Options = new()
    {
        RecurseSubdirectories = true, IgnoreInaccessible = true, AttributesToSkip = FileAttributes.ReparsePoint
    };
    private readonly HashSet<string> names = new(Comparer);
    private readonly Dictionary<string, Dictionary<string, string?>> roots = new(Comparer);

    internal ModelDirectoryIndex(IEnumerable<ModelItem> models)
    {
        foreach (var model in models)
        {
            if (model.Files is { Length: > 0 }) continue;
            foreach (var name in (model.Aliases ?? []).Prepend(model.RelativePath))
                if (!string.IsNullOrEmpty(name)) names.Add(Path.GetFileName(name));
        }
    }

    internal string? UniqueFile(string root, string basename, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var fullRoot = Path.TrimEndingDirectorySeparator(Path.GetFullPath(root));
        if (!roots.TryGetValue(fullRoot, out var matches))
        {
            if (!Directory.Exists(fullRoot)) return null;
            var lookup = names.GetAlternateLookup<ReadOnlySpan<char>>();
            var candidates = new FileSystemEnumerable<string>(fullRoot, static (ref FileSystemEntry entry) => entry.ToFullPath(), Options)
            {
                ShouldIncludePredicate = (ref FileSystemEntry entry) =>
                {
                    ct.ThrowIfCancellationRequested();
                    return !entry.IsDirectory && lookup.Contains(entry.FileName);
                }
            };
            matches = new(Comparer);
            foreach (var file in candidates)
            {
                var name = Path.GetFileName(file);
                if (!matches.TryAdd(name, file)) matches[name] = null;
            }
            roots.Add(fullRoot, matches);
        }
        return matches.GetValueOrDefault(basename);
    }
}
