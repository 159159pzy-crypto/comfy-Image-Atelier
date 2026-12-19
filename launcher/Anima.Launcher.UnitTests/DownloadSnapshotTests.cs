using System.Security.Cryptography;
using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class DownloadSnapshotTests : IDisposable
{
    private readonly DirectoryInfo state = Directory.CreateTempSubdirectory("atelier-transfers-");
    private const string Url = "https://example.invalid/fixture.bin";
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    public void Dispose() => state.Delete(true);

    [Fact]
    public async Task IsolatedLedgerTracksReservationsAndRestoresTheParentAfterAwait()
    {
        var destination = Path.Combine(state.FullName, "target.bin");
        var parent = Path.Combine(state.FullName, "parent");
        var child = Path.Combine(state.FullName, "child");
        const long capacity = DownloadDiskSpace.SafetyMargin + 10_000;
        var options = new DownloadDiskSpaceOptions { AvailableBytes = _ => capacity };
        Task<long> Free() => DownloadDiskSpace.AvailableForPlanningAsync(destination, Token, options);
        using var outer = DownloadDiskSpace.UseLedgerDirectory(parent);
        await using (var hold = await DownloadDiskSpace.AcquireAsync(destination, 200, ct: Token, options: options))
        {
            Assert.Equal(capacity - 200, await Task.Run(Free, Token));
            using (DownloadDiskSpace.UseLedgerDirectory(child))
            {
                Assert.Equal(capacity, await Free());
                await using var second = await DownloadDiskSpace.AcquireAsync(destination, 500, ct: Token, options: options);
                Assert.Equal(capacity - 500, await Free());
                Assert.Equal(capacity - 200, await DownloadDiskSpace.AvailableForPlanningAsync(
                    destination, Token, options with { LedgerRoot = parent }));
            }
            Assert.Equal(capacity - 200, await Free());
        }
        Assert.Equal(capacity, await Free());
        foreach (var directory in new[] { parent, child })
            Assert.Equal("[]", File.ReadAllText(Assert.Single(Directory.GetFiles(directory, "*.json"))).Trim());
    }

    [Fact]
    public async Task SnapshotIsolatedDownToMutableArgumentsAndNestedFiles()
    {
        var model = new ModelItem("fixture", "test", "package", "clip", "fixture.bin", ["alias"], 100,
            new string('b', 64), [Url], "fixture", "")
        {
            Revision = new string('a', 40),
            Files = [new("model.bin", 100, new string('b', 64), [Url])]
        };
        var config = new LauncherConfig { ComfyRoot = state.FullName, ComfyArguments = ["--lowvram"] };
        Assert.Equal(JsonSerializer.Serialize(config, JsonFile.Options), JsonSerializer.Serialize(config.Clone(), JsonFile.Options));
        using var ledger = DownloadDiskSpace.UseLedgerDirectory(Path.Combine(state.FullName, "ledger"));
        using var downloads = new Downloads();
        await using var service = new DownloadTaskService(downloads, state.FullName);
        var registered = service.RegisterOwner("models", "fixture", config, [new(model, Path.Combine(state.FullName, "package"))]);
        var edited = Assert.Single(service.GetSnapshot().Owners);
        edited.Configuration.ComfyArguments.Clear();
        edited.Models[0].Model.Urls[0] = "bad";
        edited.Models[0].Model.Aliases[0] = "bad";
        edited.Models[0].Model.Files[0].Urls[0] = "bad";
        edited.ResourceOwnerIds.Add("bad", "other");
        edited.CompletedModelIds.Add("bad");
        var current = Assert.Single(service.Owners);
        Assert.Equal(JsonSerializer.Serialize(registered, JsonFile.Options), JsonSerializer.Serialize(current, JsonFile.Options));
    }

    [Fact]
    public async Task ProgressHasNoIntentWriteAndRecoveryUsesRealPartialCheckpoint()
    {
        var file = Path.Combine(state.FullName, "fixture.bin");
        var bytes = "deterministic fixture"u8.ToArray();
        var digest = Convert.ToHexString(SHA256.HashData(bytes));
        await File.WriteAllBytesAsync(file, bytes, Token);
        var store = new DownloadTaskStore(state.FullName);
        using var ledger = DownloadDiskSpace.UseLedgerDirectory(Path.Combine(state.FullName, "ledger"));
        using var downloads = new Downloads();
        await using (var tasks = new DownloadTaskService(downloads, state.FullName))
        {
            var observed = false;
            await tasks.FetchAsync(new("fixture", [Url], file, bytes.Length, digest), new InlineProgress(progress =>
            {
                observed = true;
                Assert.Equal(bytes.Length, progress.Received);
                var live = Assert.Single(tasks.GetSnapshot().Tasks);
                Assert.Equal(bytes.Length, live.Received);
                live.Urls[0] = "bad";
                live.OwnerIds.Add("bad");
                var persisted = Assert.Single(store.Load().Tasks);
                Assert.Equal(DownloadTaskStatus.Running, persisted.Status);
                Assert.Equal(0, persisted.Received);
            }), Token);
            Assert.True(observed);
            var saved = Assert.Single(store.Load().Tasks);
            Assert.Equal(DownloadTaskStatus.Completed, saved.Status);
            Assert.Equal(bytes.Length, saved.Received);
            Assert.Equal(Url, saved.Urls[0]);
            Assert.Empty(saved.OwnerIds);
        }

        var interrupted = store.Load();
        interrupted.Tasks[0].Status = DownloadTaskStatus.Running;
        store.Save(interrupted);
        File.Delete(file);
        await File.WriteAllBytesAsync(file + ".part", bytes[..4], Token);
        JsonFile.Write(file + ".part.json", new ResumeInfo(digest, bytes.Length, Url, null));
        await using var recovered = new DownloadTaskService(downloads, state.FullName);
        var task = Assert.Single(recovered.Tasks);
        Assert.Equal(DownloadTaskStatus.Paused, task.Status);
        Assert.Equal(4, task.Received);
        Assert.Equal(4, Assert.Single(store.Load().Tasks).Received);
        Assert.False(recovered.HasRunningTasks);
    }

    [Fact]
    public async Task StablePausedIntentsNeedNoWriteWhenOpeningReadOnlyBackup()
    {
        using var ledger = DownloadDiskSpace.UseLedgerDirectory(Path.Combine(state.FullName, "ledger"));
        using var downloads = new Downloads();
        await using (var service = new DownloadTaskService(downloads, state.FullName))
            service.RegisterOwner("models", "fixture", new LauncherConfig { ComfyRoot = state.FullName });
        var store = new DownloadTaskStore(state.FullName);
        var before = await File.ReadAllBytesAsync(store.FilePath, Token);
        Directory.CreateDirectory(store.FilePath + ".tmp");
        await using var restored = new DownloadTaskService(downloads, state.FullName);
        var paused = Assert.Single(restored.Owners);
        Assert.Equal(DownloadTaskStatus.Paused, paused.Status);
        Assert.NotNull(Record.Exception(() => restored.SetOwnerPhase(paused.Id, "changed", "not committed")));
        Assert.Equal(paused.Phase, Assert.Single(restored.Owners).Phase);
        var invoked = false;
        var error = await Record.ExceptionAsync(() => restored.RunOwnerAsync(restored.Owners.Single().Id, _ =>
        {
            invoked = true;
            return Task.CompletedTask;
        }, Token));
        Assert.True(error is IOException or UnauthorizedAccessException);
        Assert.False(invoked);
        Assert.Equal(before, await File.ReadAllBytesAsync(store.FilePath, Token));
    }

    private sealed class InlineProgress(Action<DownloadProgress> report) : IProgress<DownloadProgress>
    {
        public void Report(DownloadProgress value) => report(value);
    }
}
