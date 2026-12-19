using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class LegacyJournalHandoverTests : IDisposable
{
    private readonly DirectoryInfo fixture = Directory.CreateTempSubdirectory("rollback-");
    private readonly LauncherConfig target;
    private readonly ServiceManager services;
    private string Journal => Path.Combine(target.DataDir, "favorites-lifecycle-anima.json");
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    private static RuntimeManifest Manifest()
    {
        var root = File.ReadAllLines(Path.Combine(AppContext.BaseDirectory, "launcher-fixture.txt"))[1];
        return JsonFile.Read<RuntimeManifest>(Path.Combine(root, "launcher", "manifests", "launcher-manifest.json"));
    }

    public LegacyJournalHandoverTests()
    {
        target = new() { AppRoot = fixture.CreateSubdirectory("old").FullName, DataDir = fixture.CreateSubdirectory("data").FullName };
        File.WriteAllText(Path.Combine(target.AppRoot, "run.py"), "raise SystemExit(1)");
        services = new ServiceManager(fixture.CreateSubdirectory("state").FullName, _ => { });
    }

    [Fact]
    public async Task LegacyToLegacyWithoutPairChecksJournalBeforePublishingSelection()
    {
        var previous = target.Clone();
        previous.AppRoot = fixture.CreateSubdirectory("previous").FullName;
        const string text = """{"version":1,"profile":"anima","favorites":{"pose":[]}}""";
        File.WriteAllText(Journal, text);
        var error = await Assert.ThrowsAsync<InvalidDataException>(
            () => services.SelectWorkbenchDataAsync(previous, target, Manifest(), Token));
        Assert.Contains("旧收藏", error.Message);
        Assert.Contains("原环境", error.Message);
        Assert.Equal(text, File.ReadAllText(Journal));
    }

    [Theory]
    [InlineData("""{"version":1,"profile":"anima","environment_id":"previous","favorites":{}}""")]
    [InlineData("""{"version":1,"favorites":[]}""")]
    [InlineData("""{"version":1,"version":1}""")]
    [InlineData("""{"version":1.0}""")]
    [InlineData("""{"version":true}""")]
    [InlineData("""{"version":2}""")]
    [InlineData("""{"version":1""")]
    [InlineData("\uFEFF{\"version\":1}")]
    [InlineData("oversized")]
    public void NoLegacyArgumentsForUntrustedRecovery(string text)
    {
        if (text == "oversized") text = """{"version":1}""" + new string(' ', 16384);
        File.WriteAllText(Journal, text);
        var error = Assert.Throws<InvalidDataException>(
            () => ServiceManager.WebUiArguments(target, null, new Dictionary<string, string>()));
        Assert.Contains("旧收藏", error.Message);
        Assert.Equal(System.Text.Encoding.UTF8.GetBytes(text), File.ReadAllBytes(Journal));
    }

    [Fact]
    public void BareHeaderAndNewVersionIsolationRemainUsable()
    {
        File.WriteAllText(Journal, """{"version":1}""");
        Assert.Contains(target.DataDir, ServiceManager.WebUiArguments(target, null, new Dictionary<string, string>()));
        File.WriteAllText(Journal, """{"version":1,"profile":"anima","favorites":{"pose":[]}}""");
        var modern = fixture.CreateSubdirectory("modern");
        File.WriteAllText(Path.Combine(modern.CreateSubdirectory("anima_webui").FullName, "data_pair.py"), "");
        target.AppRoot = modern.FullName;
        Assert.Contains(target.DataDir, ServiceManager.WebUiArguments(target, null, new Dictionary<string, string>()));
    }

    [Theory]
    [InlineData("start")]
    [InlineData("update")]
    [InlineData("reuse")]
    public async Task NoProbeOrReuseOfAnEarlyWorkbenchWithAnUnresolvedKreaJournal(string method)
    {
        using var web = new TcpListener(IPAddress.Loopback, 0);
        using var backend = new TcpListener(IPAddress.Loopback, 0);
        web.Start();
        backend.Start();
        target.WebPort = ((IPEndPoint)web.LocalEndpoint).Port;
        target.ComfyPort = ((IPEndPoint)backend.LocalEndpoint).Port;
        target.ComfyRoot = fixture.CreateSubdirectory("renderer").FullName;
        File.WriteAllText(Path.Combine(target.DataDir, "favorites-lifecycle-krea2.json"),
            """{"version":1,"profile":"krea2","favorites":{"prompt":[]}}""");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(Token);
        deadline.CancelAfter(TimeSpan.FromSeconds(2));
        var error = await Assert.ThrowsAsync<InvalidDataException>(() => method switch
        {
            "start" => services.StartWebUI(target, Manifest(), deadline.Token),
            "update" => services.StartWebUIForSoftwareUpdateAsync(target, Manifest(), deadline.Token),
            _ => services.SwitchWorkbenchWhenIdleAsync(target.Clone(), target, Manifest(), fixture.FullName, true, deadline.Token)
        });
        Assert.Contains("旧收藏", error.Message);
        Assert.False(web.Pending());
        Assert.False(backend.Pending());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RecoveryMustNotPublishAnOldPackageThatWouldReplayFavorites(bool changedSelection)
    {
        var state = fixture.CreateSubdirectory("package").FullName;
        var previous = Path.Combine(state, "previous.exe");
        using var updates = new LauncherUpdates(state, previous, "1.0.0");
        using var owner = Process.GetCurrentProcess();
        var candidateHash = new string('c', 64);
        var selected = target.Clone();
        if (changedSelection) selected.DataDir = fixture.CreateSubdirectory("another").FullName;
        var transaction = new UpdateTransaction
        {
            Id = Guid.NewGuid().ToString("N"), Token = new string('d', 64),
            Previous = new("1.0.0", previous, 1, new string('a', 64)),
            Candidate = new("1.0.1", updates.Store.CandidatePath("1.0.1", candidateHash), 1, candidateHash),
            PreviousConfig = selected, PreviousConfigText = JsonSerializer.Serialize(target, JsonFile.Options),
            // Keep the parent alive. Even a broken coordinator cannot launch an old process.
            Parent = LauncherUpdateStore.Identity(owner)
        };
        updates.Store.WriteTransaction(transaction);
        updates.Store.Save(new LauncherUpdateState { Active = transaction.Previous, PendingTransactionId = transaction.Id });
        File.WriteAllText(Journal, """{"version":1,"profile":"anima","favorites":{"pose":[]}}""");
        var result = await Task.Run(() => new LauncherUpdateCoordinator(updates)
            .Run(transaction.Id, transaction.Token, recoverOnly: true), Token);
        Assert.Equal(1, result);
        var recovery = updates.Store.ReadTransaction(transaction.Id);
        Assert.Equal("recovery-required", recovery.Phase);
        Assert.Contains("旧收藏", recovery.Error);
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.False(File.Exists(Path.Combine(state, "launcher.json")));
    }

    [DllImport("kernel32.dll", EntryPoint = "CreateHardLinkW", CharSet = CharSet.Unicode, ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Link(string name, string existing, IntPtr unused);

    [Fact]
    public void LinkedHeaderCannotBeAssumedInert()
    {
        if (!OperatingSystem.IsWindows()) return;
        var existing = Path.Combine(fixture.FullName, "other");
        File.WriteAllText(existing, """{"version":1}""");
        Assert.True(Link(Journal, existing, IntPtr.Zero));
        Assert.Throws<InvalidDataException>(
            () => ServiceManager.WebUiArguments(target, null, new Dictionary<string, string>()));
    }

    public void Dispose() => fixture.Delete(true);
}
