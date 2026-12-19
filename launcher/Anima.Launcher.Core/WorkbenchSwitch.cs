using System.Net.Http.Json;
using System.Text.Json;

namespace Anima.Launcher.Core;

public enum SwitchDecision { Wait, StopCurrent, Cancel }
public sealed class SwitchCancelledException() : IOException("已取消切换，原环境等待批次仍需手动继续。");

/// <summary>The original binding stays available until its writer has acknowledged the switch.</summary>
public sealed record WorkbenchSwitch(LauncherConfig Previous, Func<string, bool, Task<SwitchDecision>> Choose,
    Action<string> Progress)
{
    internal bool ChangesBinding(LauncherConfig next) =>
        SameDirectory(Previous.DataDir, next.DataDir)
        && (Previous.ComfyPort != next.ComfyPort || Previous.WebPort != next.WebPort
            || !SameDirectory(Previous.ComfyRoot, next.ComfyRoot));

    private static bool SameDirectory(string a, string b) =>
        Path.IsPathFullyQualified(a) && Path.IsPathFullyQualified(b)
        && string.Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(a)),
            Path.TrimEndingDirectorySeparator(Path.GetFullPath(b)), StringComparison.OrdinalIgnoreCase);
}

public sealed partial class ServiceManager
{
    private sealed record FrozenWriter(LauncherConfig Config, WebUiOwner Owner, string Instance, string Id)
    {
        public bool Released { get; set; }
    }

    private async Task<FrozenWriter?> PreviousWriterAsync(WorkbenchSwitch? change, LauncherConfig next,
        RuntimeManifest manifest, CancellationToken ct)
    {
        if (change is null || !change.ChangesBinding(next)) return null;
        var previous = change.Previous.Clone();
        if (!await PortOpen(previous.WebPort, ct)) return null;
        if (previous.WebPort != next.WebPort && await PortOpen(next.WebPort, ct))
            throw new PortConflictException(next.WebPort);
        if (!SupportsLocalWorkbench(previous) || !SupportsLocalWorkbench(next))
            throw new IdleShutdownException(IdleShutdownResult.Unsupported);
        // Opening a port or finding a matching folder does not establish ownership.
        var access = await InspectWorkbenchAsync(previous, manifest, ct);
        if (!access.HasShutdownControl) throw new IdleShutdownException(IdleShutdownResult.MissingToken);
        var pid = await FindPortOwner(previous.WebPort, ct);
        var listener = ReadProcessIdentity(pid, "WebUI");
        var owner = listener is null ? null : await FindWebUiOwnerAsync(listener, ct);
        if (owner is null || string.IsNullOrEmpty(owner.Record.ShutdownToken))
            throw new IdleShutdownException(IdleShutdownResult.MissingToken);
        var health = await Json(previous.WebUrl + "/api/launcher-health", ct);
        if (!IsOurWebUi(health, previous) || health!.Value.GetProperty("pid").GetInt32() != pid
            || health.Value.GetProperty("instance_id").GetString() != access.InstanceId)
            throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
        if (!health.Value.TryGetProperty("switch_supported", out var supported) || supported.ValueKind != JsonValueKind.True)
            throw new IdleShutdownException(IdleShutdownResult.Unsupported);
        var pending = health.Value.GetProperty("switch_id").GetString();
        if (pending is not null && !Guid.TryParseExact(pending, "N", out _))
            throw new WorkbenchRecoveryException("原工作台的切换标识无效，请核对运行状态。");
        return new(previous, owner, access.InstanceId, pending ?? Guid.NewGuid().ToString("N"));
    }

