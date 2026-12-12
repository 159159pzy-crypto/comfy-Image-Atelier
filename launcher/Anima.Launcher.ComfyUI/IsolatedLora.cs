using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using Anima.Launcher.Domain;

namespace Anima.Launcher.ComfyUI;

// LoRA Manager saves settings during import and can migrate files from its own directory.
// Force portable mode only in a private copy. Never import its original package in launch-only mode.
internal static class IsolatedLora
{
    internal const string NodeName = "ComfyUI-Lora-Manager";
    private const string Yaml = "atelier_launcher:\n  custom_nodes: nodes\n";

    private static IEnumerable<string> Sources(string source)
    {
        yield return "__init__.py";
        foreach (var folder in new[] { "py", "web", "static", "templates", "locales" })
        {
            var path = Path.Combine(source, folder);
            if (!Directory.Exists(path) || File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint)) continue;
            var options = new EnumerationOptions
            {
                RecurseSubdirectories = true, IgnoreInaccessible = false,
                AttributesToSkip = FileAttributes.ReparsePoint | FileAttributes.Hidden | FileAttributes.System
            };
            foreach (var file in Directory.EnumerateFiles(path, "*", options).Order(StringComparer.Ordinal))
            {
                var extension = Path.GetExtension(file).ToLowerInvariant();
                var allowed = folder switch
                {
                    "py" => extension == ".py",
                    "web" or "static" => extension is ".js" or ".css" or ".woff2" or ".ttf",
                    "templates" => extension == ".html",
                    "locales" => Path.GetDirectoryName(file) == path
                        && Regex.IsMatch(Path.GetFileName(file), @"^[a-z]{2}([-_][a-zA-Z]{2})?\.json$"),
                    _ => false
                };
                if (allowed) yield return Path.GetRelativePath(source, file);
            }
        }
    }

    private static string Digest(string source, string? copyTo = null)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        foreach (var name in Sources(source))
        {
            var path = Path.Combine(source, name);
            if (File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint))
                throw new IOException("LoRA Manager 节点包含重定向文件，请重新检查。");
            var bytes = File.ReadAllBytes(path);
            hash.AppendData(Encoding.UTF8.GetBytes(name + "\0"));
            hash.AppendData(SHA256.HashData(bytes));
            if (copyTo is null) continue;
            var target = Path.Combine(copyTo, name);
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            using var output = File.Open(target, FileMode.CreateNew, FileAccess.Write);
            output.Write(bytes);
        }
        return Convert.ToHexStringLower(hash.GetHashAndReset());
    }

    internal static IsolatedNodeCopy Review(string source) => new(source, Digest(source));
    internal static string ConfigFile(string runtime, IsolatedNodeCopy node) =>
        Path.Combine(runtime, "lm-" + node.Digest[..16], "paths.yaml");

    internal static void Prepare(LaunchRequest request, Dictionary<string, string> environment)
    {
        if (request.LoraCopy is not { } node) return;
        var yaml = ConfigFile(request.RuntimeDirectory, node);
        var folder = Path.GetDirectoryName(yaml)!;
        var nodes = Path.Combine(folder, "nodes");
        var target = Path.Combine(nodes, node.Alias);
        ExternalLaunch.RequireOrdinaryPath(node.Source);
        ExternalLaunch.RequireOrdinaryPath(target);
        ExternalLaunch.RequireOrdinaryPath(yaml);
        if (Path.Exists(Path.Combine(request.Root, "custom_nodes", node.Alias)))
            throw new IOException("LoRA Manager 隔离节点名称冲突，请重新检查。");
        if (!Directory.Exists(folder))
        {
            // Publish only a complete, verified copy. Interrupted staging is never in a custom node search path.
            var stage = Path.Combine(request.RuntimeDirectory, "lm-stage-" + Guid.NewGuid().ToString("N"));
            var copy = Path.Combine(stage, "nodes", node.Alias);
            Directory.CreateDirectory(Path.Combine(copy, "static"));
            if (Digest(node.Source, copy) != node.Digest)
                throw new IOException("LoRA Manager 在启动前发生变化，请重新检查后再授权。");
            File.WriteAllText(Path.Combine(stage, "paths.yaml"), Yaml);
            Directory.Move(stage, folder);
        }
        else
        {
            // Generated settings and cache are valid here. Reject extra entry points, links, or changed code.
            var all = new EnumerationOptions { RecurseSubdirectories = true, AttributesToSkip = 0, IgnoreInaccessible = false };
            if (File.ReadAllText(yaml) != Yaml || !Directory.EnumerateFileSystemEntries(nodes).SequenceEqual([target])
                || Directory.EnumerateFileSystemEntries(target, "*", all).Any(path =>
                    (File.GetAttributes(path) & (FileAttributes.ReparsePoint | FileAttributes.Hidden | FileAttributes.System)) != 0
                    || Path.GetExtension(path).ToLowerInvariant() is ".pyc" or ".pyd" or ".pth"
                    || path.EndsWith(".py", StringComparison.OrdinalIgnoreCase) && path != Path.Combine(target, "__init__.py")
                        && !path.StartsWith(Path.Combine(target, "py") + Path.DirectorySeparatorChar, StringComparison.Ordinal))
                || Digest(target) != node.Digest)
                throw new IOException("LoRA Manager 独立副本已变化，已停止启动，请检查：" + folder);
        }
        environment["LORA_MANAGER_PORTABLE"] = "1";
        environment["LORA_MANAGER_STANDALONE"] = "0";
        environment["LORA_MANAGER_DISABLE_PERSISTENT_CACHE"] = "1";
        foreach (var key in new[] { "CIVITAI_API_KEY", "LLM_API_KEY", "LLM_MODEL", "LLM_API_BASE", "LLM_PROVIDER",
            "LORA_MANAGER_CACHE_DB", "LORA_MANAGER_RECIPE_CACHE_DB", "LORA_MANAGER_MODEL_UPDATE_DB",
            "LORA_MANAGER_RECIPE_FTS_DB", "LORA_MANAGER_TAG_FTS_DB" })
            environment[key] = "";
    }
}
