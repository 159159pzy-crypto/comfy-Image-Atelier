using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed partial class UnconfiguredUpgradeTests
{
    // Captured before the public 2.0.2 notes were edited for pre-fix launchers.
    private static LauncherRelease OriginalRelease()
    {
        using var input = typeof(UnconfiguredUpgradeTests).Assembly.GetManifestResourceStream("launcher-release-2.0.2.json")!;
        return JsonSerializer.Deserialize<LauncherRelease>(input, JsonFile.StrictOptions)!;
    }

    private void CacheRelease(LauncherRelease release) =>
        JsonFile.Write(Path.Combine(State, "launcher-updates", "release-cache-" + LauncherUpdates.Repository.Replace('/', '-') + ".json"),
            new LauncherReleaseCache(DateTimeOffset.UtcNow, release));

    private sealed class PausingTransfer : IDownloadDispatcher
    {
        public TaskCompletionSource<DownloadRequest> Started { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public Task FetchAsync(DownloadRequest request, IProgress<DownloadProgress>? progress, CancellationToken ct)
        {
            Started.SetResult(request);
            return Task.Delay(Timeout.InfiniteTimeSpan, ct);
        }
    }

    private sealed class FailingTransfer : IDownloadDispatcher
    {
        public int Attempts { get; private set; }
        public Task FetchAsync(DownloadRequest request, IProgress<DownloadProgress>? progress, CancellationToken ct)
        {
            Attempts++;
            return Task.FromException(new IOException("测试下载中断"));
        }
    }

    [Fact]
    public async Task PublishedNotesPassLegacyDownloadRegistration()
    {
        var token = TestContext.Current.CancellationToken;
        var paths = await File.ReadAllLinesAsync(Path.Combine(AppContext.BaseDirectory, "launcher-fixture.txt"), token);
        var notes = await File.ReadAllTextAsync(Path.Combine(paths[1], "RELEASE_NOTES.md"), token);
        using var downloads = new Downloads();
        await using var service = new DownloadTaskService(downloads, State);
        // Older launchers pass the full release, including the raw Markdown, to the generic API.
        void Register(LauncherRelease release) => service.RegisterOwner("software", "更新", previous,
            payload: JsonSerializer.SerializeToElement(release, JsonFile.Options));
        var original = OriginalRelease();
        Assert.Throws<InvalidDataException>(() => Register(original));
        Register(original with { Notes = notes });
        Assert.Single(service.Owners);
    }

    [Fact]
    public async Task SoftwareRegistrationValidatesBothAssetUrlsAndMetadataBeforeSaving()
    {
        using var downloads = new Downloads();
        await using var service = new DownloadTaskService(downloads, State);
        var release = OriginalRelease();
        void Reject(LauncherRelease invalid) =>
            Assert.Throws<InvalidDataException>(() => service.RegisterSoftwareUpdate(invalid, previous));
        foreach (var change in new Func<string, string>[]
        {
            url => url.Replace("https://", "http://"),
            url => url.Replace("https://", "https://user:pass@"),
            url => url + "#section",
            url => url + "?Signature=temporary",
            url => url.Replace("github.com", "example.org"),
        })
        {
            Reject(release with { ExeUrl = change(release.ExeUrl) });
            Reject(release with { BuildInfoUrl = change(release.BuildInfoUrl) });
        }
        Reject(release with { Version = "2.0.2-beta" });
        Reject(release with { Tag = "2.0.1" });
        Reject(release with { Size = 0 });
        Reject(release with { Sha256 = new string('g', 64) });
        Reject(release with { BuildInfo = JsonSerializer.SerializeToElement(new { version = "2.0.1" }) });
        previous.ModelMirror = "https://example.org/mirror?Signature=temporary";
        Reject(release);
        Assert.Empty(service.Owners);
        Assert.False(File.Exists(Path.Combine(State, "download-tasks.json")));
    }

    [Fact]
    public async Task SoftwareRegistrationErrorIsShownWithoutStartingOrOverwritingDownloads()
    {
        var path = Path.Combine(State, "download-tasks.json");
        File.WriteAllText(path, "{");
        CacheRelease(OriginalRelease());
        await CheckSession(async (session, _) =>
        {
            session.Config.AutoCheckUpdates = false;
            var transfer = new FailingTransfer();
            session.Downloads.Dispatcher = transfer;
            await session.InitializeSoftwareUpdatesAsync();
            await session.DownloadSoftwareUpdateAsync();
            Assert.Contains("无法创建更新下载任务", session.SoftwareUpdateStatus);
            Assert.Contains("原文件已保留", session.SoftwareUpdateStatus);
            Assert.False(session.DownloadingSoftwareUpdate);
            Assert.Empty(session.DownloadTasks.Owners);
            Assert.Equal(0, transfer.Attempts);
        });
        Assert.Equal("{", File.ReadAllText(path));
    }

    [Theory]
    [InlineData("same")]
    [InlineData("version")]
    [InlineData("digest")]
    public async Task RetryingLegacyOwnerUsesOnlyMatchingCachedNotes(string cache)
    {
        var legacy = OriginalRelease() with { Notes = "旧任务保存的说明" };
        using var downloads = new Downloads();
        string id;
        await using (var service = new DownloadTaskService(downloads, State))
            id = service.RegisterOwner("software", "更新", previous,
                payload: JsonSerializer.SerializeToElement(legacy, JsonFile.Options)).Id;
        var release = OriginalRelease();
        CacheRelease(cache switch
        {
            "version" => release with
            {
                Version = "2.0.1", Tag = "2.0.1",
                ExeUrl = release.ExeUrl.Replace("2.0.2", "2.0.1"),
                BuildInfoUrl = release.BuildInfoUrl.Replace("2.0.2", "2.0.1"),
                BuildInfo = JsonSerializer.Deserialize<JsonElement>(release.BuildInfo.GetRawText().Replace("2.0.2", "2.0.1")),
            },
            "digest" => release with { Sha256 = new string('b', 64) },
            _ => release with { Sha256 = release.Sha256.ToUpperInvariant() },
        });
        await CheckSession(async (session, _) =>
        {
            session.Config.AutoCheckUpdates = false;
            var transfer = new FailingTransfer();
            session.Downloads.Dispatcher = transfer;
            await session.InitializeSoftwareUpdatesAsync();
            if (cache == "digest") Assert.False(session.SoftwareDownloadPaused);
            await session.ResumeDownloadOwnerAsync(id);
            var expected = cache == "same" ? release.Notes : legacy.Notes;
            Assert.Equal(expected, session.SoftwareReleaseNotes);
            await session.DownloadSoftwareUpdateAsync();
            Assert.Equal(2, transfer.Attempts);
            Assert.True(session.SoftwareDownloadNeedsRetry);
            Assert.Equal(expected, session.SoftwareReleaseNotes);
            var owner = Assert.Single(session.DownloadTasks.Owners);
            Assert.Equal(id, owner.Id);
            Assert.Equal(legacy.Notes, DownloadContextPresentation.SoftwareRelease(owner)?.Notes);
        });
    }

    [Fact]
    public async Task UpdateWithAnchoredNotesReachesTransferAndResumesWithMatchingNotes()
    {
        var release = OriginalRelease();
        Assert.Contains("guide.md#浏览旧版作品)。", release.Notes);
        CacheRelease(release);
        string? ownerId = null;
        async Task DownloadAndPause(LauncherSession session, CancellationToken token)
        {
            session.Config.AutoCheckUpdates = false;
            var transfer = new PausingTransfer();
            session.Downloads.Dispatcher = transfer;
            await session.InitializeSoftwareUpdatesAsync();
            Assert.Equal(release.Notes, session.SoftwareReleaseNotes);
            Assert.Equal(ownerId is not null, session.SoftwareDownloadPaused);
            var download = session.DownloadSoftwareUpdateAsync();
            try
            {
                if (await Task.WhenAny(download, transfer.Started.Task).WaitAsync(TimeSpan.FromSeconds(10), token) == download)
                    await download;
                Assert.True(transfer.Started.Task.IsCompletedSuccessfully, session.SoftwareUpdateStatus);
                var request = await transfer.Started.Task;
                Assert.Contains(release.ExeUrl, request.Urls);
                Assert.Equal(release.Sha256, request.Sha256, ignoreCase: true);
                Assert.Equal(release.Size, request.Size);
                Assert.Equal(release.Notes, session.SoftwareReleaseNotes);
            }
            finally
            {
                await session.PauseSoftwareDownloadAsync();
                await download.WaitAsync(TimeSpan.FromSeconds(5), token);
            }
            Assert.True(session.SoftwareDownloadPaused);
            Assert.Equal(release.Notes, session.SoftwareReleaseNotes);
            var owner = Assert.Single(session.DownloadTasks.Owners);
            ownerId ??= owner.Id;
            Assert.Equal(ownerId, owner.Id);
            Assert.Equal(DownloadTaskStatus.Paused, owner.Status);
            var frozen = Assert.IsType<LauncherRelease>(DownloadContextPresentation.SoftwareRelease(owner));
            Assert.Empty(frozen.Notes);
            Assert.Equal(release.Sha256, frozen.Sha256);
        }
        await CheckSession(DownloadAndPause);
        release = release with { Notes = "[修订后的说明](https://example.org/guide#section)。" };
        CacheRelease(release);
        await CheckSession(DownloadAndPause);
    }
}