    private static async Task<JsonElement> SignalSwitchAsync(FrozenWriter writer, string action,
        string? attempt, CancellationToken ct)
    {
        var config = writer.Config;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(10));
        var health = await Json(config.WebUrl + "/api/launcher-health", deadline.Token);
        if (!IsOurWebUi(health, config) || health!.Value.GetProperty("instance_id").GetString() != writer.Instance
            || health.Value.GetProperty("pid").GetInt32() != writer.Owner.Listener.Pid
            || await FindPortOwner(config.WebPort, deadline.Token) != writer.Owner.Listener.Pid
            || !await WebUiOwnerStillMatchesAsync(writer.Owner, deadline.Token))
            throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
        var body = new { token = writer.Owner.Record.ShutdownToken, instance_id = writer.Instance,
            switch_id = writer.Id, action, attempt_id = attempt };
        using var response = await Http.PostAsJsonAsync(config.WebUrl + "/api/launcher-switch", body, deadline.Token);
        if (response.StatusCode is System.Net.HttpStatusCode.Forbidden or System.Net.HttpStatusCode.Unauthorized)
            throw new IdleShutdownException(IdleShutdownResult.MissingToken);
        var reply = await response.Content.ReadFromJsonAsync<JsonElement>(deadline.Token);
        if (!response.IsSuccessStatusCode)
            throw new WorkbenchRecoveryException(reply.TryGetProperty("error", out var error)
                ? error.GetString() ?? "工作台无法暂停派发。" : "工作台未确认暂停派发。");
        return reply;
    }

    internal static async Task AwaitFrozenWriterAsync(WorkbenchSwitch change, string instance, string id,
        Func<string, string?, CancellationToken, Task<JsonElement>> signal, CancellationToken ct)
    {
        var action = "wait";
        var asked = false;
        var askedUnknown = false;
        string? attempt = null;
        while (true)
        {
            ct.ThrowIfCancellationRequested();
            var reply = await signal(action, action == "stop" ? attempt : null, ct);
            if (!reply.TryGetProperty("instance_id", out var peer) || peer.GetString() != instance
                || !reply.TryGetProperty("switch_id", out var operation) || operation.GetString() != id)
                throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
            var status = reply.GetProperty("status").GetString();
            if (status == "ready") return;
            if (status is not ("waiting" or "unknown"))
                throw new WorkbenchRecoveryException("未收到当前切换的就绪确认，已保留原工作台。");
            var current = reply.TryGetProperty("attempt_id", out var key) ? key.GetString() : null;
            if (attempt is not null && current is not null && attempt != current)
                throw new WorkbenchRecoveryException("当前尝试已更换，未停止其他任务。");
            attempt ??= current;
            var message = reply.GetProperty("message").GetString() ?? "正在等待原工作台空闲。";
            change.Progress(message);
            action = "wait";
            if (status == "unknown" ? !askedUnknown : !asked && current is not null)
            {
                var canStop = status == "waiting" && !string.IsNullOrEmpty(current);
                var choice = await change.Choose(message, canStop);
                if (choice == SwitchDecision.Cancel)
                    throw new SwitchCancelledException();
                asked |= canStop;
                askedUnknown |= status == "unknown";
                if (choice == SwitchDecision.StopCurrent && canStop)
                {
                    action = "stop";
                    continue;
                }
            }
            await Task.Delay(TimeSpan.FromMilliseconds(700), ct);
        }
    }

    private async Task ReleaseFrozenWriterAsync(FrozenWriter writer)
    {
        try
        {
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(6));
            var reply = await SignalSwitchAsync(writer, "cancel", null, deadline.Token);
            if (reply.GetProperty("status").GetString() != "cancelled"
                || reply.GetProperty("instance_id").GetString() != writer.Instance
                || reply.GetProperty("switch_id").GetString() != writer.Id)
                throw new IOException("切换取消回执与原工作台不符。");
            log("已解除切换暂停。原等待批次请在原工作台手动继续。");
        }
        catch (Exception error) when (error is IOException or InvalidOperationException or OperationCanceledException
                                      or HttpRequestException or JsonException or KeyNotFoundException or TimeoutException)
        {
            log("未能确认已解除切换暂停，请在原工作台核对任务。未重发或清除等待任务。" + error.Message);
        }
    }
}
