using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher;

/// <summary>A probe sees a fixed environment even if settings change while HTTP requests are pending.</summary>
internal sealed class ServiceReadinessProbe(LauncherConfig config, ServiceManager services, RuntimeManifest manifest, string? startingRole)
{
    public async Task<ServiceInfo> ProbeComfyAsync(CancellationToken ct = default)
    {
        var info = new ServiceInfo { Url = config.ComfyUrl };
        if (string.IsNullOrWhiteSpace(config.ComfyRoot)) return info;
        info.Configured = true;
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(4));
        try
        {
            var comparison = await ServiceManager.InspectComfyReuseAsync(config, timeout.Token);
            if (comparison is not null)
            {
                info.Comfy = comparison;
                info.Managed = services.OwnsComfy(comparison);
                info.Ours = comparison.RootMatches;
                info.Running = info.Ours;
                info.Status = info.Ours ? info.Managed ? "ready" : "external" : "conflict";
                if (info.Ours)
                {
                    info.ArgumentsMatch = comparison.Matches;
                    if (!comparison.Matches) { info.Status = "needs_restart"; info.Detail = comparison.Detail; }
                }
            }
            else info.Status = startingRole is "ComfyUI" or "WebUI" ? "starting" : "stopped";
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (Exception ex) { info.Status = startingRole is not null ? "starting" : "error"; info.Detail = ex.Message; }
        return info;
    }

    public async Task<ServiceInfo> ProbeWebUIAsync(CancellationToken ct = default)
    {
        var info = new ServiceInfo { Url = config.WebUrl };
        if (string.IsNullOrWhiteSpace(config.DataDir) || string.IsNullOrWhiteSpace(config.AppRoot)
            || !config.SetupComplete && string.IsNullOrWhiteSpace(config.ComfyRoot)) return info;
        info.Configured = true;
        info.Managed = services.IsOwnedRunning("WebUI");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(4));
        try
        {
            if (await ServiceManager.PortOpen(config.WebPort, timeout.Token))
            {
                if (ServiceManager.SupportsLocalWorkbench(config))
                {
                    info.Managed = false;
                    var access = await services.InspectWorkbenchAsync(config, manifest, timeout.Token);
                    info.Access = access;
                    info.Ours = info.Running = true;
                    info.Managed = access.HasShutdownControl;
                    info.Status = !access.Online ? "local" : !access.CanGenerate ? "limited" : info.Managed ? "ready" : "external";
                    info.Detail = !access.LocalRead ? "历史资料无法读取，仍可打开工作台检查其他可用数据。"
                        : !access.LocalWrite ? "历史资料已受保护，暂时只能读取。"
                        : !access.Online ? "本地浏览和编辑可用。连接生成环境后可继续生图。"
                        : !access.CanGenerate ? "生成资源未就绪，请核对模型与节点。" : "";
                    return info;
                }
                var health = await ServiceManager.Json(config.WebUrl + "/api/launcher-health", timeout.Token);
                info.Ours = ServiceManager.IsOurWebUi(health, config);
                if (info.Ours)
                {
                    var status = await ServiceManager.Json(config.WebUrl + "/api/status", timeout.Token);
                    info.Running = status is not null && status.Value.TryGetProperty("online", out var online) && online.ValueKind == JsonValueKind.True;
                    info.Status = info.Running ? info.Managed ? "ready" : "external" : startingRole is not null ? "starting" : "error";
                }
                else info.Status = "conflict";
            }
            else info.Status = startingRole == "WebUI" ? "starting" : info.Managed ? "error" : "stopped";
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (PortConflictException ex) { info.Status = "conflict"; info.Detail = ex.Message; }
        catch (Exception ex) { info.Status = startingRole is not null ? "starting" : "error"; info.Detail = ex.Message; }
        return info;
    }

}

/// <summary>Reachability/ownership snapshot for one managed service.</summary>
public sealed class ServiceInfo
{
    internal ComfyArgumentComparison? Comfy { get; set; }
    public WorkbenchAccess? Access { get; set; }
    public bool Configured { get; set; }
    public bool Running { get; set; }
    public bool Managed { get; set; }
    public bool Ours { get; set; }
    public bool ArgumentsMatch { get; set; }
    public string Url { get; set; } = "";
    public string Status { get; set; } = "unconfigured";
    public string Detail { get; set; } = "";
}
