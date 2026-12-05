using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Anima.Launcher.Core;

internal static class ModelPackagePublication
{
    internal sealed record Receipt(int SchemaVersion, string Destination, string Staging, string Artifact,
        Guid BackupId, string? Original);

    internal static string Journal(string destination) => Safety.Under(ModelPackages.Workspace(destination),
        "publications/" + DownloadTaskIdentity.Hash(DownloadTaskIdentity.PathKey(destination)) + ".json");

    internal static bool Pending(string destination) => File.Exists(Journal(destination)) || Directory.Exists(Journal(destination));

    internal static string Backup(string destination, Receipt receipt) =>
        Safety.Under(ModelPackages.Workspace(destination), "backups/" + receipt.BackupId.ToString("N"));

    private static string Artifact(ModelItem model) => DownloadTaskIdentity.Hash(JsonSerializer.Serialize(new
    {
        model.Id, model.Revision, model.Category,
        Files = model.Files.OrderBy(file => file.Path, StringComparer.OrdinalIgnoreCase)
            .Select(file => new { file.Path, file.Size, Sha256 = file.Sha256.ToUpperInvariant() })
    }, JsonFile.Options));

    internal static void RequireSafePaths(string destination, string staging)
    {
        LauncherUpdateStore.RequireNoLinks(destination);
        LauncherUpdateStore.RequireNoLinks(staging);
        LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(Journal(destination))!);
        _ = DirectoryPresent(destination);
        _ = DirectoryPresent(staging);
    }

    internal static async Task<string?> SnapshotOriginalAsync(ModelItem model, string destination, CancellationToken ct)
    {
        if (!DirectoryPresent(destination)) return null;
        if (Directory.EnumerateFileSystemEntries(destination).Any()
            && !model.Files.Any(file => File.Exists(Safety.Under(destination, file.Path))))
            throw new IOException("现有目录不含此模型包的文件，已保留。请检查目标目录：" + destination);
        return await SnapshotAsync(destination, ct);
    }

    internal static async Task<Receipt> PrepareAsync(ModelItem model, string destination, string? original, CancellationToken ct)
    {
        var staging = ModelPackages.Staging(model, destination);
        RequireSafePaths(destination, staging);
        if (await SnapshotAsync(destination, ct) != original)
            throw Conflict(destination, "下载期间原目录的内容发生变化");
        RequireStagingFiles(model, staging, ct);
        if (await ModelPackages.State(model, staging, ct, forceVerification: true) != "已校验")
            throw new InvalidDataException("模型包校验未通过，未发布到 ComfyUI。");

        var receipt = new Receipt(1, DownloadTaskIdentity.PathKey(destination), DownloadTaskIdentity.PathKey(staging),
            Artifact(model), Guid.NewGuid(), original);
        var journal = Journal(destination);
        var backup = Backup(destination, receipt);
        LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(backup)!);
        if (original is not null) Directory.CreateDirectory(Path.GetDirectoryName(backup)!);
        ct.ThrowIfCancellationRequested();
        if (File.Exists(journal) || Directory.Exists(journal))
            throw Conflict(destination, "已有发布记录");
        JsonFile.Write(journal, receipt);
        return receipt;
    }

    internal static async Task<bool> RecoverAsync(ModelItem model, string destination, CancellationToken ct)
    {
        var staging = ModelPackages.Staging(model, destination);
        var journal = Journal(destination);
        var receipts = Path.GetDirectoryName(journal)!;
        if (Directory.Exists(receipts))
        {
            foreach (var other in Directory.EnumerateFiles(receipts, "*.json"))
            {
                ct.ThrowIfCancellationRequested();
                if (string.Equals(other, journal, StringComparison.OrdinalIgnoreCase)) continue;
                // Historical staging is shared between alternate destinations. Only the recorded owner may use it.
                var receipt = ReadReceipt(other);
                if (receipt is not null && receipt.Staging == DownloadTaskIdentity.PathKey(staging))
                    throw new IOException("模型暂存目录属于另一项待恢复的发布，请先继续该任务：" + receipt.Destination);
            }
        }

        var current = ReadReceipt(journal);
        if (current is null) return false;
        if (current.Destination != DownloadTaskIdentity.PathKey(destination) || current.Staging != DownloadTaskIdentity.PathKey(staging)
            || current.Artifact != Artifact(model))
            throw Conflict(destination, "发布记录的目标或固定模型包已变化，请使用原下载任务继续");

        var backup = Backup(destination, current);
        LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(backup)!);
        var hasBackup = DirectoryPresent(backup);
        var hasDestination = DirectoryPresent(destination);
        var hasStaging = DirectoryPresent(staging);
        if (hasBackup && (current.Original is null || await SnapshotAsync(backup, ct) != current.Original))
            throw Conflict(destination, "原目录备份的内容与记录不符，备份已保留于 " + backup);

        if (!hasStaging && hasDestination && hasBackup == (current.Original is not null)
            && await ModelPackages.State(model, destination, ct, forceVerification: true) == "已校验")
        {
            File.Delete(journal);
            return true;
        }

        if (hasBackup ? hasDestination : await SnapshotAsync(destination, ct) != current.Original)
            throw Conflict(destination, "目标目录与中断时的记录不符，现有文件和备份已保留");

        var staged = hasStaging && await ModelPackages.State(model, staging, ct, forceVerification: true) == "已校验";
        if (!staged)
        {
            // If the prepared bytes were lost or damaged, return the verified original before retrying the download.
            ct.ThrowIfCancellationRequested();
            if (hasBackup) Directory.Move(backup, destination);
            File.Delete(journal);
            return false;
        }

        RequireStagingFiles(model, staging, ct);
        ct.ThrowIfCancellationRequested();
        await CommitAsync(model, destination, current, originalAlreadyMoved: hasBackup);
        return true;
    }

    internal static async Task CommitAsync(ModelItem model, string destination, Receipt receipt, bool originalAlreadyMoved = false)
    {
        var staging = ModelPackages.Staging(model, destination);
        var backup = Backup(destination, receipt);
        RequireSafePaths(destination, staging);
        LauncherUpdateStore.RequireNoLinks(Path.GetDirectoryName(backup)!);
        if (receipt.Original is not null && !originalAlreadyMoved) Directory.Move(destination, backup);
        try { Directory.Move(staging, destination); }
        catch (Exception moveError) when (moveError is IOException or UnauthorizedAccessException)
        {
            try
            {
                if (receipt.Original is not null && !DirectoryPresent(destination))
                {
                    if (await SnapshotAsync(backup, CancellationToken.None) != receipt.Original)
                        throw Conflict(destination, "回退时发现备份内容已变化，备份已保留于 " + backup);
                    Directory.Move(backup, destination);
                }
            }
            catch (Exception restoreError) when (restoreError is IOException or UnauthorizedAccessException)
            {
                throw new IOException("模型包发布和原目录恢复均失败，已保留发布记录：" + Journal(destination),
                    new AggregateException(moveError, restoreError));
            }
            throw;
        }
        if (await ModelPackages.State(model, destination, CancellationToken.None, forceVerification: true) != "已校验")
            throw Conflict(destination, "发布后的文件校验未通过，请保留现有目录和备份后检查");
        File.Delete(Journal(destination));
    }

    private static Receipt? ReadReceipt(string path)
    {
        try
        {
            if ((File.GetAttributes(path) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidDataException("发布记录路径类型无效。");
            var value = JsonFile.Read<Receipt>(path);
            if (value.SchemaVersion != 1 || value.BackupId == Guid.Empty || value.Artifact is not { Length: 64 }
                || value.Original is { Length: not 64 } || !Path.IsPathFullyQualified(value.Destination ?? "")
                || !Path.IsPathFullyQualified(value.Staging ?? "")
                || !string.Equals(path, Journal(value.Destination!), StringComparison.OrdinalIgnoreCase)
                || !value.Staging!.StartsWith(ModelPackages.Workspace(value.Destination!) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("发布记录的版本或路径无效。");
            return value;
        }
        catch (Exception ex) when (ex is FileNotFoundException or DirectoryNotFoundException) { return null; }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException or InvalidDataException or ArgumentException or NotSupportedException)
        { throw new IOException("模型包发布记录无法读取，已保留，请先检查：" + path, ex); }
    }

    private static void RequireStagingFiles(ModelItem model, string staging, CancellationToken ct)
    {
        var allowed = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var file in model.Files)
        {
            var path = Safety.Under(staging, file.Path);
            allowed.Add(path);
            allowed.Add(path + ".download.lock");
            allowed.UnionWith(Downloads.PartialFiles(path));
            for (var parent = Path.GetDirectoryName(path); parent is not null && !parent.Equals(staging, StringComparison.OrdinalIgnoreCase);
                parent = Path.GetDirectoryName(parent)) allowed.Add(parent);
        }
        foreach (var item in Entries(staging, ct))
            if (!allowed.Contains(item.FullName))
                throw new IOException("模型包暂存目录含未确认的文件，已保留：" + item.FullName);
    }

    private static async Task<string?> SnapshotAsync(string directory, CancellationToken ct)
    {
        if (!DirectoryPresent(directory)) return null;
        using var digest = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        foreach (var item in Entries(directory, ct).OrderBy(item => item.FullName, StringComparer.Ordinal))
        {
            ct.ThrowIfCancellationRequested();
            digest.AppendData(Encoding.UTF8.GetBytes(Path.GetRelativePath(directory, item.FullName) + "\0"));
            if (item is DirectoryInfo) { digest.AppendData([0]); continue; }
            digest.AppendData([1]);
            await using var input = new FileStream(item.FullName, FileMode.Open, FileAccess.Read, FileShare.Read,
                bufferSize: 81920, FileOptions.Asynchronous | FileOptions.SequentialScan);
            digest.AppendData(await SHA256.HashDataAsync(input, ct));
        }
        return Convert.ToHexString(digest.GetHashAndReset());
    }

    private static IEnumerable<FileSystemInfo> Entries(string directory, CancellationToken ct)
    {
        var directories = new Stack<DirectoryInfo>();
        directories.Push(new(directory));
        while (directories.TryPop(out var parent))
        {
            ct.ThrowIfCancellationRequested();
            if ((parent.Attributes & FileAttributes.ReparsePoint) != 0)
                throw new IOException("模型包目录不能经过链接：" + parent.FullName);
            foreach (var item in parent.EnumerateFileSystemInfos())
            {
                ct.ThrowIfCancellationRequested();
                if ((item.Attributes & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("模型包包含链接，已保留：" + item.FullName);
                if (item is DirectoryInfo folder) directories.Push(folder);
                yield return item;
            }
        }
    }

    private static bool DirectoryPresent(string path)
    {
        try
        {
            var attributes = File.GetAttributes(path);
            if ((attributes & FileAttributes.Directory) == 0 || (attributes & FileAttributes.ReparsePoint) != 0)
                throw new IOException("模型包路径包含文件或链接，已保留：" + path);
            return true;
        }
        catch (Exception ex) when (ex is FileNotFoundException or DirectoryNotFoundException) { return false; }
    }

    private static IOException Conflict(string destination, string reason) =>
        new("模型包发布需要检查。" + reason + "。记录：" + Journal(destination));
}
