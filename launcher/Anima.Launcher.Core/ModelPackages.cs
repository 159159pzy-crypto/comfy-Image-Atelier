using System.Collections.Concurrent;

namespace Anima.Launcher.Core;

/// <summary>A model package is published only after every locked file has passed SHA-256.</summary>
public static class ModelPackages
{
    private static readonly ConcurrentDictionary<string, SemaphoreSlim> publications = new(StringComparer.OrdinalIgnoreCase);

    internal static string Workspace(string destination) => Path.GetDirectoryName(
        Path.TrimEndingDirectorySeparator(Path.GetFullPath(destination)))! + ".anima-packages";

    public static string Staging(ModelItem model, string destination) => Safety.Under(
        Workspace(destination), model.Id + "-" + model.Revision);

    public static async Task<string> State(ModelItem model, string directory, CancellationToken ct, bool forceVerification = false,
        bool verifyContents = true)
    {
        directory = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory));
        if (!Directory.Exists(directory)) return "缺失";
        if ((File.GetAttributes(directory) & FileAttributes.ReparsePoint) != 0) return "文件不完整";
        if (model.Category == "wd_taggers" && new[] { "timm_arch.py", "preprocess.json" }
            .Any(name => File.Exists(Path.Combine(directory, name)) && !model.Files.Any(file => file.Path == name)))
            return "文件不完整";
        var complete = true;
        foreach (var file in model.Files)
        {
            ct.ThrowIfCancellationRequested();
            var path = Safety.Under(directory, file.Path);
            if (!File.Exists(path)) return "文件不完整";
            for (var parent = Path.GetDirectoryName(path); !string.Equals(parent, directory, StringComparison.OrdinalIgnoreCase);
                parent = Path.GetDirectoryName(parent))
            {
                if (parent is null || (File.GetAttributes(parent) & FileAttributes.ReparsePoint) != 0) return "文件不完整";
            }
            var info = new FileInfo(path);
            if ((info.Attributes & FileAttributes.ReparsePoint) != 0) return "文件不完整";
            if (info.Length != file.Size) return "大小异常";
            var result = verifyContents ? await ModelFileVerification.CheckAsync(info, file.Size, file.Sha256, forceVerification, ct)
                : ModelFileVerification.LastResult(info, file.Sha256);
            if (result is not ("已校验" or null)) return result;
            complete &= result == "已校验";
        }
        return complete ? "已校验" : "已存在";
    }

    public static long RemainingBytes(ModelItem model, string destination) => model.Files.Sum(file =>
        Downloads.RemainingBytes(Safety.Under(Staging(model, destination), file.Path), file.Size, file.Sha256));

    // This is a cheap space estimate; Fetch still verifies every completed member
    // before reuse and reserves a complete replacement if validation fails.
    public static long RemainingAllocationBytes(ModelItem model, string destination)
    {
        bool Complete(string path, ModelFile file)
        {
            if (!File.Exists(path)) return false;
            var info = new FileInfo(path);
            return (info.Attributes & FileAttributes.ReparsePoint) == 0 && info.Length == file.Size
                && ModelFileVerification.LastResult(info, file.Sha256) != "哈希异常";
        }
        var unexpectedArchitecture = model.Category == "wd_taggers" && new[] { "timm_arch.py", "preprocess.json" }
            .Any(name => File.Exists(Path.Combine(destination, name)) && !model.Files.Any(file => file.Path == name));
        if (!unexpectedArchitecture && Directory.Exists(destination) && (File.GetAttributes(destination) & FileAttributes.ReparsePoint) == 0
            && model.Files.All(file => Complete(Safety.Under(destination, file.Path), file))) return 0;
        var staging = Staging(model, destination);
        return model.Files.Sum(file =>
        {
            var path = Safety.Under(staging, file.Path);
            return Complete(path, file) ? 0 : File.Exists(path) ? file.Size
                : DownloadDiskSpace.RemainingAllocationBytes(path, file.Size, file.Sha256);
        });
    }

    public static async Task Fetch(Downloads downloads, ModelItem model, string destination, LauncherConfig config,
        IProgress<DownloadProgress>? progress, CancellationToken ct)
    {
        config = config.Clone();
        config.RequireEnvironmentWrite();
        if (!model.IsPackage || !model.CanDownload || string.IsNullOrWhiteSpace(destination))
            throw new InvalidDataException("模型包或目标目录尚未确认，请重新扫描。");
        DownloadTaskIdentity.ValidateModel(new(model, destination));
        destination = Path.TrimEndingDirectorySeparator(Path.GetFullPath(destination));
        var staging = Staging(model, destination);
        ModelPackagePublication.RequireSafePaths(destination, staging);
        var publication = publications.GetOrAdd(destination, _ => new(1, 1));
        await publication.WaitAsync(ct);
        var leases = new List<DownloadTargetLease>();
        try
        {
            // The historical staging name is shared by model id/revision, even when
            // two callers publish to different folder names. Lock both identities.
            foreach (var path in new[] { destination, staging }
                .Distinct(StringComparer.OrdinalIgnoreCase).Order(StringComparer.OrdinalIgnoreCase))
                leases.Add(await DownloadTargetLease.AcquireAsync(path, ct));
            await FetchLocked(downloads, model, destination, config, progress, ct);
        }
        finally { foreach (var lease in leases.AsEnumerable().Reverse()) lease.Dispose(); publication.Release(); }
    }

    private static async Task FetchLocked(Downloads downloads, ModelItem model, string destination, LauncherConfig config,
        IProgress<DownloadProgress>? progress, CancellationToken ct)
    {
        var staging = Staging(model, destination);
        ModelPackagePublication.RequireSafePaths(destination, staging);
        if (ModelPackagePublication.Pending(destination)) await RequireIdleAsync(config, ct);
        if (await ModelPackagePublication.RecoverAsync(model, destination, ct))
        {
            progress?.Report(new(model.Name, model.Size, model.Size, "已恢复并校验模型包发布"));
            return;
        }
        if (await State(model, destination, ct, forceVerification: true) == "已校验") return;
        var original = await ModelPackagePublication.SnapshotOriginalAsync(model, destination, ct);
        Safety.FreeSpace(staging, RemainingAllocationBytes(model, destination));
        var gate = new object();
        var received = model.Files.ToDictionary(file => file.Path, file => Math.Max(0, file.Size
            - Downloads.RemainingBytes(Safety.Under(staging, file.Path), file.Size, file.Sha256)), StringComparer.OrdinalIgnoreCase);
        // Preserve sequential legacy callers; the task dispatcher supplies the global two-file budget.
        var concurrency = downloads.Dispatcher is null ? 1 : 2;
        using var siblings = CancellationTokenSource.CreateLinkedTokenSource(ct);
        await Parallel.ForEachAsync(model.Files, new ParallelOptions { MaxDegreeOfParallelism = concurrency, CancellationToken = siblings.Token }, async (file, token) =>
        {
            token.ThrowIfCancellationRequested();
            var target = Safety.Under(staging, file.Path);
            try
            {
                LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(target)!);
                if (File.Exists(target) && (File.GetAttributes(target) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("模型暂存文件不能是链接，已保留：" + target);
                if (File.Exists(target) && !await Downloads.Verify(target, file.Size, file.Sha256, token))
                {
                    var retained = Safety.Under(Workspace(destination), "backups/" + Guid.NewGuid().ToString("N") + "-file");
                    LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(retained)!);
                    Directory.CreateDirectory(Path.GetDirectoryName(retained)!);
                    File.Move(target, retained);
                    lock (gate) received[file.Path] = 0;
                }
                var aggregate = new InlineProgress(value =>
                {
                    lock (gate)
                    {
                        received[file.Path] = Math.Clamp(value.Received, 0, file.Size);
                        progress?.Report(value with { Name = model.Name, Received = received.Values.Sum(), Total = model.Size });
                    }
                });
                await downloads.Fetch(model.Name, DownloadSources.ModelCandidates(file, config), target, file.Size, file.Sha256, aggregate, token,
                    NetworkPolicySnapshot.Capture(config));
                lock (gate) received[file.Path] = file.Size;
            }
            catch { siblings.Cancel(); throw; }
        });
        progress?.Report(new(model.Name, model.Size, model.Size, "校验并发布模型包") { Phase = "Publishing" });
        var transaction = await ModelPackagePublication.PrepareAsync(model, destination, original, ct);
        if (original is not null) await RequireIdleAsync(config, ct);
        await ModelPackagePublication.CommitAsync(model, destination, transaction);
        progress?.Report(new(model.Name, model.Size, model.Size, original is null ? "模型包已校验并就绪" : "模型包已修复，原目录已备份"));
    }

    private static async Task RequireIdleAsync(LauncherConfig config, CancellationToken ct)
    {
        if (string.IsNullOrWhiteSpace(config.ComfyRoot)) return;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(12));
        var token = deadline.Token;
        try
        {
            var comfy = await ServiceManager.CheckComfyReuseAsync(config, token);
            var studio = await ServiceManager.PortOpen(config.WebPort, token);
            var queue = comfy ? await ServiceManager.Json(config.ComfyUrl + "/queue", token) : null;
            if (studio)
            {
                var health = await ServiceManager.Json(config.WebUrl + "/api/launcher-health", token);
                if (!ServiceManager.IsWorkbenchHealth(health) || !ServiceManager.IsOurWebUi(health, config))
                    throw new IOException("无法确认工作台身份，请检查端口上的服务，再继续模型包恢复或替换。");
            }
            var batch = studio ? await ServiceManager.Json(config.WebUrl + "/api/batches/current", token) : null;
            var issue = FeaturePreparation.QueueIssue(comfy, queue, studio, batch);
            if (issue.Length > 0) throw new IOException(issue);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        { throw new TimeoutException("无法确认生成队列已空闲，请稍后重试模型包恢复或替换。"); }
    }

    // Pause/cancel retains verified files and partial files so retry resumes the whole package.
    private sealed class InlineProgress(Action<DownloadProgress> callback) : IProgress<DownloadProgress>
    { public void Report(DownloadProgress value) => callback(value); }
}
