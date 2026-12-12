using Anima.Launcher.Application;
using Anima.Launcher.Contracts;
using Anima.Launcher.Infrastructure;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.DependencyInjection;

namespace Anima.Launcher.UnitTests;

public sealed class LauncherRuntimeTests : IDisposable
{
    private readonly DirectoryInfo state = Directory.CreateTempSubdirectory("atelier-host-");
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    public void Dispose() => state.Delete(true);

    [Fact]
    public async Task PermissionRequiresValidIdentityAndReadableCatalog()
    {
        var digest = new string('a', 64);
        using (var catalog = new LauncherCatalog(state.FullName))
        {
            Assert.False(await catalog.IsGrantedAsync(digest, Token));
            await catalog.InitializeAsync(Token);
            Assert.False(await catalog.IsGrantedAsync("x", Token));
            await Assert.ThrowsAsync<ArgumentException>(() => catalog.GrantAsync("missing", Token));
            await catalog.GrantAsync(digest, Token);
            Assert.True(await catalog.IsGrantedAsync(digest.ToUpperInvariant(), Token));
            Assert.False(await catalog.IsGrantedAsync(new string('b', 64), Token));
            using var second = new LauncherCatalog(state.FullName);
            await Assert.ThrowsAsync<IOException>(() => second.InitializeAsync(Token));
            Assert.False(await second.IsGrantedAsync(digest, Token));
        }

        using var reopened = new LauncherCatalog(state.FullName);
        await reopened.InitializeAsync(Token);
        Assert.True(await reopened.IsGrantedAsync(digest, Token));
        await reopened.RevokeAsync(digest, Token);
        Assert.False(await reopened.IsGrantedAsync(digest, Token));
        await reopened.GrantAsync(digest, Token);
        File.Move(reopened.DatabasePath, reopened.DatabasePath + ".offline");
        Assert.False(await reopened.IsGrantedAsync(digest, Token));
        Assert.False(File.Exists(reopened.DatabasePath));
    }

    [Fact]
    public async Task ChecksAreScopedExpirableAndIndependentFromLaunchPermission()
    {
        using var catalog = new LauncherCatalog(state.FullName);
        await catalog.InitializeAsync(Token);
        var digest = new string('D', 64);
        await catalog.SaveCheckAsync(digest, new[] { "available" }, Token);
        var result = await catalog.GetCheckAsync<string[]>(digest, TimeSpan.FromMinutes(1), Token);
        Assert.NotNull(result);
        Assert.Equal(["available"], result);
        Assert.Null(await catalog.GetCheckAsync<string[]>(digest, TimeSpan.Zero, Token));
        Assert.Null(await catalog.GetCheckAsync<string[]>("changed", TimeSpan.FromDays(1), Token));
        Assert.False(await catalog.IsGrantedAsync(digest, Token));
        await catalog.GrantAsync(digest, Token);
        await catalog.ClearChecksAsync(Token);
        Assert.Null(await catalog.GetCheckAsync<string[]>(digest, TimeSpan.FromMinutes(1), Token));
        Assert.True(await catalog.IsGrantedAsync(digest, Token));
    }

    [Fact]
    public async Task InterruptedIntentsAreRetainedWithoutReplayingOnRestart()
    {
        using (var catalog = new LauncherCatalog(state.FullName))
        {
            await catalog.InitializeAsync(Token);
            var journal = (ILauncherTaskJournal)catalog;
            await journal.RecordAsync("a", "setup", "queued");
            await journal.RecordAsync("b", "launch", "running");
            await journal.RecordAsync("c", "check", "completed");
        }
        using var host = LauncherRuntime.Build(state.FullName);
        await host.StartAsync(Token);
        var db = host.Services.GetRequiredService<LauncherCatalog>();
        Assert.Same(db, host.Services.GetRequiredService<ILaunchPermissionStore>());
        var result = await db.GetRecentTasksAsync(ct: Token);
        Assert.Equal(3, result.Count);
        Assert.All(result, e => Assert.Equal(e.Id == "c" ? "completed" : "interrupted", e.State));
        await host.StopAsync(Token);
    }

