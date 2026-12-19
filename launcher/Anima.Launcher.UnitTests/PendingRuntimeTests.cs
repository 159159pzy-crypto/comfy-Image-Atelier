using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class PendingRuntimeTests : IDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-pending-");
    private readonly RuntimeManifest runtime = new(1, "2.0.0", "", new("ComfyUI", "", "", []), "", "", "", "", "", [], [], [], [], "");

    public void Dispose() => sandbox.Delete(true);

    [Fact]
    public async Task UpdateRejectsTheDraftBeforeContactingTheRunningWorkbench()
    {
        using var port = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        port.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        port.Listen();
        var versions = sandbox.CreateSubdirectory("versions");
        var app = versions.CreateSubdirectory("new");
        File.WriteAllText(Path.Combine(app.FullName, "run.py"), "");
        var previous = new LauncherConfig
        {
            ComfyRoot = sandbox.CreateSubdirectory("unfinished").FullName,
            DataDir = Path.Combine(sandbox.FullName, "data"), InstallPending = true,
            WebPort = ((IPEndPoint)port.LocalEndPoint!).Port
        };
        var target = previous.Clone();
        target.AppRoot = app.FullName;
        var error = await Assert.ThrowsAsync<IOException>(() => new ServiceManager(sandbox.FullName, _ => { })
            .SwitchWorkbenchWhenIdleAsync(previous, target, runtime, versions.FullName,
                workbenchWasRunning: true, TestContext.Current.CancellationToken));
        Assert.Contains("安装尚未完成", error.Message);
        Assert.False(port.Poll(0, SelectMode.SelectRead));
        Assert.False(Directory.Exists(target.DataDir));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task PendingExternalPythonCannotSelectDataOrStartTheWorkbench(bool localOnly)
    {
        var app = sandbox.CreateSubdirectory("versions/new");
        var environment = sandbox.CreateSubdirectory("unfinished");
        using var port = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        port.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        var data = Path.Combine(sandbox.FullName, "data");
        var marker = Path.Combine(app.FullName, "selection-ran");
        File.WriteAllText(Path.Combine(app.CreateSubdirectory("anima_webui").FullName, "data_pair.py"), "");
        File.WriteAllText(Path.Combine(app.FullName, "anima_webui", "generation_environment.py"), "");
        File.WriteAllText(Path.Combine(app.FullName, "pyproject.toml"), "[project]\ndependencies = []\n");
        File.WriteAllText(Path.Combine(app.FullName, "run.py"),
            "from pathlib import Path\nPath(__file__).with_name('selection-ran').touch()\nraise SystemExit(17)\n");
        var snapshot = new LauncherConfig
        {
            AppRoot = app.FullName, ComfyRoot = environment.FullName, DataDir = data,
            Python = Commands.Find("python.exe") ?? throw new IOException("Missing Python"),
            WebPort = ((IPEndPoint)port.LocalEndPoint!).Port,
            InstallPending = true, PythonExplicit = true, StartOnLaunch = true
        };
        var candidate = RuntimePolicies.NormalizeUpdateConfig(snapshot, sandbox.FullName);
        var services = new ServiceManager(sandbox.FullName, _ => { });
        var ct = TestContext.Current.CancellationToken;
        var error = await Record.ExceptionAsync(() => localOnly
            ? services.StartLocalWorkbenchAsync(candidate, runtime, ct)
            : services.SelectWorkbenchDataAsync(snapshot, candidate, runtime, ct, stoppedForUpdate: true));

        Assert.False(File.Exists(marker), "The unfinished environment executed run.py.");
        Assert.Contains("安装尚未完成", Assert.IsType<IOException>(error).Message);
        Assert.True(candidate.InstallPending);
        Assert.Null(candidate.ExternalEnvironmentMode);
        Assert.True(candidate.StartOnLaunch);
        Assert.Equal(snapshot.Python, candidate.Python);
        Assert.Empty(environment.GetFileSystemInfos());
        Assert.False(Directory.Exists(data));
    }
}
