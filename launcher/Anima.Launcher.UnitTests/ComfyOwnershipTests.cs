using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

/// <summary>Real loopback listeners and Windows process identities, no external installations.</summary>
public sealed class ComfyOwnershipTests : IAsyncDisposable
{
    private readonly DirectoryInfo state = Directory.CreateTempSubdirectory("service-");
    private readonly List<Process> children = [];
    private readonly List<Process> listeners = [];
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    private static string Python => Commands.Find("python.exe") ?? throw new IOException("Missing Python");

    private async Task<LauncherConfig> CreateBackendAsync(string name, bool venv = false)
    {
        var root = state.CreateSubdirectory(name).FullName;
        var python = Python;
        if (venv)
        {
            await Commands.Run(python, ["-I", "-B", "-m", "venv", "--without-pip", "env"], root, null, Token);
            python = Path.Combine(root, "env", "Scripts", "python.exe");
        }
        var script = Path.Combine(root, "main.py");
        await File.WriteAllTextAsync(script, """
            import http.server, json, os, pathlib, socket, sys
            class Server(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_GET(self):
                    argv = [sys.argv[0], '--port', str(self.server.server_port)]
                    body = json.dumps({'system': {'argv': argv}}).encode()
                    if self.path == '/object_info':
                        gate = pathlib.Path(__file__).with_name('gate')
                        if gate.exists():
                            with socket.create_connection(('127.0.0.1', int(gate.read_text())), timeout=20) as peer:
                                peer.recv(1)
                        body = pathlib.Path(__file__).with_name('nodes.json').read_bytes()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            port = int(sys.argv[sys.argv.index('--port') + 1]) if '--port' in sys.argv else 0
            with http.server.HTTPServer(('127.0.0.1', port), Server) as server:
                print(server.server_port, os.getpid(), flush=True)
                server.serve_forever()
            """, Token);
        return new() { ComfyRoot = root, Python = python, AppRoot = state.FullName };
    }

    private async Task<(LauncherConfig Config, OwnedProcess Record)> StartAsync(string name, bool venv = false)
    {
        var config = await CreateBackendAsync(name, venv);
        var child = Process.Start(Commands.Info(config.Python,
            ["-I", "-B", Path.Combine(config.ComfyRoot, "main.py")], config.ComfyRoot))!;
        children.Add(child);
        var ready = await child.StandardOutput.ReadLineAsync(Token).AsTask().WaitAsync(TimeSpan.FromSeconds(10), Token);
        var fields = ready!.Split(' ');
        config.ComfyPort = int.Parse(fields[0]);
        // On Windows a venv's python.exe can exit before its actual server releases the working directory.
        var listener = Process.GetProcessById(int.Parse(fields[1]));
        listeners.Add(listener);
        _ = listener.Handle;
        Assert.False(listener.HasExited);
        if (config.ComfyPort == 8190) config.WebPort = 8191;
        return (config, new(child.Id, child.StartTime.ToUniversalTime().Ticks, child.MainModule!.FileName, "ComfyUI"));
    }

    private ServiceManager Recover(params OwnedProcess[] records)
    {
        JsonFile.Write(Path.Combine(state.FullName, "processes.json"), records);
        var services = new ServiceManager(state.FullName, _ => { });
        services.RecoverOwned();
        return services;
    }

    private static RuntimeManifest Manifest()
    {
        var root = File.ReadAllLines(Path.Combine(AppContext.BaseDirectory, "launcher-fixture.txt"))[1];
        return JsonFile.Read<RuntimeManifest>(Path.Combine(root, "launcher", "manifests", "launcher-manifest.json"));
    }

    private static Task<ServiceInfo> Probe(ServiceManager services, LauncherConfig config) =>
        new ServiceReadinessProbe(config.Clone(), services, Manifest(), null).ProbeComfyAsync(Token);

    private async Task<LauncherConfig> PrepareLaunchAsync(string name)
    {
        var config = await CreateBackendAsync(name);
        using var slot = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        slot.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        config.ComfyPort = ((IPEndPoint)slot.LocalEndPoint!).Port;
        JsonFile.Write(Path.Combine(config.ComfyRoot, "nodes.json"),
            RuntimeCapabilities.StartupClasses(Manifest()).ToDictionary(key => key, _ => new { }));
        return config;
    }

