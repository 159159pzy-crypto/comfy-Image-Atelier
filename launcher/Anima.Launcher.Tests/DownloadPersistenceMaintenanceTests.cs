using System.Net;
using System.Security.Cryptography;
using Anima.Launcher.Core;

internal static class DownloadPersistenceMaintenanceTests
{
    public static async Task<int> Run(string work)
    {
        var count = 0;
        void Check(bool condition, string label)
        {
            if (!condition) throw new Exception("FAIL: " + label);
            count++;
            Console.WriteLine("PASS: " + label);
        }

        var root = Path.Combine(work, "download-persistence-maintenance");
        var bytes = Enumerable.Range(0, 2048).Select(value => (byte)value).ToArray();
        var sha = Convert.ToHexString(SHA256.HashData(bytes));
        DownloadRequest Request(string name) => new(name, ["https://example.com/" + name], Path.Combine(root, name), bytes.Length, sha)
            { Network = new("direct"), PreferHttpClient = true };

        var store = new DownloadTaskStore(Path.Combine(root, "archive"));
        DownloadTaskRecord Record(string name, DownloadTaskStatus status, ICollection<string>? ownerIds = null)
        {
            var request = Request(name);
            return new DownloadTaskRecord { Name = name, Destination = request.Destination, Size = request.Size, Sha256 = request.Sha256,
                Urls = request.Urls, Status = status, Fingerprint = DownloadTaskIdentity.Artifact(request), OwnerIds = [.. ownerIds ?? []] };
        }
        var owner = new DownloadOwnerRecord { Kind = "install", Title = "frozen plan" };
        owner.Fingerprint = DownloadTaskIdentity.Owner(owner);
        var runningPlanFile = Record("plan-file.bin", DownloadTaskStatus.Paused, [owner.Id]);
        var planReceipt = Record("plan-receipt.bin", DownloadTaskStatus.Completed, [owner.Id]);
        var inactiveFiles = Enumerable.Range(0, 10001).Select(i => Record($"history-{i}.bin", DownloadTaskStatus.Completed)).ToList();
        JsonFile.Write(store.FilePath, new DownloadTaskDatabase { Owners = [owner], Tasks = [.. inactiveFiles, runningPlanFile, planReceipt] });
        var loaded = store.Load();
        Check(store.LoadError is null && loaded.Tasks.Count == 10003 && loaded.SchemaVersion == 1,
            "legacy history past 10,000 records loads without discarding active plans");
        var blockedBackup = JsonFile.PreviousPath(store.FilePath);
        Directory.CreateDirectory(blockedBackup);
        try
        {
            try { store.Save(loaded); throw new Exception("Expected blocked archive commit"); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            Check(loaded.Archives is null && store.Load().Tasks.Count == 10003,
                "failed archive index replacement leaves both the current disk and memory records authoritative");
        }
        finally { Directory.Delete(blockedBackup); }

        store.Save(loaded);
        var restored = store.Load();
        var entry = restored.Archives!.Single();
        var archive = store.ReadArchive(entry);
        var ids = restored.Tasks.Concat(archive.Tasks).Select(task => task.Id).ToHashSet(StringComparer.Ordinal);
        Check(restored.SchemaVersion == 1 && restored.Owners.Single().Id == owner.Id && restored.Tasks.Any(task => task.Id == runningPlanFile.Id)
            && restored.Tasks.Any(task => task.Id == planReceipt.Id) && restored.Tasks.Count == 1002 && ids.Count == 10003
            && archive.Tasks.All(task => task.Status == DownloadTaskStatus.Completed) && restored.Tasks.Concat(archive.Tasks).Count() == ids.Count,
            "archiving retains every record and leaves incomplete tasks and completed install evidence attached to the current plan");
        var competing = new DownloadTaskStore(Path.GetDirectoryName(store.FilePath)!);
        var stale = competing.Load();
        restored.Tasks.Single(task => task.Id == runningPlanFile.Id).Error = "first writer";
        store.Save(restored);
        stale.Tasks.Single(task => task.Id == runningPlanFile.Id).Error = "stale writer";
        try { competing.Save(stale); throw new Exception("Expected stale write rejection"); }
        catch (IOException ex) when (ex.Message.Contains("另一实例", StringComparison.Ordinal)) { }
        Check(competing.Load().Tasks.Single(task => task.Id == runningPlanFile.Id).Error == "first writer",
            "a stale instance cannot overwrite another instance's task updates");
        await File.WriteAllTextAsync(store.FilePath, "{invalid task state");
        var recovered = store.Load();
        Check(store.LoadError is null && store.RecoveryNotice is not null && recovered.Archives!.Single() == entry
            && Directory.GetFiles(Path.GetDirectoryName(store.FilePath)!, "download-tasks.json.corrupt-*").Length == 1,
            "a corrupt task index restores the previous archive index and preserves the rejected file");
        // An older launcher rewrites only schema 1's original fields during a software rollback.
        JsonFile.Write(store.FilePath, new { recovered.SchemaVersion, recovered.Tasks, recovered.Owners });
        File.Delete(JsonFile.PreviousPath(store.FilePath));
        var afterRollback = store.Load();
        Check(afterRollback.Revision is null && afterRollback.Archives!.Single() == entry
            && afterRollback.Owners.Single().Id == owner.Id && afterRollback.Tasks.Any(task => task.Id == runningPlanFile.Id),
            "rollback can rewrite the original schema while the confirmed history index restores archived data without trusting orphan segments");

        var completionState = Path.Combine(root, "completion");
        var request = Request("final.bin");
        var receipt = new DownloadTaskStore(completionState);
        var previousPath = JsonFile.PreviousPath(receipt.FilePath);
        var aside = previousPath + ".test-lock";
        using var handler = new ByteHandler(bytes);
        using var downloads = new Downloads(handler: handler);
        await using var service = new DownloadTaskService(downloads, completionState);
        string? activeRevision = null;
        var sampled = false;
        try
        {
            await service.FetchAsync(request, new InlineProgress(progress =>
            {
                var current = receipt.Load().Revision;
                if (progress.Phase == "Connecting") activeRevision ??= current;
                if (progress.Phase != "Completed") return;
                sampled = activeRevision is not null && current == activeRevision;
                File.Move(previousPath, aside);
                Directory.CreateDirectory(previousPath);
            }), default);
            Check(sampled && await Downloads.Verify(request.Destination, bytes.Length, sha, default)
                && service.Tasks.Single().Status == DownloadTaskStatus.Completed && service.HasPendingPersistence
                && receipt.Load().Tasks.Single().Status == DownloadTaskStatus.Running,
                "progress leaves the durable running intent unchanged and a result write fault retains verified completion with a warning");
            try { await service.DisposeAsync(); throw new Exception("Expected a retryable shutdown failure"); }
            catch (IOException) { }
        }
        finally
        {
            if (Directory.Exists(previousPath)) Directory.Delete(previousPath);
            if (File.Exists(aside)) File.Move(aside, previousPath);
        }
        service.RetryPersistence();
        Check(!service.HasPendingPersistence && receipt.Load().Tasks.Single().Status == DownloadTaskStatus.Completed && handler.Requests == 1,
            "retry after shutdown flush failure durably records completion without downloading the verified file again");
        await service.DisposeAsync();
        Check(ReferenceEquals(downloads.Dispatcher, null), "shutdown resets its guard and detaches the dispatcher after a successful retry");
        return count;
    }

    private sealed class ByteHandler(byte[] bytes) : HttpMessageHandler
    {
        public int Requests;
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Interlocked.Increment(ref Requests);
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(bytes) });
        }
    }

    private sealed class InlineProgress(Action<DownloadProgress> report) : IProgress<DownloadProgress>
    {
        public void Report(DownloadProgress value) => report(value);
    }
}
