namespace Anima.Launcher.Core;

/// <summary>Sesqui registers before its model-format-specific adapters are loaded.</summary>
public static class SesquiRuntimePreparation
{
    public static readonly Artifact Weight = new("sesqui-wan21",
        "https://raw.githubusercontent.com/LoganBooker/SesquiLSR/821e6db7412089f2a5c0a106c42d3c1a396b9515/models/upscaler_Wan21.safetensors",
        12373048, "d1b4c2c1d80b2af81e6bbfd38501ffb5adffb9f7c0ed2599555b837d0d2d015a", "")
    { FileName = "upscaler_Wan21.safetensors" };
    public static readonly Artifact Flux2 = new("sesqui-flux2",
        "https://raw.githubusercontent.com/LoganBooker/SesquiLSR/821e6db7412089f2a5c0a106c42d3c1a396b9515/models/upscaler_Flux2.safetensors",
        12525400, "f385ff2250b3f2c72ad422768558414d617b9a006cc0b1ce37a296cc99d17177", "")
    { FileName = "upscaler_Flux2.safetensors" };

    private static Artifact[] Required(LauncherConfig config, RuntimeManifest runtime)
    {
        if (!runtime.Nodes.Any(node => node.Id == "SesquiLSR")) return [];
        if (!runtime.MossSesqui) return [Weight];
        return config.SelectedProfile != "moss_image" || runtime.Nodes.Any(node => SetupFeatures.NodeFeature(node.Id) == "krea2")
            ? [Weight, Flux2] : [Flux2];
    }

    public static string? ResolveDirectory(string comfyRoot)
    {
        var custom = Path.Combine(comfyRoot, "custom_nodes");
        if (!Directory.Exists(custom)) return null;
        var matches = Directory.EnumerateDirectories(custom).Where(path => !Path.GetFileName(path).StartsWith('.')
            && !new[] { ".disabled", ".anima-installing", ".extracting" }.Any(suffix => path.EndsWith(suffix, StringComparison.OrdinalIgnoreCase))
            && File.Exists(Path.Combine(path, "nodes.py"))
            && File.ReadAllText(Path.Combine(path, "nodes.py")).Contains("class SesquiLatentUpscale")).ToArray();
        if (matches.Length > 1) throw new InvalidDataException("发现多个 SesquiLSR 节点，请只保留一个启用的安装。");
        return matches.SingleOrDefault();
    }

    public static async Task<Artifact[]> MissingAsync(LauncherConfig config, RuntimeManifest runtime, CancellationToken ct)
    {
        var required = Required(config, runtime);
        if (required.Length == 0) return [];
        var node = ResolveDirectory(config.ComfyRoot);
        if (node is null) return required;
        var missing = new List<Artifact>();
        foreach (var weight in required)
            if (!await Downloads.Verify(Path.Combine(node, "models", weight.FileName), weight.Size, weight.Sha256, ct))
                missing.Add(weight);
        return missing.ToArray();
    }

    public static async Task<string[]> FilesIssuesAsync(LauncherConfig config, RuntimeManifest runtime, CancellationToken ct)
    {
        try
        {
            return (await MissingAsync(config, runtime, ct)).Select(weight =>
                $"SesquiLSR 的 {weight.FileName} 缺失或校验失败，请在启动器修复安装。").ToArray();
        }
        catch (OperationCanceledException) { throw; }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        { return ["无法验证 SesquiLSR 放大权重：" + error.Message]; }
    }

    public static async Task PrepareAsync(LauncherConfig config, RuntimeManifest runtime, string runtimeRoot,
        Downloads downloads, Action<string> log, IProgress<DownloadProgress>? progress, CancellationToken ct)
    {
        var missing = await MissingAsync(config, runtime, ct);
        if (missing.Length == 0) return;
        var node = ResolveDirectory(config.ComfyRoot) ?? throw new InvalidOperationException("缺少 SesquiLSR 节点，无法准备放大权重。");
        var models = Path.Combine(node, "models");
        if (Directory.Exists(models) && (File.GetAttributes(models) & FileAttributes.ReparsePoint) != 0)
            throw new InvalidOperationException("SesquiLSR 权重路径是链接，请使用节点内的独立模型目录。");
        Directory.CreateDirectory(models);
        foreach (var weight in missing)
        {
            var destination = Path.Combine(models, weight.FileName);
            if (File.Exists(destination) && (File.GetAttributes(destination) & FileAttributes.ReparsePoint) != 0)
                throw new InvalidOperationException("SesquiLSR 权重文件是链接，请使用独立文件。");
            log($"正在准备 SesquiLSR 的 {weight.FileName}…");
            var cached = await ArtifactCache.FetchAsync(runtimeRoot, weight, config, downloads, progress, ct);
            var staging = destination + ".anima-" + Guid.NewGuid().ToString("N");
            try
            {
                File.Copy(cached, staging);
                if (!await Downloads.Verify(staging, weight.Size, weight.Sha256, ct)) throw new InvalidDataException("SesquiLSR 权重发布前校验失败。");
                ct.ThrowIfCancellationRequested();
                if (File.Exists(destination)) File.Replace(staging, destination, destination + ".invalid-" + Guid.NewGuid().ToString("N"));
                else File.Move(staging, destination);
                log($"{weight.FileName} 已通过 SHA-256 校验。");
            }
            finally { if (File.Exists(staging)) File.Delete(staging); }
        }
    }
}
