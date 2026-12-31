using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Application;
using Anima.Launcher.Core;
using Anima.Launcher.Infrastructure;
using Microsoft.Extensions.Logging.Abstractions;

namespace Anima.Launcher.UnitTests;

public sealed partial class UnconfiguredUpgradeTests : IDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-unconfigured-");
    private readonly Socket web = new(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
    private readonly Socket backend = new(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
    private readonly LauncherConfig previous;
    private readonly LauncherConfig candidate;
    private readonly RuntimeManifest runtime = new(1, "2.0.0", "", new("ComfyUI", "", "", []), "", "", "", "", "", [], [], [], [], "");
    private string State => sandbox.FullName;
    private string Versions => Path.Combine(State, "versions");

    public UnconfiguredUpgradeTests()
    {
        web.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        backend.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        previous = new LauncherConfig
        {
            DataDir = Path.Combine(State, "data"), WebPort = ((IPEndPoint)web.LocalEndPoint!).Port,
            ComfyPort = ((IPEndPoint)backend.LocalEndPoint!).Port
        };
        candidate = previous.Clone();
        candidate.AppRoot = sandbox.CreateSubdirectory("versions/current").FullName;
        var modules = Directory.CreateDirectory(Path.Combine(candidate.AppRoot, "anima_webui"));
        File.WriteAllText(Path.Combine(candidate.AppRoot, "run.py"), "raise SystemExit(111)");
        File.WriteAllText(Path.Combine(modules.FullName, "data_pair.py"), "");
        File.WriteAllText(Path.Combine(modules.FullName, "generation_environment.py"), "");
    }

    public void Dispose()
    {
        web.Dispose();
        backend.Dispose();
        sandbox.Delete(true);
    }

    private Task Switch() => new ServiceManager(State, _ => { }).SwitchWorkbenchWhenIdleAsync(
        previous, candidate, runtime, Versions, false, TestContext.Current.CancellationToken);

    private string ConfigFile => Path.Combine(State, "launcher.json");

    private sealed class NoDesktop : ISessionInteraction, ISessionTimer
    {
        public ISessionTimer CreateTimer() => this;
        public event EventHandler? Tick { add { } remove { } }
        public TimeSpan Interval { get; set; }
        public bool IsRunning { get; private set; }
        public bool IsRepeating { get; set; }
        public void Start() => IsRunning = true;
        public void Stop() => IsRunning = false;
        public bool TryEnqueue(Action action) { action(); return true; }
        public Task<bool> ConfirmChangeAsync(string title, string message, string yes, DialogKind kind) => throw new NotSupportedException();
        public Task<bool> ConfirmAsync(string title, string message, string yes, string no) => throw new NotSupportedException();
        public void ChooseFolder(object anchor, string[] paths, Action<string> open) => throw new NotSupportedException();
    }

    private async Task CheckSession(Func<LauncherSession, CancellationToken, Task> check)
    {
        var host = new SessionRuntime(State, Versions, candidate.AppRoot, "2.0.0", runtime, new(1, []),
            new(1, "anima", []), null, false, (_, _) => Task.CompletedTask, _ => { }, _ => throw new NotSupportedException(), _ => null);
        using var catalog = new LauncherCatalog(State);
        using var queue = new LauncherTaskQueue(catalog, NullLogger<LauncherTaskQueue>.Instance);
        using var session = new LauncherSession(host, new NoDesktop(), () => { }, queue, catalog);
        await check(session, TestContext.Current.CancellationToken);
    }

    [Theory]
    [InlineData("versions/1.9.0-0123456789abcdef/app-0123456789abcdef")]
    [InlineData("versions/1.9.0-0123456789abcdef/app-renamed")]
    [InlineData("versions/renamed/app-0123456789abcdef")]
    public async Task RollbackChecksInstalledTargetBeforeResolvingOrStoppingServices(string target)
    {
        var older = previous.Clone();
        older.AppRoot = sandbox.CreateSubdirectory(target).FullName;
        File.WriteAllText(Path.Combine(older.AppRoot, "run.py"), "raise SystemExit(111)");
        var backup = Path.Combine(State, "launcher.previous.json");
        JsonFile.Write(backup, older);
        JsonFile.Write(ConfigFile, candidate);
        var original = File.ReadAllBytes(ConfigFile);
        var saved = File.ReadAllBytes(backup);
        await CheckSession(async (session, token) =>
        {
            var error = await Assert.ThrowsAsync<InvalidDataException>(() => session.RollbackVersionAsync(token));
            Assert.Contains("payload.zip", error.Message);
            Assert.Equal(candidate.AppRoot, session.Config.AppRoot);
        });
        Assert.Equal(original, File.ReadAllBytes(ConfigFile));
        Assert.Equal(saved, File.ReadAllBytes(backup));
        Assert.False(Directory.Exists(candidate.DataDir));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task CandidateSessionRestoresOmittedLauncherDefaults(bool existingFile)
    {
        previous.DataDir = "";
        var backup = Path.Combine(State, "launcher.previous.json");
        if (existingFile) File.WriteAllText(backup, "retain last known snapshot");
        if (existingFile) JsonFile.Write(ConfigFile, new { previous.WebPort, previous.ComfyPort });
        await CheckSession(async (session, token) =>
        {
            await session.ApplySoftwareUpdateAsync(previous, false, token);
            Assert.Equal(candidate.AppRoot, session.Config.AppRoot);
            Assert.Equal(candidate.DataDir, session.Config.DataDir);
        });
        var saved = JsonFile.Read<LauncherConfig>(ConfigFile);
        Assert.Equal(candidate.AppRoot, saved.AppRoot);
        Assert.Equal(candidate.DataDir, saved.DataDir);
        Assert.False(Directory.Exists(candidate.DataDir));
        Assert.False(saved.SetupComplete);
        if (existingFile) Assert.Equal("retain last known snapshot", File.ReadAllText(backup));
        else Assert.False(File.Exists(backup));
        Assert.Empty(previous.AppRoot);
        Assert.Empty(previous.DataDir);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task OldParentCannotReopenAnUnreviewedEnvironmentForWrites(bool recovery)
    {
        previous.AppRoot = sandbox.CreateSubdirectory("versions/previous").FullName;
        previous.ComfyRoot = sandbox.CreateSubdirectory("environment").FullName;
        previous.DataDir = Path.Combine(previous.ComfyRoot, "data");
        previous.Python = Path.Combine(previous.ComfyRoot, "python.exe");
        previous.StartOnLaunch = true;
        JsonFile.Write(ConfigFile, previous);
        var original = File.ReadAllBytes(ConfigFile);
        await CheckSession(async (session, token) =>
        {
            Assert.True(session.Config.ReadOnlyConnection);
            var error = await Assert.ThrowsAsync<InvalidDataException>(() => recovery
                ? session.RecoverSoftwareUpdateAsync(previous, false, token)
                : session.ApplySoftwareUpdateAsync(previous, false, token));
            Assert.Contains("只读环境", error.Message);
            Assert.True(session.Config.ReadOnlyConnection);
            Assert.False(session.Config.StartOnLaunch);
        });
        Assert.Equal(original, File.ReadAllBytes(ConfigFile));
        Assert.Empty(Directory.EnumerateFileSystemEntries(previous.ComfyRoot));
        Assert.Null(previous.ExternalEnvironmentMode);
        Assert.True(previous.StartOnLaunch);
    }

    [Fact]
    public async Task ANewerReadOnlyDecisionCannotBeReplacedByARepairSnapshot()
    {
        previous.AppRoot = sandbox.CreateSubdirectory("versions/previous").FullName;
        previous.ComfyRoot = sandbox.CreateSubdirectory("environment").FullName;
        previous.ExternalEnvironmentMode = "repair";
        var current = previous.Clone();
        current.ExternalEnvironmentMode = "readOnly";
        JsonFile.Write(ConfigFile, current);
        var original = File.ReadAllBytes(ConfigFile);
        await CheckSession(async (session, token) =>
        {
            await Assert.ThrowsAsync<InvalidDataException>(() => session.RecoverSoftwareUpdateAsync(previous, false, token));
            Assert.True(session.Config.ReadOnlyConnection);
        });
        Assert.Equal(original, File.ReadAllBytes(ConfigFile));
    }

    [Theory]
    [InlineData(false, "readOnly", "data")]
    [InlineData(false, "repair", "root")]
    [InlineData(true, "readOnly", "root")]
    [InlineData(true, "repair", "data")]
    [InlineData(false, "readOnly", "late-port")]
    [InlineData(true, "readOnly", "late-port")]
    [InlineData(false, null, "pending")]
    [InlineData(true, null, "pending")]
    public async Task UpdateCannotPublishOverAnotherConnection(bool restore, string? mode, string change)
    {
        // Both workbench versions predate the pair protocol. No interpreter
        // or runtime may be needed to expose a stale settings write.
        File.Delete(Path.Combine(candidate.AppRoot, "anima_webui", "data_pair.py"));
        previous.AppRoot = sandbox.CreateSubdirectory("versions/previous").FullName;
        previous.ComfyRoot = sandbox.CreateSubdirectory("environment").FullName;
        previous.ExternalEnvironmentMode = mode;
        if (change == "pending")
        {
            previous.ComfyRoot = "";
            previous.PythonExplicit = true;
            previous.Python = Path.Combine(State, "unverified-python.exe");
        }
        var current = previous.Clone();
        if (change == "pending") current.InstallPending = true;
        if (change == "data") current.DataDir = Path.Combine(State, "other-library");
        if (change == "root") current.ComfyRoot = sandbox.CreateSubdirectory("other-environment").FullName;
        JsonFile.Write(ConfigFile, current);
        await CheckSession(async (session, token) =>
        {
            if (change == "late-port")
            {
                current.ComfyPort = previous.WebPort == 8201 ? 8202 : 8201;
                JsonFile.Write(ConfigFile, current);
            }
            var original = File.ReadAllBytes(ConfigFile);
            var failure = await Record.ExceptionAsync(() => restore
                ? session.RecoverSoftwareUpdateAsync(previous, false, token)
                : session.ApplySoftwareUpdateAsync(previous, false, token));
            Assert.Equal(original, File.ReadAllBytes(ConfigFile));
            Assert.False(File.Exists(Path.Combine(State, "launcher.previous.json")));
            Assert.IsType<InvalidDataException>(failure);
        });
    }

    [Fact]
    public async Task StoppedRecoveryOfAnEmptyNewFormatVersionAlsoDefersItsFirstSelection()
    {
        previous.AppRoot = candidate.AppRoot;
        previous.DataDir = "";
        JsonFile.Write(ConfigFile, previous);
        await CheckSession((session, token) => session.RecoverSoftwareUpdateAsync(previous, false, token));
        Assert.Equal(candidate.DataDir, JsonFile.Read<LauncherConfig>(ConfigFile).DataDir);
        Assert.False(Directory.Exists(candidate.DataDir));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AChangeDuringTheLastHealthCheckSurvivesTheSwitch(bool restore)
    {
        previous.AppRoot = sandbox.CreateSubdirectory("versions/previous").FullName;
        File.WriteAllText(Path.Combine(previous.AppRoot, "run.py"), "raise SystemExit(111)");
        foreach (var module in new[] { "data_pair.py", "generation_environment.py" })
            File.Delete(Path.Combine(candidate.AppRoot, "anima_webui", module));
        JsonFile.Write(ConfigFile, previous);
        var replacement = previous.Clone();
        replacement.DataDir = Path.Combine(State, "new-selection");
        var changed = JsonSerializer.Serialize(replacement, JsonFile.Options);
        var health = JsonSerializer.Serialize(new
        {
            app = ServiceManager.WorkbenchAppName, app_dir = restore ? previous.AppRoot : candidate.AppRoot,
            data_dir = previous.DataDir, comfy_url = previous.ComfyUrl
        });
        web.Listen();

        async Task Serve(CancellationToken ct)
        {
            while (true)
            {
                using var client = await web.AcceptAsync(ct);
                using var stream = new NetworkStream(client);
                using var reader = new StreamReader(stream);
                var request = await reader.ReadLineAsync(ct);
                if (request is null) continue; // Port probes have no HTTP request.
                while (await reader.ReadLineAsync(ct) is { Length: > 0 }) { }
                var status = request.StartsWith("GET /api/status ", StringComparison.Ordinal);
                if (status) File.WriteAllText(ConfigFile, changed);
                var body = status ? """{"online":false}""" : health;
                var response = $"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {Encoding.UTF8.GetByteCount(body)}\r\nConnection: close\r\n\r\n{body}";
                await stream.WriteAsync(Encoding.UTF8.GetBytes(response), ct);
                if (status) return;
            }
        }

        await CheckSession(async (session, token) =>
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
            timeout.CancelAfter(TimeSpan.FromSeconds(10));
            var serving = Serve(timeout.Token);
            try
            {
                var error = await Assert.ThrowsAsync<InvalidDataException>(() => restore
                    ? session.RecoverSoftwareUpdateAsync(previous, true, timeout.Token)
                    : session.ApplySoftwareUpdateAsync(previous, true, timeout.Token));
                Assert.Contains("期间", error.Message);
                Assert.Equal(previous.AppRoot, session.Config.AppRoot);
                Assert.Equal(changed, File.ReadAllText(ConfigFile));
                Assert.False(File.Exists(Path.Combine(State, "launcher.previous.json")));
            }
            finally
            {
                await timeout.CancelAsync();
                try { await serving; } catch (OperationCanceledException) when (timeout.IsCancellationRequested) { }
            }
        });
    }

    [Theory]
    [InlineData("duplicate")]
    [InlineData("truncated")]
    [InlineData("future")]
    [InlineData("missing-path")]
    public async Task WorkbenchRollbackRejectsAnAmbiguousBackupBeforeSwitching(string error)
    {
        JsonFile.Write(ConfigFile, candidate);
        var active = File.ReadAllText(ConfigFile);
        var path = Path.Combine(State, "launcher.previous.json");
        var backup = error switch
        {
            "duplicate" => active.Insert(1, "\"APPROOT\":\"another\","),
            "truncated" => "{",
            "future" => """{"schemaVersion":99}""",
            _ => """{}"""
        };
        File.WriteAllText(path, backup);
        await CheckSession(async (session, token) =>
        {
            await Assert.ThrowsAsync<InvalidDataException>(() => session.RollbackVersionAsync(token));
            Assert.Equal(candidate.AppRoot, session.Config.AppRoot);
        });
        Assert.Equal(active, File.ReadAllText(ConfigFile));
        Assert.Equal(backup, File.ReadAllText(path));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task NeverConfiguredUpgradeDoesNotRequirePythonOrCreateADataPair(bool emptyFolder)
    {
        if (emptyFolder) Directory.CreateDirectory(candidate.DataDir);
        await Switch();
        Assert.Equal(emptyFolder, Directory.Exists(candidate.DataDir));
        if (emptyFolder) Assert.Empty(Directory.EnumerateFileSystemEntries(candidate.DataDir));
        Assert.False(Directory.Exists(Path.Combine(State, "workbench-runtime")));
        Assert.False(File.Exists(Path.Combine(State, "processes.json")));
    }

    [Theory]
    [InlineData("history.sqlite3")]
    [InlineData("creative.sqlite3")]
    [InlineData("favorites-lifecycle-anima.json")]
    [InlineData("pending-journal")]
    [InlineData(".atelier.lock")]
    [InlineData(".atelier-pairs")]
    public async Task ExistingDataRequiresARealHandoverEvenWithoutConfiguration(string name)
    {
        Directory.CreateDirectory(previous.DataDir);
        var path = Path.Combine(previous.DataDir, name);
        if (name == ".atelier-pairs") Directory.CreateDirectory(path);
        else File.WriteAllText(path, "preserve");
        if (OperatingSystem.IsWindows() && name == "pending-journal") File.SetAttributes(path, FileAttributes.Hidden);
        using var writer = name == ".atelier.lock" ? File.Open(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None) : null;
        var error = await Assert.ThrowsAsync<IOException>(Switch);
        Assert.Contains("已有资料", error.Message);
        Assert.Equal(path, Assert.Single(Directory.GetFileSystemEntries(previous.DataDir)));
        if (name == ".atelier-pairs") Assert.Empty(Directory.EnumerateFileSystemEntries(path));
        else if (writer is null) Assert.Equal("preserve", File.ReadAllText(path));
        else Assert.Equal(8, writer.Length);
    }

    [Fact]
    public async Task AFileInPlaceOfDataIsNotAnAbsentDirectory()
    {
        File.WriteAllText(previous.DataDir, "keep this file");
        await Assert.ThrowsAsync<InvalidDataException>(Switch);
        Assert.Equal("keep this file", File.ReadAllText(previous.DataDir));
    }

    [Fact]
    public async Task NewOccupantOfThePortStillBlocksAnEmptyUpgrade()
    {
        web.Listen();
        var error = await Assert.ThrowsAsync<IdleShutdownException>(Switch);
        Assert.Equal(IdleShutdownResult.IdentityMismatch, error.Result);
        Assert.True(web.IsBound);
        Assert.False(Directory.Exists(previous.DataDir));
    }

    [Theory]
    [InlineData("incomplete-install")]
    [InlineData("setup-complete")]
    [InlineData("different-data")]
    [InlineData("explicit-python")]
    [InlineData("different-port")]
    public async Task AConfiguredOrMismatchedSnapshotCannotSkipCheckingTheRuntime(string state)
    {
        if (state == "incomplete-install") previous.InstallPending = true;
        if (state == "setup-complete") previous.SetupComplete = true;
        if (state == "different-data") previous.DataDir = Path.Combine(State, "previous");
        if (state == "explicit-python") previous.PythonExplicit = true;
        using var other = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        if (state == "different-port")
        {
            other.Bind(new IPEndPoint(IPAddress.Loopback, 0));
            candidate.WebPort = ((IPEndPoint)other.LocalEndPoint!).Port;
        }
        await Assert.ThrowsAsync<IOException>(Switch);
        Assert.False(Directory.Exists(previous.DataDir));
        Assert.False(Directory.Exists(candidate.DataDir));
    }
}
