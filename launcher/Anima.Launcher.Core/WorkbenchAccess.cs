using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json;

namespace Anima.Launcher.Core;

public sealed record WorkbenchAccess(string InstanceId, bool LocalRead, bool LocalWrite, bool LocalOnly,
    bool Online, bool CanGenerate, bool CanShutdown)
{
    // Ownership survives a busy interval. CanShutdown also requires an idle observation.
    public bool HasShutdownControl { get; init; } = CanShutdown;
}

public sealed class WorkbenchRecoveryException(string message, Exception? cause = null) : IOException(message, cause);

public sealed partial class ServiceManager
{
    /// <summary>The tray and the Services page must observe the same atomic idle guard.</summary>
    public async Task StopOwnedServicesWhenIdleAsync(LauncherConfig config, CancellationToken ct)
    {
        if (IsOwnedRunning("WebUI"))
        {
            var result = await StopWorkbenchWhenIdleAsync(config, ct);
            if (result != IdleShutdownResult.Stopped) throw new IdleShutdownException(result);
            if (IsOwnedRunning("WebUI")) throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
        }
        await StopOwnedAsync("ComfyUI", ct);
    }

    public static bool SupportsLocalWorkbench(LauncherConfig config) =>
        Path.IsPathFullyQualified(config.AppRoot) && File.Exists(Path.Combine(config.AppRoot, "anima_webui", "generation_environment.py"));

    private static bool HasWorkbenchCapabilities(JsonElement health)
    {
        var capabilities = health.GetProperty("capabilities");
        var local = capabilities.GetProperty("local_read").GetBoolean();
        var writable = capabilities.GetProperty("local_write").GetBoolean();
        var online = capabilities.GetProperty("environment_reachable").GetBoolean();
        var generate = capabilities.GetProperty("generate").GetBoolean();
        var localOnly = health.GetProperty("local_only").GetBoolean();
        var idle = capabilities.GetProperty("idle_shutdown").GetBoolean();
        var supportsShutdown = health.GetProperty("idle_shutdown_supported").GetBoolean();
        return IsWorkbenchHealth(health)
            && Guid.TryParseExact(health.GetProperty("instance_id").GetString(), "N", out _)
            && health.GetProperty("pid").GetInt32() > 0
            && Path.IsPathFullyQualified(health.GetProperty("python_executable").GetString()!)
            && (!local || Guid.TryParseExact(health.GetProperty("library_id").GetString(), "N", out _))
            && (!writable || local) && (!generate || online && writable)
            && (!localOnly || !online)
            && (online ? health.GetProperty("environment_id").GetString() is { Length: > 0 }
                && health.GetProperty("environment_pid").GetInt32() > 0
                && health.GetProperty("environment_started").GetInt64() > 0
                && Path.IsPathFullyQualified(health.GetProperty("environment_root").GetString()!)
                : health.GetProperty("environment_id").ValueKind == JsonValueKind.Null)
            && (!idle || supportsShutdown);
    }

    private static bool SameWorkbenchInstance(JsonElement first, JsonElement second, int listener) =>
        first.GetProperty("pid").GetInt32() == listener && second.GetProperty("pid").GetInt32() == listener
        && first.GetProperty("instance_id").GetString() == second.GetProperty("instance_id").GetString()
        && first.GetProperty("library_id").GetString() == second.GetProperty("library_id").GetString()
        && CreativeId(first) == CreativeId(second);

    private static string? CreativeId(JsonElement health) =>
        health.TryGetProperty("creative_id", out var id) ? id.GetString() : null;

    private static long Started(OwnedProcess listener) =>
        new DateTime(listener.StartTimeUtcTicks, DateTimeKind.Utc).ToFileTimeUtc();

    private static void AddEnvironmentArguments(List<string> args, LauncherConfig config, OwnedProcess listener)
    {
        args.AddRange(["--comfy-root", config.ComfyRoot, "--comfy-pid", listener.Pid.ToString(CultureInfo.InvariantCulture),
            "--comfy-started", Started(listener).ToString(CultureInfo.InvariantCulture)]);
    }

    private static bool EnvironmentMatches(JsonElement health, LauncherConfig config, OwnedProcess listener) =>
        health.GetProperty("environment_pid").GetInt32() == listener.Pid
        && health.GetProperty("environment_started").GetInt64() == Started(listener)
        && SameExecutable(health.GetProperty("environment_root").GetString()!, config.ComfyRoot);

