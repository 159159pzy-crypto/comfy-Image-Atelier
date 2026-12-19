using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class UpdatePairRecoveryTests : IDisposable
{
    private readonly DirectoryInfo state = Directory.CreateTempSubdirectory("update-pair-");
    private readonly LauncherUpdates updates;
    private readonly UpdateTransaction transaction;
    private string LauncherFile => Path.Combine(state.FullName, "launcher.json");
    private string Pointer => Path.Combine(transaction.PreviousConfig.DataDir, ".atelier-pairs", "pair.json");

    public UpdatePairRecoveryTests()
    {
        var previous = Path.Combine(state.FullName, "old.exe");
        updates = new LauncherUpdates(state.FullName, previous, "1.0.0");
        using var owner = Process.GetCurrentProcess();
        using var free = new TcpListener(IPAddress.Loopback, 0);
        free.Start();
        var config = new LauncherConfig
        {
            AppRoot = state.CreateSubdirectory("versions/old").FullName,
            DataDir = state.CreateSubdirectory("data").FullName, WebPort = ((IPEndPoint)free.LocalEndpoint).Port
        };
        File.WriteAllText(Path.Combine(config.AppRoot, "run.py"), "raise SystemExit(1)");
        var hash = new string('a', 64);
        transaction = new()
        {
            Id = Guid.NewGuid().ToString("N"), Token = new string('b', 64),
            Candidate = new("2.0.0", updates.Store.CandidatePath("2.0.0", hash), 1, hash),
            Previous = new("1.0.0", previous, 1, new string('c', 64)),
            PreviousConfig = config, PreviousConfigText = JsonSerializer.Serialize(config, JsonFile.Options),
            // Keep the mock parent alive so no fixture can spawn a previous EXE.
            Parent = LauncherUpdateStore.Identity(owner)
        };
        updates.Store.Save(new() { Active = transaction.Previous, PendingTransactionId = transaction.Id });
        updates.Store.WriteTransaction(transaction);
    }

    private Task<int> Resume() => Task.Run(() => new LauncherUpdateCoordinator(updates)
        .Run(transaction.Id, transaction.Token, recoverOnly: true), TestContext.Current.CancellationToken);

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task RecoveryCannotRestoreLegacyUntilTheCommittedPairMatches(bool savedNewConfig, bool firstRun)
    {
        if (firstRun)
        {
            transaction.PreviousConfigText = null;
            transaction.PreviousConfig.AppRoot = "";
            updates.Store.WriteTransaction(transaction);
        }
        var config = transaction.PreviousConfig.Clone();
        if (savedNewConfig) config.AppRoot = state.CreateSubdirectory("versions/new").FullName;
        JsonFile.Write(LauncherFile, config);
        var original = File.ReadAllBytes(LauncherFile);
        Directory.CreateDirectory(Path.GetDirectoryName(Pointer)!);
        const string marker = """{"format":1,"active":"current"}""";
        File.WriteAllText(Pointer, marker);

        Assert.Equal(1, await Resume());
        Assert.Equal("recovery-required", updates.Store.ReadTransaction(transaction.Id).Phase);
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));
        Assert.Equal(marker, File.ReadAllText(Pointer));
    }

    [Fact]
    public async Task PendingDangerousHandoverStaysIncompatibleUntilItCanSafelyRetry()
    {
        transaction.ProtocolVersion = 2;
        updates.Store.WriteTransaction(transaction);
        var journal = Path.Combine(transaction.PreviousConfig.DataDir, "favorites-lifecycle-anima.json");
        File.WriteAllText(journal, """{"version":1,"favorites":{"pose":[]}}""");
        Assert.Equal(1, await Resume());
        var blocked = updates.Store.ReadTransaction(transaction.Id);
        Assert.Equal("recovery-required", blocked.Phase);
        Assert.Equal(2, blocked.ProtocolVersion);
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.False(File.Exists(LauncherFile));

        // In the fixture only, emulate restoring a clean complete legacy backup.
        File.Delete(journal);
        Assert.Equal(1, await Resume());
        var restored = updates.Store.ReadTransaction(transaction.Id);
        Assert.Equal(1, restored.ProtocolVersion);
        Assert.Equal("failed", restored.Phase);
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.Equal(transaction.PreviousConfigText, File.ReadAllText(LauncherFile));
    }

    [Theory]
    [InlineData(0)]
    [InlineData(3)]
    public void UnknownTransactionProtocolIsStillRejected(int version)
    {
        transaction.ProtocolVersion = version;
        updates.Store.WriteTransaction(transaction);
        Assert.Throws<InvalidDataException>(() => updates.Store.ReadTransaction(transaction.Id));
    }

    [Fact]
    public async Task ReplayingACommittedTransactionCannotReleaseAnotherPendingUpdate()
    {
        var other = Guid.NewGuid().ToString("N");
        updates.Store.Save(new() { Active = transaction.Candidate, PendingTransactionId = other });
        await Resume();
        Assert.Equal(other, updates.Store.Load().PendingTransactionId);
    }

    [Fact]
    public async Task AFileAtTheManagedDirectoryIsNotAnUnpairedLegacyLibrary()
    {
        File.WriteAllText(Path.GetDirectoryName(Pointer)!, "bad directory");
        Assert.Equal(1, await Resume());
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.False(File.Exists(LauncherFile));
    }

    [Fact]
    public async Task MissingPreviousExecutableLeavesTheCandidateConfigAndRetryIntact()
    {
        transaction.ProtocolVersion = 2;
        transaction.Parent = null;
        updates.Store.WriteTransaction(transaction);
        Assert.False(File.Exists(transaction.Previous.Executable));
        Assert.Equal(1, await Resume());
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(2, updates.Store.ReadTransaction(transaction.Id).ProtocolVersion);
        Assert.False(File.Exists(LauncherFile));
    }

    [Fact]
    public void AReplayDoesNotAuthorizeAChildToTouchTheSelectedData()
    {
        transaction.ProtocolVersion = 2;
        transaction.Phase = "candidate";
        transaction.Coordinator = transaction.Parent;
        transaction.CandidateProcess = transaction.Parent! with { StartTimeUtcTicks = 1 };
        updates.Store.WriteTransaction(transaction);
        Assert.Throws<InvalidDataException>(() => updates.Store.RegisteredCandidate(transaction.Id, transaction.Token));
    }

    public void Dispose()
    {
        updates.Dispose();
        state.Delete(true);
    }
}
