using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class WorkbenchShutdownTests
{
    [Fact]
    public async Task AListenerWithPendingConnectionsIsNotAStoppedWorkbench()
    {
        if (!OperatingSystem.IsWindows()) return;
        var ct = TestContext.Current.CancellationToken;
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start(backlog: 1);
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        // Hold the pending client without accepting it. Different Windows releases can
        // admit one more client, so retain both until the launcher has checked the port.
        using var first = new TcpClient();
        using var second = new TcpClient();
        await first.ConnectAsync(IPAddress.Loopback, port, ct);
        using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct))
        {
            deadline.CancelAfter(200);
            try { await second.ConnectAsync(IPAddress.Loopback, port, deadline.Token); }
            catch (Exception error) when (!ct.IsCancellationRequested && error is OperationCanceledException or SocketException) { }
        }

        // An unrelated directory guarantees this fixture never receives a shutdown request.
        var state = Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString("N"));
        var versions = Path.Combine(state, "versions");
        var config = new LauncherConfig { AppRoot = Path.Combine(state, "external"), WebPort = port };
        var manager = new ServiceManager(state, _ => { });
        Assert.Equal(IdleShutdownResult.IdentityMismatch, await manager.TryStopWebUiWhenIdleAsync(config, versions, ct));
        listener.Stop();
        Assert.Equal(IdleShutdownResult.Stopped, await manager.TryStopWebUiWhenIdleAsync(config, versions, ct));
    }
}
