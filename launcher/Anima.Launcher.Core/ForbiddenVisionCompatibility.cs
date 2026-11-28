using System.Text;
using System.Text.Json;

namespace Anima.Launcher.Core;

public static class ForbiddenVisionCompatibility
{
    public const string NodeId = "forbidden-vision";
    public const string SupportedCommit = "ba6b30622693ef2388972d7c622ed051d50468e3";
    private const string PreviousCommit = "5617d4395fa6be9b0e57d74a56e2943ede9ef192";

    public static bool SupportsCommit(string commit) => commit.Equals(SupportedCommit, StringComparison.OrdinalIgnoreCase)
        || commit.Equals(PreviousCommit, StringComparison.OrdinalIgnoreCase);

    public static void ValidatePlannedVersion(string nodeId, string commit)
    {
        if (nodeId == NodeId && !SupportsCommit(commit))
            throw new InvalidDataException($"Forbidden Vision 的提交 {commit} 未通过安装下载兼容验证，请重新检查安装计划。");
    }

    // Only these files belong to the validated compatibility transaction. Other
    // files in the backup directory can be user-owned and must still be preserved.
    public static bool IsManagedArtifact(string relative) => relative.Replace('\\', '/') is
        ".anima-managed-models-v1/receipt.json" or
        ".anima-managed-models-v1/__init__.py" or
        ".anima-managed-models-v1/src/model_manager.py";

    internal static bool HasReceipt(string path) => File.Exists(Path.Combine(path, ".anima-managed-models-v1", "receipt.json"));

    internal static async Task ValidateTrackedChangesAsync(LauncherConfig config, string git, string path, CancellationToken ct)
    {
        await IsPatchedAsync(config, path, ct);
        // An imported plugin may already contain user edits when first patched.
        // A valid receipt proves reversibility, but only Git can identify those edits.
        foreach (var file in new[] { "__init__.py", "src/model_manager.py" })
        {
            var expected = (await Commands.Run(git, ["rev-parse", "HEAD:" + file], path, null, ct)).Trim();
            var backup = ".anima-managed-models-v1/" + file;
            var raw = await Commands.Run(git, ["hash-object", "--no-filters", "--", backup], path, null, ct);
            // Some upstream blobs already contain CRLF. A second clean filter may change those original bytes.
            if (raw.Trim() == expected) continue;
            var normalized = await Commands.Run(git, ["hash-object", "--path=" + file, "--", backup], path, null, ct);
            if (normalized.Trim() != expected)
                throw new InvalidOperationException("Forbidden Vision 应用补丁前已有本地源码修改，请先备份处理：" + Path.Combine(path, file));
        }
    }

    public static string? ResolveDirectory(string comfyRoot)
    {
        var custom = Path.Combine(Path.GetFullPath(comfyRoot), "custom_nodes");
        if (!Directory.Exists(custom)) return null;
        var matches = Directory.EnumerateDirectories(custom).Where(IsCandidate).Order(StringComparer.OrdinalIgnoreCase).ToArray();
        if (matches.Length > 1) throw new InvalidDataException("发现多个 Forbidden Vision 节点。请停用多余副本后重新检查：\n" + string.Join("\n", matches));
        if (matches.Length == 1 && (!File.Exists(Path.Combine(matches[0], "__init__.py"))
            || !File.Exists(Path.Combine(matches[0], "src", "model_manager.py"))))
            throw new InvalidDataException("Forbidden Vision 目录不完整，请检查 __init__.py 和 src/model_manager.py：" + matches[0]);
        return matches.SingleOrDefault();
    }

    internal static bool IsCandidate(string path)
    {
        var name = Path.GetFileName(path);
        if (name.StartsWith('.') || new[] { ".disabled", ".anima-installing", ".extracting" }
            .Any(suffix => name.EndsWith(suffix, StringComparison.OrdinalIgnoreCase))) return false;
        foreach (var suffix in new[] { "-main", "-master" })
            if (name.EndsWith(suffix, StringComparison.OrdinalIgnoreCase)) name = name[..^suffix.Length];
        if (name.Equals(NodeId, StringComparison.OrdinalIgnoreCase) || name.Equals("ComfyUI-Forbidden-Vision", StringComparison.OrdinalIgnoreCase)
            || Directory.Exists(Path.Combine(path, ".anima-managed-models-v1"))) return true;
        var manager = Path.Combine(path, "src", "model_manager.py");
        if (File.Exists(manager) && File.ReadLines(manager).Any(line => line.StartsWith("class ForbiddenVisionModelManager", StringComparison.Ordinal))) return true;
        var initializer = Path.Combine(path, "__init__.py");
        return File.Exists(initializer) && File.ReadLines(initializer).Any(line => line.StartsWith("def initialize_forbidden_vision(", StringComparison.Ordinal));
    }

    public static bool IsOnlyCompatibilityChange(string status)
    {
        var paths = new HashSet<string>(StringComparer.Ordinal) { "__init__.py", "src/model_manager.py" };
        var lines = status.Replace("\r", "").Split('\n', StringSplitOptions.RemoveEmptyEntries);
        return lines.Length > 0 && lines.All(line => line.StartsWith(" M ", StringComparison.Ordinal) && paths.Contains(line[3..]));
    }

    // A supported unpatched node can be prepared; an incompatible source or
    // damaged receipt raises a blocking error before any installation writes.
    public static Task<bool> IsPatchedAsync(LauncherConfig config, string nodeDirectory, CancellationToken ct) =>
        RunPatchAsync(config, nodeDirectory, false, ct);

    public static async Task CheckOrApply(LauncherConfig config, string stateDir, string nodeDirectory, bool apply, CancellationToken ct)
    {
        if (!await RunPatchAsync(config, nodeDirectory, apply, ct))
            throw new InvalidOperationException("Forbidden Vision 下载管理补丁尚未准备：" + nodeDirectory);
    }

    private static async Task<bool> RunPatchAsync(LauncherConfig config, string nodeDirectory, bool apply, CancellationToken ct)
    {
        if (apply) config.RequireEnvironmentWrite();
        using var resource = typeof(ForbiddenVisionCompatibility).Assembly.GetManifestResourceStream("Anima.Launcher.Core.patch_forbidden_vision.py")
            ?? throw new InvalidOperationException("安装包缺少 Forbidden Vision 下载兼容脚本。");
        using var reader = new StreamReader(resource, Encoding.UTF8);
        var script = await reader.ReadToEndAsync(ct);
        try
        {
            var output = await Commands.Run(config.Python, ["-I", "-B", "-X", "utf8", "-c", script, "--root", nodeDirectory, apply ? "--apply" : "--inspect"],
                config.ComfyRoot, null, ct, timeout: TimeSpan.FromSeconds(30));
            using var report = JsonDocument.Parse(output);
            return report.RootElement.GetProperty("patched").GetBoolean();
        }
        catch (InvalidOperationException error)
        {
            throw new InvalidOperationException($"Forbidden Vision 源码或补丁收据无法验证，请检查此副本后再继续：{nodeDirectory}\n{DiagnosticRedaction.Text(error.Message)}", error);
        }
    }
}
