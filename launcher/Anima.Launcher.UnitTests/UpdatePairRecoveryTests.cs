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

    [Fact]
    public async Task ExitedCandidateKeepsItsFailureButCannotConfirmSuccess()
    {
        var coordinator = new LauncherUpdateCoordinator(updates);
        using var child = Process.Start(new ProcessStartInfo("dotnet", "--version")
        {
            WorkingDirectory = state.FullName, UseShellExecute = false, CreateNoWindow = true
        }) ?? throw new IOException("Could not start the short-lived test process.");
        await child.WaitForExitAsync(TestContext.Current.CancellationToken);
        var path = updates.Store.ReceiptPath(transaction.Id);
        var failure = new UpdateReady(transaction.Token, false, "missing workbench runtime", "", child.Id);
        Task<UpdateReady> Read() => coordinator.WaitReady(transaction, child, TimeSpan.FromSeconds(1));

        JsonFile.Write(path, failure);
        Assert.Equal(failure, await Read());
        JsonFile.Write(path, failure with { Success = true, Error = null });
        await Assert.ThrowsAsync<IOException>(Read);
        JsonFile.Write(path, failure with { Pid = -1 });
        await Assert.ThrowsAsync<InvalidDataException>(Read);
        JsonFile.Write(path, failure with { Token = "different" });
        await Assert.ThrowsAsync<InvalidDataException>(Read);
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
    [InlineData("readOnly", "data")]
    [InlineData("repair", "root")]
    [InlineData("readOnly", "comfy-port")]
    [InlineData("repair", "web-port")]
    [InlineData("readOnly", "python")]
    [InlineData("repair", "duplicate")]
    public async Task PrepareRefusesSeparateMemoryAndDiskConnections(string mode, string change)
    {
        var current = Candidate();
        current.ExternalEnvironmentMode = mode;
        var saved = current.Clone();
        switch (change)
        {
            case "data": saved.DataDir = state.CreateSubdirectory("different").FullName; break;
            case "root": saved.ComfyRoot = state.CreateSubdirectory("other").FullName; break;
            case "comfy-port": saved.ComfyPort = saved.WebPort == 8191 ? 8192 : 8191; break;
            case "web-port": saved.WebPort = saved.WebPort == 8191 ? 8192 : 8191; break;
            case "python": saved.Python = Path.Combine(saved.ComfyRoot, "another.exe"); break;
        }
        JsonFile.Write(LauncherFile, saved);
        if (change == "duplicate")
            File.WriteAllText(LauncherFile, File.ReadAllText(LauncherFile).Insert(1, "\"DaTaDiR\":\"ambiguous\","));
        var original = File.ReadAllBytes(LauncherFile);
        var next = await InstalledCandidate();
        var failure = await Record.ExceptionAsync(() => updates.PrepareAsync(next, current, false, TestContext.Current.CancellationToken));
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.IsType<InvalidDataException>(failure);
    }

    [Fact]
    public async Task PrepareAcceptsEquivalentLegacyDefaultsAndUnrelatedPresentationChanges()
    {
        var current = Candidate();
        var saved = current.Clone();
        saved.ExternalEnvironmentMode = null; // legacy default becomes read-only
        saved.Theme = "dark";
        saved.DataDir = Path.Combine(current.DataDir, ".");
        saved.PinnedAppRoot = saved.AppRoot;
        JsonFile.Write(LauncherFile, saved);
        var original = File.ReadAllText(LauncherFile);
        var next = await InstalledCandidate();
        var plan = await updates.PrepareAsync(next, current, false, TestContext.Current.CancellationToken);
        Assert.Equal(plan.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, plan.PreviousConfigText);
        Assert.True(plan.PreviousConfig.ReadOnlyConnection);
        Assert.Equal(original, File.ReadAllText(LauncherFile));
    }

    private async Task<InstalledLauncher> InstalledCandidate()
    {
        File.WriteAllText(transaction.Previous.Executable, "local test package");
        var old = await updates.IdentifyAsync(transaction.Previous.Executable, "1.9.0", TestContext.Current.CancellationToken);
        var next = old with { Version = "2.0.0", Executable = updates.Store.CandidatePath("2.0.0", old.Sha256) };
        Directory.CreateDirectory(Path.GetDirectoryName(next.Executable)!);
        File.Copy(old.Executable, next.Executable);
        updates.Store.Save(new() { Active = old });
        return next;
    }

    [Theory]
    [InlineData("install", false)]
    [InlineData("install", true)]
    [InlineData("setup", false)]
    [InlineData("setup", true)]
    public async Task AChangedInstallationStateCannotReuseTheOtherSnapshotsInterpreter(string field, bool before)
    {
        var current = transaction.PreviousConfig;
        current.PythonExplicit = true;
        current.Python = Path.Combine(state.FullName, "unverified-python.exe");
        current.InstallPending = field == "install" && before;
        current.SetupComplete = field == "setup" && before;
        var saved = current.Clone();
        if (field == "install") saved.InstallPending = !before;
        else saved.SetupComplete = !before;
        JsonFile.Write(LauncherFile, saved);
        var original = File.ReadAllBytes(LauncherFile);
        var next = await InstalledCandidate();
        var token = TestContext.Current.CancellationToken;
        await Assert.ThrowsAsync<InvalidDataException>(() => updates.PrepareAsync(next, current, false, token));
        Assert.Null(updates.Store.Load().PendingTransactionId);
        Assert.Equal(original, File.ReadAllBytes(LauncherFile));

        // The same flags on both sides are valid evidence. A later runtime
        // check still decides whether the selected interpreter can run.
        var prepared = await updates.PrepareAsync(next, saved, false, token);
        Assert.Equal(saved.InstallPending, prepared.PreviousConfig.InstallPending);
        Assert.Equal(saved.SetupComplete, prepared.PreviousConfig.SetupComplete);
    }

    [Theory]
    [InlineData("previousConfig")]
    [InlineData("nested")]
    [InlineData("state")]
    public void UpdatePlanRejectsAmbiguousMembers(string field)
    {
        var path = field == "state" ? updates.Store.StatePath : updates.Store.TransactionPath(transaction.Id);
        var raw = File.ReadAllText(path);
        raw = field switch
        {
            "previousConfig" => raw.Insert(1, "\"PREVIOUSCONFIG\":{},"),
            "nested" => raw.Replace("\"previousConfig\": {", "\"previousConfig\": {\"ComfyPort\":9100,"),
            _ => raw.Insert(1, "\"AcTiVe\":null,")
        };
        Assert.NotEqual(File.ReadAllText(path), raw);
        File.WriteAllText(path, raw);
        if (field == "state") Assert.Throws<JsonException>(() => updates.Store.Load());
        else Assert.Throws<JsonException>(() => updates.Store.ReadTransaction(transaction.Id));
        Assert.Equal(raw, File.ReadAllText(path));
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
    public void SavingLauncherSettingsKeepsUnrecognizedTemporaryFiles()
    {
        var path = LauncherFile + ".tmp";
        File.WriteAllText(path, "unrelated diagnostic");
        JsonFile.WriteLauncherConfiguration(LauncherFile, transaction.PreviousConfig);
        Assert.Equal(transaction.PreviousConfigText, File.ReadAllText(LauncherFile));
        Assert.True(File.Exists(path));
        Assert.Equal("unrelated diagnostic", File.ReadAllText(path));
    }

    [Fact]
    public async Task UpdateRecoveryKeepsUnrecognizedTemporaryFiles()
    {
        var current = Candidate();
        current.DataDir = "";
        JsonFile.Write(LauncherFile, current);
        var path = LauncherFile + ".update-restore.tmp";
        File.WriteAllText(path, "unrelated recovery note");
        updates.Store.Save(new() { PendingTransactionId = transaction.Id });
        Assert.Equal(1, await Resume());
        Assert.Equal(transaction.PreviousConfigText, File.ReadAllText(LauncherFile));
        Assert.Equal(transaction.Previous, updates.Store.Load().Active);
        Assert.True(File.Exists(path));
        Assert.Equal("unrelated recovery note", File.ReadAllText(path));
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

    [Theory]
    [InlineData("active")]
    [InlineData("file")]
    [InlineData("saved")]
    [InlineData("removed")]
    public void CandidateRegistrationRejectsReplacementBeforeSessionConstruction(string change)
    {
        var current = Candidate();
        transaction.CandidateProcess = transaction.Coordinator = transaction.Parent;
        if (change == "active")
            updates.Store.Save(new() { Active = transaction.Previous with { Version = "1.1.0" }, PendingTransactionId = transaction.Id });
        if (change == "file") current.DataDir = Path.Combine(state.FullName, "new-selection");
        if (change == "saved") transaction.PreviousConfigText = """{"dataDir":"another"}""";
        if (change != "removed") JsonFile.Write(LauncherFile, current);
        updates.Store.WriteTransaction(transaction);

        Assert.Throws<InvalidDataException>(() => updates.Store.RegisteredCandidate(transaction.Id, transaction.Token));
        Assert.Equal(transaction.Id, updates.Store.Load().PendingTransactionId);
        Assert.Equal(change != "removed", File.Exists(LauncherFile));
    }

    public void Dispose()
    {
        updates.Dispose();
        state.Delete(true);
    }
}