    [Fact]
    public async Task SwitchingToAnExternalBackendDoesNotGrantStopRightsFromTheOldBackend()
    {
        if (!OperatingSystem.IsWindows()) return;
        var a = await StartAsync("a");
        var b = await StartAsync("b");
        var services = Recover(a.Record);
        Assert.True((await Probe(services, a.Config)).Managed);
        var other = await Probe(services, b.Config);
        Assert.True(other.Running);
        Assert.False(other.Managed);
        Assert.Equal("external", other.Status);
        await Assert.ThrowsAsync<IOException>(() => services.StopComfyAsync(b.Config, other.Comfy!, Token));
        b.Config.ComfyRoot = a.Config.ComfyRoot;
        var conflict = await Probe(services, b.Config);
        Assert.Equal("conflict", conflict.Status);
        Assert.False(conflict.Managed);
        using var offline = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        offline.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        b.Config.ComfyPort = ((IPEndPoint)offline.LocalEndPoint!).Port;
        var stopped = await Probe(services, b.Config);
        Assert.Equal("stopped", stopped.Status);
        Assert.False(stopped.Managed);
        Assert.All(children, child => Assert.False(child.HasExited));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task StopIsBoundToTheDisplayedListenerEvenAcrossConfirmation(bool venv)
    {
        if (!OperatingSystem.IsWindows()) return;
        var a = await StartAsync("a");
        var b = await StartAsync("b", venv);
        var services = Recover(a.Record, b.Record);
        b.Config.ComfyArguments = ["--cpu"];
        var selected = await Probe(services, b.Config);
        Assert.True(selected.Managed);
        Assert.Equal("needs_restart", selected.Status);
        await Assert.ThrowsAsync<ComfyArgumentsMismatchException>(() => ServiceManager.CheckComfyReuseAsync(b.Config, Token));
        await Assert.ThrowsAsync<IOException>(() => services.StopComfyAsync(a.Config, selected.Comfy!, Token));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            services.StopComfyAsync(b.Config, selected.Comfy!, new CancellationToken(true)));
        Assert.All(children, child => Assert.False(child.HasExited));

        await services.StopComfyAsync(b.Config, selected.Comfy!, Token);
        Assert.True(children[1].HasExited);
        Assert.False(children[0].HasExited);
        Assert.Equal(a.Record, Assert.Single(services.RunningOwned()));
        Assert.Equal(a.Record, Assert.Single(JsonFile.Read<OwnedProcess[]>(Path.Combine(state.FullName, "processes.json"))));
        await Assert.ThrowsAsync<IOException>(() => services.StopComfyAsync(b.Config, selected.Comfy!, Token));
        await services.StopOwnedServicesWhenIdleAsync(a.Config, Token);
        Assert.True(children[0].HasExited);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task OldPidAndWrongServiceRecordsDoNotGrantOwnership(bool venv)
    {
        if (!OperatingSystem.IsWindows()) return;
        var a = await StartAsync("a");
        var b = await StartAsync("b", venv);
        var stale = Recover(a.Record with { StartTimeUtcTicks = a.Record.StartTimeUtcTicks - 1 },
            b.Record with { Role = "WebUI" });
        Assert.False((await Probe(stale, a.Config)).Managed);
        Assert.False((await Probe(stale, b.Config)).Managed);
        Assert.All(children, child => Assert.False(child.HasExited));
    }

    [Fact]
    public async Task UpdatingAnotherBackendReleasesOnlyTheVerificationProcess()
    {
        if (!OperatingSystem.IsWindows()) return;
        var a = await StartAsync("a");
        var b = await PrepareLaunchAsync("verify");
        var services = Recover(a.Record);
        var manifest = Manifest();
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(Token);
        deadline.CancelAfter(TimeSpan.FromSeconds(25));
        var verification = await services.StartComfySessionAsync(b, manifest, deadline.Token)
            ?? throw new InvalidOperationException("expected verification startup");
        try
        {
            Assert.NotEqual(a.Record.Pid, verification.Owner.Pid);
            Assert.Null(await services.StartComfySessionAsync(b, manifest, deadline.Token));
            Assert.Equal(2, services.RunningOwned().Length);
        }
        finally { await services.StopStartedServicesAsync(b, [verification.Owner]); }
        Assert.False(await ServiceManager.PortOpen(b.ComfyPort, Token));
        Assert.Equal(a.Record, Assert.Single(services.RunningOwned()));
        Assert.False(children[0].HasExited);
    }

    [Fact]
    public async Task FailedStartupCannotRollBackAnotherLaunchDuringItsNodeCheck()
    {
        if (!OperatingSystem.IsWindows()) return;
        var services = Recover();
        using var gate = new TcpListener(IPAddress.Loopback, 0);
        gate.Start();
        var a = await PrepareLaunchAsync("missing-nodes");
        await File.WriteAllTextAsync(Path.Combine(a.ComfyRoot, "gate"), ((IPEndPoint)gate.LocalEndpoint).Port.ToString(), Token);
        await File.WriteAllTextAsync(Path.Combine(a.ComfyRoot, "nodes.json"), "{}", Token);
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(Token);
        deadline.CancelAfter(TimeSpan.FromSeconds(25));
        var first = services.StartComfySessionAsync(a, Manifest(), deadline.Token);
        try
        {
            using var signal = await gate.AcceptTcpClientAsync(deadline.Token);
            var b = await PrepareLaunchAsync("independent");
            var second = await services.StartComfySessionAsync(b, Manifest(), deadline.Token)
                ?? throw new InvalidOperationException("expected independent startup");
            signal.Close();
            var failure = await Assert.ThrowsAsync<InvalidOperationException>(() => first);
            Assert.Contains("缺少节点", failure.Message);
            Assert.False(await ServiceManager.PortOpen(a.ComfyPort, Token));
            Assert.Equal(second.Owner, Assert.Single(services.RunningOwned()));
            Assert.True((await Probe(services, b)).Managed);
        }
        finally { await services.StopOwnedAsync("ComfyUI", CancellationToken.None); }
    }

    [Fact]
    public async Task ALaunchOnlyBackendStillRequiresQueueProof()
    {
        if (!OperatingSystem.IsWindows()) return;
        var a = await StartAsync("a");
        using var offline = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
        offline.Bind(new IPEndPoint(IPAddress.Loopback, 0));
        var config = a.Config;
        config.ExternalEnvironmentMode = "readOnly";
        config.WebPort = ((IPEndPoint)offline.LocalEndPoint!).Port;
        var binding = new LaunchOnlyBinding(config.ComfyRoot, config.ComfyPort, config.WebPort, "", "",
            [Path.Combine(config.ComfyRoot, "main.py"), "--port", config.ComfyPort.ToString()]);
        var services = Recover(a.Record with { LaunchOnly = binding });
        var selected = await Probe(services, config);
        Assert.True(selected.Managed);
        var error = await Assert.ThrowsAsync<IOException>(() => services.StopComfyAsync(config, selected.Comfy!, Token));
        Assert.Contains("队列", error.Message);
        Assert.False(children[0].HasExited);
    }

    public async ValueTask DisposeAsync()
    {
        try
        {
            foreach (var child in children)
                if (!child.HasExited) child.Kill(entireProcessTree: true);
            var exits = children.Concat(listeners).Select(process => process.WaitForExitAsync(CancellationToken.None));
            await Task.WhenAll(exits).WaitAsync(TimeSpan.FromSeconds(10), CancellationToken.None);
            Assert.All(listeners, listener => Assert.True(listener.HasExited));
        }
        finally
        {
            foreach (var process in children.Concat(listeners)) process.Dispose();
        }
        // Windows can briefly report ERROR_SHARING_VIOLATION during final handle rundown.
        for (int attempt = 0; ; attempt++)
        {
            try { state.Delete(recursive: true); break; }
            catch (IOException error) when ((error.HResult & 0xffff) == 32 && attempt < 5)
            { await Task.Delay(25 << attempt, CancellationToken.None); }
        }
    }
}