    /// <summary>Two observations identify the same process and incarnation. Ownership is a separate check.</summary>
    public async Task<WorkbenchAccess> InspectWorkbenchAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        if (!SupportsLocalWorkbench(config)) throw new IOException("此版本没有本机工作台能力声明，请用配套启动器打开。");
        var expected = config.Clone();
        if (ExternalWorkbench.UsesIsolatedRuntime(config)) expected.Python = ExternalWorkbench.ExpectedPython(config, manifest, stateDir);
        var before = await ReadComfyProcessIdentity(expected, await FindPortOwner(config.WebPort, ct), ct);
        if (before.Process is null || !ComfyProcessIdentityMatches(expected, before.Process, before.Process, before.Launcher, before.Launcher))
            throw new PortConflictException(config.WebPort);
        var first = await Json(config.WebUrl + "/api/launcher-health", ct);
        if (!IsOurWebUi(first, config)) throw new PortConflictException(config.WebPort);
        var ownership = await FindWebUiOwnerAsync(before.Process, ct);
        if (ownership is null && !await ProcessCommandLineMatchesAsync(before.Process.Pid, config.AppRoot, ct))
            throw new PortConflictException(config.WebPort);
        var latest = await Json(config.WebUrl + "/api/launcher-health", ct);
        var after = await ReadComfyProcessIdentity(expected, await FindPortOwner(config.WebPort, ct), ct);
        if (latest is not { } health || !IsOurWebUi(health, config)
            || !ComfyProcessIdentityMatches(expected, before.Process, after.Process, before.Launcher, after.Launcher)
            || !SameExecutable(health.GetProperty("python_executable").GetString()!, expected.Python)
            || !SameWorkbenchInstance(first!.Value, health, before.Process.Pid))
            throw new PortConflictException(config.WebPort);
        var capabilities = health.GetProperty("capabilities");
        var online = capabilities.GetProperty("environment_reachable").GetBoolean();
        if (online)
        {
            var comparison = await InspectComfyReuseAsync(config, ct);
            if (comparison?.Listener is not { } listener || !EnvironmentMatches(health, config, listener))
                throw new IOException("工作台连接的生成环境与当前选择不符。已保留原窗口与任务，请核对目录及服务状态。");
        }
        var control = health.GetProperty("idle_shutdown_supported").GetBoolean()
            && !string.IsNullOrEmpty(ownership?.Record.ShutdownToken);
        return new(health.GetProperty("instance_id").GetString()!, capabilities.GetProperty("local_read").GetBoolean(),
            capabilities.GetProperty("local_write").GetBoolean(), health.GetProperty("local_only").GetBoolean(),
            online, capabilities.GetProperty("generate").GetBoolean(),
            control && capabilities.GetProperty("idle_shutdown").GetBoolean()) { HasShutdownControl = control };
    }

    private static List<string> LocalWorkbenchArguments(LauncherConfig config)
    {
        var args = WebUiArguments(config, null, new Dictionary<string, string>());
        args.Add("--local-only");
        return args;
    }

    /// <summary>Never launches or provisions ComfyUI and never requires a generation grant.</summary>
    public async Task<WorkbenchAccess> StartLocalWorkbenchAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        config.Validate(validateArguments: false);
        RuntimePolicies.ValidateWorkbenchDirectory(config.AppRoot);
        ExternalWorkbench.ValidateDataDirectory(config);
        WorkbenchDataPair.ValidateLaunch(config);
        if (string.IsNullOrWhiteSpace(config.DataDir)) throw new InvalidDataException("尚未选择工作台资料目录。");
        if (!SupportsLocalWorkbench(config)) throw new IOException("当前版本不支持独立打开本机资料，请保留现有工作台并核对版本。");
        if (!await PortOpen(config.WebPort, ct))
        {
            using var lease = await EnvironmentOperationLease.AcquireAsync(
                ExternalWorkbench.RuntimeRoot(stateDir, config.ComfyRoot), true, ct);
            // Another window may have finished starting while this one waited.
            if (await PortOpen(config.WebPort, ct))
                return await InspectWorkbenchAsync(config, manifest, ct);
            var python = await ExternalWorkbench.LocalPythonAsync(config, manifest, stateDir, ct);
            var args = LocalWorkbenchArguments(config);
            var token = Convert.ToHexString(RandomNumberGenerator.GetBytes(16)).ToLowerInvariant();
            args.AddRange(["--shutdown-token", token]);
            var environment = IsolatedWorkbenchEnvironment();
            StudioCredentialEnvironment.BindFromCredentialManager(environment);
            var started = await StartProcess(python, args, config.AppRoot, "WebUI", ct, environment, token,
                preserveOnFailure: true);
            await Ready(config.WebUrl + "/api/launcher-health", started.Process, ct, "WebUI", started.Log.Path);
        }
        var access = await InspectWorkbenchAsync(config, manifest, ct);
        log(access.Online ? "已核对并打开现有工作台。" : "本机工作台已打开，生成环境未连接。");
        return access;
    }
}
