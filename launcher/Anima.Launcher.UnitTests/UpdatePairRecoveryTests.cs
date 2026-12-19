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

    private LauncherConfig Candidate()
    {
        transaction.ProtocolVersion = 2;
        transaction.Phase = "candidate";
        var old = transaction.PreviousConfig;
        old.ComfyRoot = state.CreateSubdirectory("renderer").FullName;
        old.Python = Path.Combine(old.ComfyRoot, "python.exe");
        old.SetupComplete = true;
        old.ExternalEnvironmentMode = "readOnly";
        transaction.PreviousConfigText = JsonSerializer.Serialize(old, JsonFile.Options);
        updates.Store.WriteTransaction(transaction);
        var current = old.Clone();
        current.AppRoot = state.CreateSubdirectory("versions/new").FullName;
        return current;
    }

    [Theory]
    [InlineData("root")]
    [InlineData("python")]
    [InlineData("port")]
    [InlineData("access")]
    [InlineData("saved-environment")]
    [InlineData("saved-schema")]
    [InlineData("current-schema")]
    [InlineData("saved-duplicate")]
    [InlineData("current-truncated")]
    public async Task RecoveryPreservesAChangedEnvironmentOrUnknownConfiguration(string change)
    {
        var current = Candidate();
        switch (change)
        {
            case "root": current.ComfyRoot = state.CreateSubdirectory("other").FullName; break;
            case "python": current.Python = Path.Combine(current.ComfyRoot, "other.exe"); break;
            case "port": current.ComfyPort++; break;
            case "access": current.ExternalEnvironmentMode = "repair"; break;
            case "saved-environment":
                var saved = transaction.PreviousConfig.Clone();
                saved.ComfyPort++;
                transaction.PreviousConfigText = JsonSerializer.Serialize(saved, JsonFile.Options);
                break;
            case "saved-schema": transaction.PreviousConfigText = """{"schemaVersion":99}"""; break;
            case "current-schema": current.SchemaVersion = 99; break;
            case "saved-duplicate": transaction.PreviousConfigText = transaction.PreviousConfigText!.Insert(1, "\"schemaVersion\":99,"); break;
        }
        updates.Store.WriteTransaction(transaction);
        JsonFile.Write(LauncherFile, current);
        if (change == "current-truncated") File.WriteAllText(LauncherFile, "{");
        var original = File.ReadAllBytes(LauncherFile);
        Assert.Equal(1, await Resume());
        var restored = updates.Store.ReadTransaction(transaction.Id);
        Assert.Equal("recovery-required", restored.Phase);
        Assert.Equal(2, restored.ProtocolVersion);
        Assert.Contains(change switch
        {
            "saved-schema" or "current-schema" => "配置版本",
            "saved-duplicate" or "current-truncated" => "配置不完整",
            _ => "环境"
        }, restored.Error);
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));
    }

    [Theory]
    [InlineData("previous-version")]
    [InlineData("previous-hash")]
    [InlineData("candidate-path")]
    [InlineData("candidate-size")]
    public async Task ATransactionIdCannotReplaceAnotherActivePackage(string change)
    {
        var current = Candidate();
        transaction.Error = "candidate stopped";
        updates.Store.WriteTransaction(transaction);
        var other = change switch
        {
            "previous-version" => transaction.Previous with { Version = "0.9.0" },
            "previous-hash" => transaction.Previous with { Sha256 = new string('d', 64) },
            "candidate-path" => transaction.Candidate with { Executable = transaction.Previous.Executable },
            _ => transaction.Candidate with { Size = 7 }
        };
        updates.Store.Save(new() { Active = other, PendingTransactionId = transaction.Id });
        JsonFile.Write(LauncherFile, current);
        var original = File.ReadAllBytes(LauncherFile);
        Assert.Equal(1, await Resume());
        Assert.Equal(other, updates.Store.Load().Active);
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));
        var blocked = updates.Store.ReadTransaction(transaction.Id);
        Assert.Equal("recovery-required", blocked.Phase);
        Assert.Contains("活动启动器", blocked.Error);
        Assert.Contains("candidate stopped", blocked.Error);
        Assert.Equal(transaction.PreviousConfigText, blocked.PreviousConfigText);
        Assert.Equal(2, blocked.ProtocolVersion);
        if (change == "previous-version")
        {
            Assert.Equal(1, await Resume());
            Assert.Equal(blocked.Error, updates.Store.ReadTransaction(transaction.Id).Error);
            updates.Store.Mutate(state => state.Active = transaction.Previous);
            Assert.Equal(1, await Resume());
            Assert.Null(updates.Store.Load().PendingTransactionId);
            Assert.Equal(transaction.PreviousConfigText, File.ReadAllText(LauncherFile));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task UnconfiguredDesktopCanRecoverWithOrWithoutAPublishedCandidate(bool published)
    {
        transaction.ProtocolVersion = 2;
        transaction.PreviousConfig = new LauncherConfig { WebPort = transaction.PreviousConfig.WebPort };
        transaction.PreviousConfigText = null;
        updates.Store.WriteTransaction(transaction);
        updates.Store.Save(new() { PendingTransactionId = transaction.Id });
        if (published)
        {
            var candidate = transaction.PreviousConfig.Clone();
            candidate.AppRoot = state.CreateSubdirectory("versions/new").FullName;
            candidate.DataDir = Path.Combine(state.FullName, "data");
            JsonFile.Write(LauncherFile, candidate);
        }
        Assert.Equal(1, await Resume());
        Assert.Equal(transaction.Previous, updates.Store.Load().Active);
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.Equal(1, updates.Store.ReadTransaction(transaction.Id).ProtocolVersion);
        Assert.False(File.Exists(LauncherFile));
    }

    [Fact]
    public async Task FirstUpdateAndACommittedCandidateCanStillFinish()
    {
        var current = Candidate();
        current.ComfyRoot = Path.Combine(current.ComfyRoot, ".");
        current.Python = current.Python.ToUpperInvariant();
        current.DataDir = "";
        JsonFile.Write(LauncherFile, current);
        updates.Store.Save(new() { PendingTransactionId = transaction.Id });
        Assert.Equal(1, await Resume());
        Assert.Equal(transaction.Previous, updates.Store.Load().Active);
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.Equal(transaction.PreviousConfigText, File.ReadAllText(LauncherFile));

        JsonFile.Write(LauncherFile, current);
        var original = File.ReadAllBytes(LauncherFile);
        updates.Store.Save(new() { Active = transaction.Candidate, PendingTransactionId = transaction.Id });
        Assert.Equal(0, await Resume());
        Assert.Equal("committed", updates.Store.ReadTransaction(transaction.Id).Phase);
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));
    }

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
        var original = File.ReadAllBytes(updates.Store.TransactionPath(transaction.Id));
        await Resume();
        Assert.Equal(other, updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(updates.Store.TransactionPath(transaction.Id)));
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
