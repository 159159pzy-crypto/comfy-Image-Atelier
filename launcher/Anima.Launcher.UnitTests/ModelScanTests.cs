using System.Diagnostics;
using System.Net;
using System.Security.Cryptography;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class ModelScanTests(ITestOutputHelper output) : IDisposable
{
    private readonly DirectoryInfo state = Directory.CreateTempSubdirectory("atelier-scan-");
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    private const string Url = "https://fixture.invalid/model.bin";
    public void Dispose() => state.Delete(true);

    [Fact]
    public async Task CanonicalPathsUniqueSubfoldersAndAliasesRespectRootOrderAndRefresh()
    {
        var primary = state.CreateSubdirectory("默认路径");
        var secondary = state.CreateSubdirectory("other");
        var first = primary.CreateSubdirectory("first");
        var second = primary.CreateSubdirectory("second");
        var model = new ModelItem("id", "model", "group", "clip", "model.bin", ["legacy.bin"], 1, "", [], "", "");
        var probe = new ProbeResult(state.FullName, "", new() { ["clip"] = [primary.FullName, secondary.FullName] });
        async Task<string?> Lookup()
            => Assert.Single(await Inventory.Scan(probe, new(1, [model]), false, Token)).FoundPath;
        async Task<string> Create(DirectoryInfo parent, string name)
        {
            var path = Path.Combine(parent.FullName, name);
            await File.WriteAllBytesAsync(path, [1], Token);
            return path;
        }

        var other = await Create(secondary, "model.bin");
        Assert.Equal(other, await Lookup());
        var alias = await Create(primary, "legacy.bin");
        Assert.Equal(alias, await Lookup());
        var nested = await Create(first, "model.bin");
        Assert.Equal(nested, await Lookup());
        await Create(second, "model.bin");
        Assert.Equal(alias, await Lookup()); // Ambiguous nested matches do not pick the first file.
        var direct = await Create(primary, "model.bin");
        Assert.Equal(direct, await Lookup());
        File.Delete(direct);
        File.Delete(alias);
        Assert.Equal(other, await Lookup());
        using var canceled = new CancellationTokenSource();
        canceled.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            Inventory.Scan(probe, new(1, [model]), false, canceled.Token));
    }

    [Fact]
    [Trait("Category", "ModelScanBenchmark")]
    public async Task RepeatedScanOfDownloadedFilesStillDetectsSameLengthSameTimestampCorruption()
    {
        const int count = 12, missing = 24, repetitions = 7;
        var data = new byte[2 * 1024 * 1024];
        new Random(42).NextBytes(data);
        var sha = Convert.ToHexString(SHA256.HashData(data));
        var root = state.CreateSubdirectory("models");
        var folders = Enumerable.Range(0, 16).Select(i => root.CreateSubdirectory($"group-{i}")).ToArray();
        foreach (var folder in folders)
            for (var i = 0; i < 100; i++)
                File.WriteAllBytes(Path.Combine(folder.FullName, $"unrelated-{i}.bin"), []);
        var list = Enumerable.Range(0, count + missing).Select(i =>
            new ModelItem($"model-{i}", $"model-{i}", "fixture", "clip", $"model-{i}.bin",
                [$"old-{i}.bin"], data.Length, sha, [Url], "fixture", "")).ToArray();
        var manifest = new ModelManifest(1, list);
        var probe = new ProbeResult(state.FullName, "", new() { ["clip"] = [root.FullName] });
        using var source = new ModelSource(data);
        using var ledger = DownloadDiskSpace.UseLedgerDirectory(Path.Combine(state.FullName, "ledger"));
        using var downloads = new Downloads(handler: source);
        for (var i = 0; i < count; i++)
        {
            var path = Path.Combine(folders[i].FullName, list[i].RelativePath);
            await downloads.Fetch(list[i].Name, list[i].Urls, path, data.Length, sha, null, Token, new("direct"));
        }
        Assert.Equal(count, source.Requests);
        async Task<List<ModelStatus>> Measure(bool hashes)
        {
            List<ModelStatus> result = [];
            var samples = new List<double>();
            for (var i = 0; i <= repetitions; i++)
            {
                var clock = Stopwatch.StartNew();
                result = await Inventory.Scan(probe, manifest, hashes, Token);
                clock.Stop();
                if (i > 0) samples.Add(clock.Elapsed.TotalMilliseconds);
                Assert.Equal(count, result.Count(r => !r.Missing));
                Assert.Equal(missing, result.Count(r => r.Missing));
                if (hashes) Assert.All(result.Take(count), item => Assert.Equal("已校验", item.State));
            }
            output.WriteLine($"hashes={hashes} median={samples.Order().ElementAt(repetitions / 2):F2} ms, samples={string.Join(",", samples.Select(ms => ms.ToString("F2")))}");
            return result;
        }
        await Measure(false);
        var verified = await Measure(true);
        var target = verified[0].FoundPath!;
        var originalTime = File.GetLastWriteTimeUtc(target);
        using (var file = File.OpenWrite(target)) file.WriteByte((byte)(data[0] ^ 1));
        File.SetLastWriteTimeUtc(target, originalTime);
        var corrupt = await Inventory.Scan(probe, manifest, true, Token);
        Assert.Equal("哈希异常", corrupt[0].State);
        await Assert.ThrowsAsync<IOException>(() =>
            downloads.Fetch("fixture", Url, target, data.Length, sha, null, Token));
        Assert.Equal(count, source.Requests);
    }

    private sealed class ModelSource(byte[] bytes) : HttpMessageHandler
    {
        public int Requests { get; private set; }
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Requests++;
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(bytes) });
        }
    }
}
