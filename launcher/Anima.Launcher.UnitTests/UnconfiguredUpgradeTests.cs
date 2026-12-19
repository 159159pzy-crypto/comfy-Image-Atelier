using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Application;
using Anima.Launcher.Core;
using Anima.Launcher.Infrastructure;
using Microsoft.Extensions.Logging.Abstractions;

namespace Anima.Launcher.UnitTests;

public sealed class UnconfiguredUpgradeTests : IDisposable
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
