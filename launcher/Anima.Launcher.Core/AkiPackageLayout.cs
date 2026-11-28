namespace Anima.Launcher.Core;

public static class AkiPackageLayout
{
    // The archive ships a small UTF-8 .app_path containing the name of its source folder.
    // Only follow a direct, ordinary child of the selected package.
    internal static string? SourceDirectory(string packageRoot)
    {
        var marker = new FileInfo(Path.Combine(packageRoot, ".app_path"));
        if (!marker.Exists || marker.Length is 0 or > 1024 || marker.Attributes.HasFlag(FileAttributes.ReparsePoint)
            || File.GetAttributes(packageRoot).HasFlag(FileAttributes.ReparsePoint))
            return null;
        var launcherFolder = new DirectoryInfo(Path.Combine(packageRoot, ".launcher"));
        if (!RegularFile(Path.Combine(packageRoot, "绘世启动器.exe"))
            && !(launcherFolder.Exists && !launcherFolder.Attributes.HasFlag(FileAttributes.ReparsePoint)
                && RegularFile(Path.Combine(launcherFolder.FullName, "StableDiffusionWebUILauncher.exe")))) return null;
        var name = File.ReadAllText(marker.FullName).Trim();
        if (name.Length == 0 || name is "." or ".." || name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0
            || Path.IsPathRooted(name) || name.Contains('/') || name.Contains('\\')) return null;
        var source = Path.Combine(packageRoot, name);
        return RegularFile(Path.Combine(source, "main.py")) && RegularFile(Path.Combine(source, "folder_paths.py"))
            && !File.GetAttributes(source).HasFlag(FileAttributes.ReparsePoint)
            ? source : null;
    }

    private static bool RegularFile(string path)
    {
        var file = new FileInfo(path);
        return file.Exists && !file.Attributes.HasFlag(FileAttributes.ReparsePoint);
    }

    public static bool IsPackageForRoot(string packageRoot, string comfyRoot) =>
        SourceDirectory(packageRoot) is { } source && Path.TrimEndingDirectorySeparator(Path.GetFullPath(comfyRoot))
            .Equals(Path.GetFullPath(source), StringComparison.OrdinalIgnoreCase);

    internal static string? FindUnderWrapper(string path)
    {
        // Explorer's "extract to" commonly creates a second folder around the package.
        // Skip drive roots and links, and inspect markers only one level down.
        if (Path.GetDirectoryName(path) is null) return null;
        var options = new EnumerationOptions { IgnoreInaccessible = true, AttributesToSkip = FileAttributes.ReparsePoint };
        var matches = new List<string>();
        foreach (var child in Directory.EnumerateDirectories(path, "*", options))
        {
            try { if (SourceDirectory(child) is { } candidate) matches.Add(candidate); }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { continue; }
        }
        return matches.Count switch
        {
            0 => null,
            1 => matches[0],
            _ => throw new InvalidDataException("所选文件夹包含多个秋叶整合包。请直接选择其中一个环境：\n"
                + string.Join("\n", matches.Order(StringComparer.OrdinalIgnoreCase))),
        };
    }
}
