namespace Anima.Launcher.Core;

/// <summary>Atomic task intent storage. Loading never starts engines or contacts a source.</summary>
public sealed class DownloadTaskStore
{
    internal const int ArchiveTrigger = 2000;
    private const int RecentHistory = 1000;
    private readonly object sync = new();
    public string FilePath { get; }
    public string? LoadError { get; private set; }
    public string? RecoveryNotice { get; private set; }
    public string? ArchiveWarning { get; private set; }
    private string ArchiveDirectory => Path.Combine(Path.GetDirectoryName(FilePath)!, "download-history");
    private string ArchiveIndexPath => Path.Combine(ArchiveDirectory, "index.json");
    public DownloadTaskStore(string stateDirectory) => FilePath = Path.Combine(Path.GetFullPath(stateDirectory), "download-tasks.json");

    public DownloadTaskDatabase Load()
    {
        lock (sync)
        {
            LoadError = null;
            RecoveryNotice = null;
            ArchiveWarning = null;
            if (!File.Exists(FilePath) && !Directory.Exists(FilePath) && !File.Exists(JsonFile.PreviousPath(FilePath))) return new();
            try
            {
                var result = JsonFile.ReadRecoverable<DownloadTaskDatabase>(FilePath, Validate, out var rejected);
                if (rejected is not null)
                    RecoveryNotice = rejected == JsonFile.PreviousPath(FilePath)
                        ? "已用上一份有效记录恢复缺失的下载任务文件。备份：" + rejected
                        : "已从上一份有效记录恢复下载任务。损坏原件已保留：" + rejected;
                if (result.Archives is { Count: > 0 } entries) ConfirmArchives(entries);
                else if (result.Revision is null) RecoverLegacyArchiveIndex(result);
                return result;
            }
            catch (Exception ex) when (ex is IOException or InvalidDataException or UnauthorizedAccessException or System.Text.Json.JsonException
                or ArgumentException or InvalidOperationException or NotSupportedException)
            {
                LoadError = "下载任务记录无法读取，原文件已保留，暂不覆盖：" + ex.Message;
                return new();
            }
        }
    }

    public void Save(DownloadTaskDatabase value) => Save(value, [], []);