    [Fact]
    public async Task QueueSerializesCommandsReportsTerminalStatesAndOmitsExceptionText()
    {
        const string secret = "SENSITIVE_VALUE_NEVER_LOG";
        using (var host = LauncherRuntime.Build(state.FullName))
        {
            await host.StartAsync(Token);
            var queue = host.Services.GetRequiredService<LauncherTaskQueue>();
            var db = host.Services.GetRequiredService<LauncherCatalog>();
            var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var first = queue.RunAsync("install", async ct =>
            {
                started.SetResult();
                await release.Task.WaitAsync(ct);
            }, Token);
            await started.Task.WaitAsync(TimeSpan.FromSeconds(10), Token);
            using var cancel = CancellationTokenSource.CreateLinkedTokenSource(Token);
            var skipped = queue.RunAsync("skip", _ => throw new Exception("should not run"), cancel.Token);
            var following = queue.RunAsync("diagnose", _ => Task.CompletedTask, Token);
            var deadline = DateTime.UtcNow.AddSeconds(10);
            while ((await db.GetRecentTasksAsync(ct: Token)).Count < 3 && DateTime.UtcNow < deadline)
                await Task.Delay(20, Token);
            var snapshot = await db.GetRecentTasksAsync(ct: Token);
            cancel.Cancel();
            release.SetResult();
            await first;
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => skipped);
            await following;
            Assert.Equal(["queued", "queued", "running"], snapshot.Select(entry => entry.State));
            await Assert.ThrowsAsync<IOException>(() =>
                queue.RunAsync("repair", _ => throw new IOException(secret), Token));
            await Assert.ThrowsAsync<ArgumentException>(() =>
                queue.RunAsync("https://invalid/?token=" + secret, _ => Task.CompletedTask, Token));
            var history = await db.GetRecentTasksAsync(ct: Token);
            Assert.Equal(["failed", "completed", "canceled", "completed"], history.Select(entry => entry.State));
            Assert.Equal(nameof(IOException), history[0].ErrorCode);
            await host.StopAsync(Token);
        }
        var files = state.GetFiles("*.jsonl", SearchOption.AllDirectories);
        var log = await File.ReadAllTextAsync(Assert.Single(files).FullName, Token);
        Assert.Contains("repair", log);
        Assert.DoesNotContain(secret, log);
    }

    [Fact]
    public async Task QueuePreservesUiDispatchAndAmbientOwnerAcrossAwait()
    {
        using var host = LauncherRuntime.Build(state.FullName);
        await host.StartAsync(Token);
        var queue = host.Services.GetRequiredService<LauncherTaskQueue>();
        var owner = new AsyncLocal<string> { Value = "original" };
        var prior = SynchronizationContext.Current;
        var ui = new DispatcherContext();
        Task operation;
        try
        {
            SynchronizationContext.SetSynchronizationContext(ui);
            operation = queue.RunAsync("check", async ct =>
            {
                ct.ThrowIfCancellationRequested();
                Assert.Same(ui, SynchronizationContext.Current);
                await Task.Yield();
                Assert.Same(ui, SynchronizationContext.Current);
                Assert.Equal("original", owner.Value);
                await Assert.ThrowsAsync<InvalidOperationException>(() =>
                    queue.RunAsync("nested", _ => Task.CompletedTask, ct));
            }, Token);
        }
        finally { SynchronizationContext.SetSynchronizationContext(prior); }
        owner.Value = "changed";
        await operation.WaitAsync(TimeSpan.FromSeconds(10), Token);
        Assert.Equal("changed", owner.Value);
        await host.StopAsync(Token);
    }

    private sealed class DispatcherContext : SynchronizationContext
    {
        public override void Post(SendOrPostCallback callback, object? state) =>
            ThreadPool.UnsafeQueueUserWorkItem(_ =>
            {
                var previous = Current;
                SetSynchronizationContext(this);
                try { callback(state); }
                finally { SetSynchronizationContext(previous); }
            }, null);
    }

    private sealed class PausedDispatcher : SynchronizationContext
    {
        public TaskCompletionSource<Action> Pending { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public override void Post(SendOrPostCallback callback, object? state) =>
            Pending.SetResult(() => callback(state));
    }

    [Fact]
    public async Task ShutdownCancelsUndeliveredUiCommandWithoutPumpingDispatcher()
    {
        using var host = LauncherRuntime.Build(state.FullName);
        await host.StartAsync(Token);
        var queue = host.Services.GetRequiredService<LauncherTaskQueue>();
        var prior = SynchronizationContext.Current;
        var ui = new PausedDispatcher();
        var invoked = false;
        Task operation;
        try
        {
            SynchronizationContext.SetSynchronizationContext(ui);
            operation = queue.RunAsync("launch", _ => { invoked = true; return Task.CompletedTask; }, Token);
        }
        finally { SynchronizationContext.SetSynchronizationContext(prior); }
        var callback = await ui.Pending.Task.WaitAsync(TimeSpan.FromSeconds(5), Token);
        await host.StopAsync(Token).WaitAsync(TimeSpan.FromSeconds(5), Token);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => operation);
        callback();
        Assert.False(invoked);
        var records = await host.Services.GetRequiredService<LauncherCatalog>().GetRecentTasksAsync(ct: Token);
        Assert.Equal("canceled", Assert.Single(records).State);
    }

    [Fact]
    public async Task ShutdownCancelsRunningCommandAndRejectsNewSubmissions()
    {
        using var host = LauncherRuntime.Build(state.FullName);
        await host.StartAsync(Token);
        var queue = host.Services.GetRequiredService<LauncherTaskQueue>();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var running = queue.RunAsync("start", async ct =>
        {
            started.TrySetResult();
            await Task.Delay(Timeout.Infinite, ct);
        }, Token);
        await started.Task.WaitAsync(TimeSpan.FromSeconds(10), Token);
        await host.StopAsync(Token);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => running);
        await Assert.ThrowsAsync<InvalidOperationException>(() => queue.RunAsync("retry", _ => Task.CompletedTask, Token));
        var records = await host.Services.GetRequiredService<LauncherCatalog>().GetRecentTasksAsync(ct: Token);
        Assert.Equal("canceled", Assert.Single(records).State);
    }

    [Fact]
    public async Task FutureSchemaIsPreservedAndRefused()
    {
        using var catalog = new LauncherCatalog(state.FullName);
        using (var db = new SqliteConnection(new SqliteConnectionStringBuilder
            { DataSource = catalog.DatabasePath, Pooling = false }.ToString()))
        {
            await db.OpenAsync(Token);
            using var cmd = db.CreateCommand();
            cmd.CommandText = "PRAGMA user_version=999";
            await cmd.ExecuteNonQueryAsync(Token);
        }
        var before = await File.ReadAllBytesAsync(catalog.DatabasePath, Token);
        await Assert.ThrowsAsync<InvalidDataException>(() => catalog.InitializeAsync(Token));
        Assert.Equal(before, await File.ReadAllBytesAsync(catalog.DatabasePath, Token));
    }
}
