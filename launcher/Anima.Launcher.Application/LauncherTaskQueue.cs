using System.Threading.Channels;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Anima.Launcher.Application;

/// <summary>Only stable operation names and error types enter the journal, never commands or exception messages.</summary>
public interface ILauncherTaskJournal
{
    Task RecordAsync(string id, string operation, string state, string? errorCode = null);
}

/// <summary>
/// Serializes foreground commands which change launcher state. File transfers keep their own bounded parallelism.
/// Commands execute on the submitting UI context when present. Journal I/O always runs off that context.
/// </summary>
public sealed class LauncherTaskQueue(ILauncherTaskJournal journal, ILogger<LauncherTaskQueue> logger) : BackgroundService
{
    private readonly Channel<Work> channel = Channel.CreateBounded<Work>(new BoundedChannelOptions(64)
    {
        SingleReader = true,
        FullMode = BoundedChannelFullMode.Wait,
        AllowSynchronousContinuations = false
    });
    private readonly SemaphoreSlim admission = new(1, 1);
    private readonly AsyncLocal<bool> executing = new();
    private volatile bool accepting;

    public override async Task StartAsync(CancellationToken cancellationToken)
    {
        await base.StartAsync(cancellationToken).ConfigureAwait(false);
        accepting = true;
    }

    public async Task RunAsync(string operation, Func<CancellationToken, Task> action, CancellationToken ct = default)
    {
        ArgumentNullException.ThrowIfNull(action);
        if (string.IsNullOrWhiteSpace(operation) || operation.Length > 64
            || operation.Any(c => !char.IsAsciiLetterOrDigit(c) && c is not ('_' or '-' or '.')))
            throw new ArgumentException("任务名称只能使用简短的操作标识。", nameof(operation));
        if (executing.Value) throw new InvalidOperationException("请在当前任务中直接执行子步骤。");
        var work = new Work(Guid.NewGuid().ToString("N"), operation, action, SynchronizationContext.Current,
            ExecutionContext.Capture(), ct);
        await admission.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            if (!accepting || !await channel.Writer.WaitToWriteAsync(ct).ConfigureAwait(false))
                throw new InvalidOperationException("启动器尚未就绪或正在退出。");
            await RecordAsync(work, "queued").ConfigureAwait(false);
            if (!channel.Writer.TryWrite(work))
            {
                await RecordAsync(work, "canceled").ConfigureAwait(false);
                throw new InvalidOperationException("启动器正在退出。");
            }
        }
        finally { admission.Release(); }
        await work.Completion.Task.ConfigureAwait(false);
    }

    public override Task StopAsync(CancellationToken cancellationToken)
    {
        accepting = false;
        channel.Writer.TryComplete();
        return base.StopAsync(cancellationToken);
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        try
        {
            await foreach (var work in channel.Reader.ReadAllAsync(stoppingToken).ConfigureAwait(false))
                await ProcessAsync(work, stoppingToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested) { }
        finally
        {
            accepting = false;
            channel.Writer.TryComplete();
            while (channel.Reader.TryRead(out var work))
                await ProcessAsync(work, new CancellationToken(true)).ConfigureAwait(false);
        }
    }

    private async Task ProcessAsync(Work work, CancellationToken stoppingToken)
    {
        using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(work.Token, stoppingToken);
        Exception? failure = null;
        try
        {
            cancellation.Token.ThrowIfCancellationRequested();
            await RecordAsync(work, "running").ConfigureAwait(false);
            await DispatchAsync(work, cancellation.Token).ConfigureAwait(false);
        }
        catch (Exception error) { failure = error; }
        try
        {
            var state = failure switch { null => "completed", OperationCanceledException => "canceled", _ => "failed" };
            await RecordAsync(work, state, state == "failed" ? failure!.GetType().Name : null).ConfigureAwait(false);
        }
        catch (Exception error)
        {
            // Never retry an action just because its final receipt could not be recorded.
            logger.LogError("Task {TaskId} journal write failed ({ErrorCode})", work.Id, error.GetType().Name);
            failure = new IOException("任务结果未能写入，请检查状态目录并核对实际结果后再操作。", error);
        }
        if (failure is OperationCanceledException canceled) work.Completion.TrySetCanceled(canceled.CancellationToken);
        else if (failure is not null) work.Completion.TrySetException(failure);
        else work.Completion.TrySetResult();
    }

    private async Task RecordAsync(Work work, string state, string? error = null)
    {
        await journal.RecordAsync(work.Id, work.Operation, state, error).ConfigureAwait(false);
        logger.LogInformation("Task {TaskId} {Operation} {State} {ErrorCode}", work.Id, work.Operation, state, error);
    }

    private async Task DispatchAsync(Work work, CancellationToken token)
    {
        async Task InvokeAsync()
        {
            token.ThrowIfCancellationRequested();
            executing.Value = true;
            try { await work.Action(token); }
            finally { executing.Value = false; }
        }

        // A channel does not carry the caller's AsyncLocal scopes (notably the download owner).
        Task InvokeInScope()
        {
            if (work.Scope is null) return InvokeAsync();
            Task? action = null;
            ExecutionContext.Run(work.Scope, _ => action = InvokeAsync(), null);
            return action!;
        }

        if (work.Context is null)
        {
            await InvokeInScope().ConfigureAwait(false);
            return;
        }
        // A desktop dispatcher may stop pumping between Post and callback. Only release the
        // queue if cancellation wins before the callback starts, never while a command runs.
        var claimed = 0;
        var dispatched = new TaskCompletionSource<Task>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var registration = token.Register(() =>
        {
            if (Interlocked.Exchange(ref claimed, 1) == 0) dispatched.TrySetCanceled(token);
        });
        work.Context.Post(_ =>
        {
            if (Interlocked.Exchange(ref claimed, 1) != 0) return;
            try { dispatched.TrySetResult(InvokeInScope()); }
            catch (Exception error) { dispatched.TrySetException(error); }
        }, null);
        await dispatched.Task.Unwrap().ConfigureAwait(false);
    }

    private sealed record Work(string Id, string Operation, Func<CancellationToken, Task> Action,
        SynchronizationContext? Context, ExecutionContext? Scope, CancellationToken Token)
    {
        public TaskCompletionSource Completion { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
    }
}