    internal void Save(DownloadTaskDatabase value, IEnumerable<string> runningTasks, IEnumerable<string> runningOwners)
    {
        lock (sync)
        {
            if (LoadError is not null) throw new IOException(LoadError);
            Validate(value);
            DownloadTaskDatabase next;
            try
            {
                next = PrepareArchive(value, runningTasks, runningOwners);
                ArchiveWarning = null;
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            {
                next = value;
                ArchiveWarning = "历史归档暂时无法写入，已完成记录仍保留在任务列表中。" + ex.Message;
            }
            var persisted = new DownloadTaskDatabase { Tasks = next.Tasks, Owners = next.Owners, Archives = next.Archives,
                SchemaVersion = next.SchemaVersion, Revision = Guid.NewGuid().ToString("N") };
            JsonFile.WriteRecoverable(FilePath, persisted, checkCurrent: current =>
            {
                if (current?.Revision != value.Revision) throw new IOException("下载任务记录已由另一实例修改，请重启后重新检查。");
                if (current is null) return;
                try { Validate(current); }
                catch (Exception error) when (error is InvalidDataException or ArgumentException or NotSupportedException)
                { throw new IOException("当前下载记录无法校验，请重启后先恢复记录。", error); }
            });
            value.Tasks = persisted.Tasks;
            value.Owners = persisted.Owners;
            value.Archives = persisted.Archives;
            value.SchemaVersion = persisted.SchemaVersion;
            value.Revision = persisted.Revision;
            if (!ReferenceEquals(value, next) && next.Archives is { Count: > 0 } entries) ConfirmArchives(entries);
        }
    }

    public DownloadTaskDatabase ReadArchive(DownloadArchiveEntry entry)
    {
        if (!Guid.TryParseExact(entry.Id, "N", out _)) throw new InvalidDataException("归档编号无效。");
        var archive = JsonFile.Read<DownloadTaskDatabase>(ArchivePath(entry.Id));
        Validate(archive);
        if (archive.Archives is not null || archive.Revision is not null
            || archive.Tasks.Count != entry.FileCount || archive.Owners.Count != entry.BatchCount
            || archive.Tasks.Any(task => task.Status != DownloadTaskStatus.Completed)
            || archive.Owners.Any(owner => owner.Status != DownloadTaskStatus.Completed))
            throw new InvalidDataException("已完成下载归档与索引不一致。");
        return archive;
    }

    private string ArchivePath(string id) => Path.Combine(ArchiveDirectory, id + ".json");

    private void ConfirmArchives(IReadOnlyList<DownloadArchiveEntry> entries)
    {
        // Schema 1 launchers may rewrite the main JSON without the extra archive field.
        // Mirror only committed references so a downgrade cannot orphan acknowledged history.
        try
        {
            var known = ReadArchiveIndex();
            if (known is not null && entries.All(known.Entries.Contains)) return;
            var next = new ArchiveIndex { Entries = entries.ToList() };
            JsonFile.WriteRecoverable(ArchiveIndexPath, next, checkCurrent: current =>
            {
                if (current is not null) ValidateArchiveIndex(current);
                next.Entries = [.. (current?.Entries ?? []).Concat(entries).DistinctBy(entry => entry.Id).OrderBy(entry => entry.ArchivedAt)];
            });
        }
        catch (Exception ex) when (IsArchiveReadError(ex))
        { ArchiveWarning = "已保留下载历史，归档索引备份暂时无法更新。" + ex.Message; }
    }

    private ArchiveIndex? ReadArchiveIndex()
    {
        if (!File.Exists(ArchiveIndexPath) && !File.Exists(JsonFile.PreviousPath(ArchiveIndexPath))) return null;
        var index = JsonFile.ReadRecoverable<ArchiveIndex>(ArchiveIndexPath, ValidateArchiveIndex, out var rejected);
        if (rejected is not null) ArchiveWarning = "下载历史索引已从备份恢复。原记录：" + rejected;
        return index;
    }

    private void RecoverLegacyArchiveIndex(DownloadTaskDatabase value)
    {
        // A previous launcher can save after rollback. Only the mirror or a committed previous
        // main record can prove archival ownership. An unindexed JSON from an interrupted write is ignored.
        var entries = new List<DownloadArchiveEntry>();
        try { if (ReadArchiveIndex() is { } index) entries.AddRange(index.Entries); }
        catch (Exception ex) when (IsArchiveReadError(ex)) { ArchiveWarning = "无法读取下载历史索引。" + ex.Message; }
        var previousPath = JsonFile.PreviousPath(FilePath);
        if (File.Exists(previousPath))
        {
            try
            {
                var previous = JsonFile.Read<DownloadTaskDatabase>(previousPath);
                Validate(previous);
                if (previous.Archives is { } prior) entries.AddRange(prior);
            }
            catch (Exception ex) when (IsArchiveReadError(ex)) { ArchiveWarning = "无法核对上一份下载记录的历史索引。" + ex.Message; }
        }
        if (entries.Count == 0) return;
        var fileIds = value.Tasks.Select(task => task.Id).ToHashSet(StringComparer.Ordinal);
        var ownerIds = value.Owners.Select(owner => owner.Id).ToHashSet(StringComparer.Ordinal);
        var recovered = new List<DownloadArchiveEntry>();
        foreach (var entry in entries.DistinctBy(entry => entry.Id).OrderByDescending(entry => entry.ArchivedAt))
        {
            try
            {
                var archive = ReadArchive(entry);
                if (archive.Tasks.Any(task => fileIds.Contains(task.Id)) || archive.Owners.Any(owner => ownerIds.Contains(owner.Id))) continue;
                fileIds.UnionWith(archive.Tasks.Select(task => task.Id));
                ownerIds.UnionWith(archive.Owners.Select(owner => owner.Id));
                recovered.Add(entry);
            }
            catch (Exception ex) when (IsArchiveReadError(ex)) { ArchiveWarning = "部分下载归档暂时无法恢复。" + ex.Message; }
        }
        if (recovered.Count > 0) value.Archives = [.. recovered.AsEnumerable().Reverse()];
    }

    private static bool IsArchiveReadError(Exception ex) => ex is IOException or InvalidDataException or UnauthorizedAccessException
        or ArgumentException or NotSupportedException or System.Text.Json.JsonException;

    private sealed class ArchiveIndex
    {
        [System.Text.Json.Serialization.JsonRequired]
        public int SchemaVersion { get; init; } = 1;
        [System.Text.Json.Serialization.JsonRequired]
        public List<DownloadArchiveEntry> Entries { get; set; } = [];
    }

    private static void ValidateArchiveIndex(ArchiveIndex index)
    {
        if (index.SchemaVersion != 1 || index.Entries is not { Count: > 0 } || InvalidArchiveEntries(index.Entries))
            throw new InvalidDataException("下载历史索引无效。");
    }

    private DownloadTaskDatabase PrepareArchive(DownloadTaskDatabase value, IEnumerable<string> runningTasks,
        IEnumerable<string> runningOwners)
    {
        if (value.Tasks.Count <= ArchiveTrigger && value.Owners.Count <= ArchiveTrigger) return value;
        var busyTasks = runningTasks.ToHashSet(StringComparer.Ordinal);
        var busyOwners = runningOwners.ToHashSet(StringComparer.Ordinal);
        var protectedOwners = value.Owners.Where(owner => owner.IsResourceGroup).SelectMany(owner => owner.ResourceOwnerIds.Values)
            .Concat(value.Owners.Select(owner => owner.SupersededBy).OfType<string>()).ToHashSet(StringComparer.Ordinal);
        var filesByOwner = value.Tasks.SelectMany(task => task.OwnerIds.Select(id => (id, task))).ToLookup(pair => pair.id, pair => pair.task);
        // A batch is moved as a unit. Retain runnable plans, relational history, and files shared by batches.
        var owners = value.Owners.Where(owner => owner.Status == DownloadTaskStatus.Completed && owner.Kind is "file" or "models")
            .OrderByDescending(owner => owner.UpdatedAt).Skip(RecentHistory)
            .Where(owner => !owner.IsResourceGroup && owner.SupersededBy is null && !protectedOwners.Contains(owner.Id)
                && !busyOwners.Contains(owner.Id) && filesByOwner[owner.Id].All(task => task.Status == DownloadTaskStatus.Completed
                    && task.OwnerIds.Count == 1 && !busyTasks.Contains(task.Id))).ToList();
        var ownerIds = owners.Select(owner => owner.Id).ToHashSet(StringComparer.Ordinal);
        var files = value.Tasks.Where(task => task.Status == DownloadTaskStatus.Completed && task.OwnerIds.Count == 0)
            .OrderByDescending(task => task.UpdatedAt).Skip(RecentHistory).Where(task => !busyTasks.Contains(task.Id))
            .Concat(value.Tasks.Where(task => task.OwnerIds.Count == 1 && ownerIds.Contains(task.OwnerIds[0]))).ToList();
        if (owners.Count == 0 && files.Count == 0) return value;
        var archivedFiles = files.Select(task => task.Id).ToHashSet(StringComparer.Ordinal);
        var entry = new DownloadArchiveEntry(Guid.NewGuid().ToString("N"), DateTimeOffset.UtcNow, files.Count, owners.Count);
        // Commit the immutable archive first. Until the main index is replaced, its current records remain authoritative.
        JsonFile.Write(ArchivePath(entry.Id), new DownloadTaskDatabase { Owners = owners, Tasks = files });
        return new DownloadTaskDatabase
        {
            Archives = [.. value.Archives ?? [], entry],
            Owners = value.Owners.Where(owner => !ownerIds.Contains(owner.Id)).ToList(),
            Tasks = value.Tasks.Where(task => !archivedFiles.Contains(task.Id)).ToList()
        };
    }

    private static void Validate(DownloadTaskDatabase value)
    {
        if (value.SchemaVersion != 1) throw new NotSupportedException("请使用支持此下载记录版本的启动器。");
        if (value.Tasks is null || value.Owners is null || (value.Revision is not null && !Guid.TryParseExact(value.Revision, "N", out _))
            || (value.Archives is { } archives && InvalidArchiveEntries(archives)))
            throw new InvalidDataException("不支持的下载任务记录。");
        var owners = new Dictionary<string, DownloadOwnerRecord>(StringComparer.Ordinal);
        foreach (var owner in value.Owners)
        {
            if (owner is null || !Guid.TryParseExact(owner.Id, "N", out _) || !owners.TryAdd(owner.Id, owner)
                || !Enum.IsDefined(owner.Status) || string.IsNullOrWhiteSpace(owner.Kind)
                || owner.Configuration is null || owner.Models is null || owner.CompletedModelIds is null || owner.ResourceOwnerIds is null
                || owner.Models.Any(model => model is null || model.Model is null))
                throw new InvalidDataException("下载批次记录无效。");
            var modelIds = owner.Models.Select(m => m.Model.Id).ToHashSet(StringComparer.Ordinal);
            if (modelIds.Count != owner.Models.Length
                || owner.CompletedModelIds.Distinct(StringComparer.Ordinal).Count() != owner.CompletedModelIds.Count
                || owner.CompletedModelIds.Any(id => !modelIds.Contains(id)))
                throw new InvalidDataException("下载批次的模型身份或完成记录无效。");
            owner.Configuration.Validate();
            DownloadTaskIdentity.ValidatePayload(System.Text.Json.JsonSerializer.SerializeToElement(owner.Configuration, JsonFile.Options));
            if (owner.Payload is { } payload) DownloadTaskIdentity.ValidatePayload(payload);
            foreach (var model in owner.Models) DownloadTaskIdentity.ValidateModel(model);
            DownloadTaskIdentity.ValidatePayload(System.Text.Json.JsonSerializer.SerializeToElement(owner.Models, JsonFile.Options));
            if (owner.Fingerprint != DownloadTaskIdentity.Owner(owner)) throw new InvalidDataException("下载批次固定内容发生变化，请重新确认。");
        }
        // A superseded plan may only point forward to another verified review for the same environment.
        var latestRoots = new Dictionary<string, string?>(StringComparer.Ordinal);
        foreach (var owner in value.Owners.AsEnumerable().Reverse())
        {
            var reviewRoot = DownloadTaskIdentity.EnvironmentReviewRoot(owner);
            if (owner.SupersededBy is { } replacement && (reviewRoot is null || !DownloadTaskIdentity.Terminal(owner.Status)
                || !latestRoots.TryGetValue(replacement, out var targetRoot) || targetRoot != reviewRoot))
                throw new InvalidDataException("历史安装计划与替代方案的关联无效。");
            latestRoots.Add(owner.Id, reviewRoot);
        }
        foreach (var owner in value.Owners.Where(owner => owner.IsResourceGroup))
        {
            if (owner.Kind != "models" || owner.Models.Length <= 1 || owner.ResourceOwnerIds.Count != owner.Models.Length
                || owner.ResourceOwnerIds.Values.Distinct(StringComparer.Ordinal).Count() != owner.Models.Length)
                throw new InvalidDataException("模型资源批次关联无效。");
            foreach (var intent in owner.Models)
            {
                if (!owner.ResourceOwnerIds.TryGetValue(intent.Model.Id, out var childId))
                    throw new InvalidDataException("模型资源批次缺少子任务关联。");
                owners.TryGetValue(childId, out var child);
                var expected = new DownloadOwnerRecord { Kind = "models", EnvironmentRoot = owner.EnvironmentRoot,
                    Configuration = owner.Configuration, Models = [intent], Payload = owner.Payload };
                if (child is null || child.IsResourceGroup || child.Fingerprint != DownloadTaskIdentity.Owner(expected))
                    throw new InvalidDataException("模型资源子任务与原批次的固定内容不一致。");
            }
        }
        var ids = new HashSet<string>(StringComparer.Ordinal);
        foreach (var task in value.Tasks)
        {
            if (task is null || !Guid.TryParseExact(task.Id, "N", out _) || !ids.Add(task.Id)
                || !Enum.IsDefined(task.Status) || task.Attempts < 0 || task.SourceRetryCount < 0
                || task.Urls is null || task.OwnerIds is null || task.OwnerIds.Any(id => id is null || !owners.ContainsKey(id))
                || task.OwnerIds.Count != task.OwnerIds.Distinct(StringComparer.Ordinal).Count())
                throw new InvalidDataException("下载文件任务记录无效。");
            DownloadTaskIdentity.Validate(task.Request());
            if (task.Fingerprint != DownloadTaskIdentity.Artifact(task.Request()))
                throw new InvalidDataException("下载任务的目标或内容发生变化，请重新确认。");
        }
    }

    private static bool InvalidArchiveEntries(List<DownloadArchiveEntry> entries) =>
        entries.Any(entry => entry is null || !Guid.TryParseExact(entry.Id, "N", out _) || entry.ArchivedAt == default
            || entry.FileCount < 0 || entry.BatchCount < 0 || (entry.FileCount == 0 && entry.BatchCount == 0))
        || entries.Select(entry => entry.Id).Distinct(StringComparer.Ordinal).Count() != entries.Count;
}
