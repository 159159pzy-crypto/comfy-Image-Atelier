using System.Text.Json;
using Anima.Launcher.Core;
using Anima.Launcher.Infrastructure;

internal static partial class Acceptance
{
    private static async Task Import(LauncherConfig config, string state, RuntimeManifest runtime, CancellationToken ct, bool nodesOnly = false)
    {
        var cfg = config.Clone();
        cfg.ExternalEnvironmentMode = "readOnly";
        cfg.RuntimeRoot = ExternalWorkbench.RuntimeRoot(state, cfg.ComfyRoot);
        using var catalog = new LauncherCatalog(state);
        await catalog.InitializeAsync(ct);
        var services = new ServiceManager(state, Console.WriteLine, launchPermissions: catalog);
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Console.WriteLine(request.Preview);
        if (Directory.Exists(Path.Combine(cfg.ComfyRoot, "custom_nodes", "ComfyUI-Manager")))
            Check(request.SkippedNodes.Contains("ComfyUI-Manager") && !request.Arguments.Contains("ComfyUI-Manager"),
                "Manager and its pre-start maintenance were excluded");
        try
        {
            await services.StartComfy(cfg, runtime, ct);
            throw new Exception("Unapproved launch was allowed.");
        }
        catch (IOException ex) when (ex.Message.Contains("仅允许启动")) { Check(true, "no grant, no ComfyUI launch"); }
        try
        {
            await services.GrantLaunchAsync(cfg, request, ct);
            var preview = await services.ReviewConnectionAsync(cfg, runtime, ct);
            Check(preview.Purpose == "external-connection" && !await ServiceManager.PortOpen(cfg.ComfyPort, ct),
                "offline review did not start Python");
            await services.ConnectOrStartAsync(cfg, runtime, ct);
            Check(await ServiceManager.CheckComfyReuseAsync(cfg, ct), "verified process and /system_stats");
            var nodes = await ServiceManager.Json(cfg.ComfyUrl + "/object_info", ct);
            Check(nodes is { } n && n.TryGetProperty("KSampler", out _), "core node inventory");
            if (request.LoraCopy is { } lora)
                Check(nodes is { } live && live.TryGetProperty("Lora Loader (LoraManager)", out _)
                    && !request.Arguments.Contains("ComfyUI-Lora-Manager"), "isolated LoRA loader " + lora.Alias);
            var plan = await services.ReviewConnectionAsync(cfg, runtime, ct);
            Check(plan.DependencyReviewIssues.Any(s => s.Contains("CPU")), "CPU backend identified");
            if (nodesOnly)
            {
                await services.RevokeLaunchAsync(cfg, ct);
                return;
            }
            await services.StartWebUI(cfg, runtime, ct);
            Check(ServiceManager.IsOurWebUi(await ServiceManager.Json(cfg.WebUrl + "/api/launcher-health", ct), cfg),
                "bound workbench identity");
            var manifests = Path.Combine(cfg.AppRoot, "launcher", "manifests");
            var models = JsonFile.Read<ModelManifest>(Path.Combine(manifests, "model-manifest.json"));
            var profiles = JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifests, "model-profiles.json"));
            var report = await ExternalWorkbench.VerifyAndSaveConnectionAsync(cfg, Path.Combine(state, "launcher.json"),
                async token =>
                {
                    using var check = new SetupRuntimeReadiness();
                    return await check.CheckAsync(cfg, runtime, models, profiles, [], token, Console.WriteLine,
                        cfg.RuntimeRoot, features: ["base"]);
                }, ct);
            Check(report.RequiredReady, $"workbench connected; {report.ConfigurationIssues.Length} items pending configuration");
            var second = new ServiceManager(Path.Combine(state, "second-client"), Console.WriteLine);
            await second.StartComfy(cfg, runtime, ct);
            Check(second.RunningOwned().Length == 0, "a second client cannot take ownership");
            await second.StopOwnedAsync(ct: ct);
            Check(await ServiceManager.CheckComfyReuseAsync(cfg, ct), "external process survived");
            await services.RevokeLaunchAsync(cfg, ct);
            Check(!await services.IsLaunchGrantedAsync(cfg, ct), "permission revoked");
            var resumed = new ServiceManager(state, Console.WriteLine, launchPermissions: catalog);
            resumed.RecoverOwned();
            Check(resumed.IsOwnedRunning("ComfyUI"), "recovered exact owner");
            await resumed.StopOwnedAsync(ct: ct);
            Check(!await ServiceManager.PortOpen(cfg.ComfyPort, ct) && !await ServiceManager.PortOpen(cfg.WebPort, ct),
                "stopped only owned, idle processes after identity checks");
        }
        finally
        {
            if (services.RunningOwned().Length > 0) await services.StopOwnedAsync(ct: CancellationToken.None);
        }
    }

    private static async Task Repair(LauncherConfig config, string state, RuntimeManifest runtime, CancellationToken ct)
    {
        var receipt = Path.Combine(state, "frozen-plan.json");
        var plan = new InstallationPlan(JsonSerializer.Serialize(config, JsonFile.Options), config.ComfyRoot, config.RuntimeRoot,
            "anima", false, 0, 0, 0, [])
        {
            ResolvedRuntime = runtime with { Nodes = [] }, ExternalRepairBackupId = Guid.NewGuid().ToString("N")
        };
        JsonFile.Write(receipt, plan);
        var reviewed = await ExternalRepairBackup.ReviewSpaceAsync(plan, new([], []), ct);
        Check(reviewed.CanInstall, "repair disk review " + reviewed.Issues.Last().Message);
        using var cancel = CancellationTokenSource.CreateLinkedTokenSource(ct);
        try
        {
            await ExternalRepairBackup.EnsureAsync(plan, [], [], _ => cancel.Cancel(), cancel.Token);
            throw new Exception("Expected canceled backup");
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { Check(true, "canceled before first backup file"); }
        var resumed = JsonFile.Read<InstallationPlan>(receipt);
        var backup = await ExternalRepairBackup.EnsureAsync(resumed, [], [], Console.WriteLine, ct);
        Check(File.Exists(Path.Combine(backup, "manifest.json")) && File.Exists(Path.Combine(backup, "恢复说明.txt")),
            "recovered frozen plan and backed up independent Python");
        Check(await ExternalRepairBackup.EnsureAsync(resumed, [], [], Console.WriteLine, ct) == backup, "verified reusable backup");
        Check(ResourceInspectionExtension.Ensure(config, false) is { Available: true, Changed: true }, "repaired bundled node");
        Check(ResourceInspectionExtension.Ensure(config, false) is { Available: true, Changed: false }, "idempotent node repair");
    }
}
