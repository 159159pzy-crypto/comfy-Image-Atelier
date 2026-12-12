using System.Text.Json;
using Anima.Launcher.ComfyUI;
using Anima.Launcher.Contracts;
using Anima.Launcher.Domain;

namespace Anima.Launcher.Core;

public sealed record LaunchOnlyBinding(string Root, int Port, int WebPort, string AppRoot, string DataDir, string[] Arguments);

public sealed partial class ServiceManager
{
    public static LaunchRequest CreateLaunchRequest(LauncherConfig config)
    {
        config.Validate();
        if (!config.ReadOnlyConnection)
            throw new InvalidOperationException("仅启动权限只适用于只读接入的已有环境。");
        ExternalWorkbench.ValidateDataDirectory(config);
        var options = ComfyLaunchArguments.ValidatedOptions(config);
        return ExternalLaunch.Review(config.ComfyRoot, config.Python, config.RuntimeRoot, config.ComfyPort,
            options, ComfyLaunchArguments.SupportedOptions(config.ComfyRoot), ComfyLaunchArguments.Format);
    }

    public static string GetLaunchPreview(LauncherConfig config) => CreateLaunchRequest(config).Preview;

    private ILaunchPermissionStore LaunchPermissions => launchPermissions
        ?? throw new InvalidOperationException("仅启动授权记录暂不可用。请先用原启动器运行后只读连接。");

    private LaunchRequest CheckedRequest(LauncherConfig config)
    {
        var request = CreateLaunchRequest(config);
        if (!SameExecutable(config.RuntimeRoot, ExternalWorkbench.RuntimeRoot(stateDir, config.ComfyRoot)))
            throw new InvalidDataException("所选启动目录与当前工坊的独立运行目录不符，请重新检查导入设置。");
        return request;
    }

    // A listener only suppresses the prompt. StartComfy still verifies the live
    // process before reuse and rechecks the grant before creating a new process.
    public async Task<LaunchRequest?> PendingLaunchRequestAsync(LauncherConfig config, CancellationToken ct)
    {
        var snapshot = config.Clone();
        if (!snapshot.ReadOnlyConnection || await WindowsProcessInspection.HasLoopbackListenerAsync(snapshot.ComfyPort, ct))
            return null;
        var request = await Task.Run(() => CheckedRequest(snapshot), ct);
        return await LaunchPermissions.IsGrantedAsync(request.Identity, ct) ? null : request;
    }

    public async Task<bool> IsLaunchGrantedAsync(LauncherConfig config, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        if (launchPermissions is null || !config.ReadOnlyConnection) return false;
        try
        {
            var snapshot = config.Clone();
            var request = await Task.Run(() => CheckedRequest(snapshot), ct);
            return await launchPermissions.IsGrantedAsync(request.Identity, ct);
        }
        catch (Exception ex) when (ex is InvalidOperationException or InvalidDataException or IOException or UnauthorizedAccessException or ArgumentException)
        { return false; }
    }

    public async Task GrantLaunchAsync(LauncherConfig config, LaunchRequest reviewed, CancellationToken ct = default)
    {
        var snapshot = config.Clone();
        var current = await Task.Run(() => CheckedRequest(snapshot), ct);
        if (current.Identity != reviewed.Identity || current.Preview != reviewed.Preview)
            throw new InvalidOperationException("目录、解释器、节点或启动参数已变化，请重新核对并授权。");
        await LaunchPermissions.GrantAsync(current.Identity, ct);
        log("已允许启动所选 ComfyUI，环境维护权限保持只读。");
    }

    public async Task RevokeLaunchAsync(LauncherConfig config, CancellationToken ct = default)
    {
        var snapshot = config.Clone();
        var request = await Task.Run(() => CheckedRequest(snapshot), ct);
        await LaunchPermissions.RevokeAsync(request.Identity, ct);
        log("已撤销仅启动权限。已运行的服务保持原状。");
    }

    internal async Task<LaunchRequest> RequireLaunchAsync(LauncherConfig config, CancellationToken ct)
    {
        if (launchPermissions is not null)
        {
            var request = await Task.Run(() => CheckedRequest(config), ct);
            if (await launchPermissions.IsGrantedAsync(request.Identity, ct)) return request;
        }
        throw new IOException($"此环境尚未运行。请用原启动器启动后只读连接，或确认「仅允许启动」后重试。地址 {config.ComfyUrl}");
    }

    public Task<InstallationPlan> ReviewConnectionAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct) =>
        ExternalWorkbench.ReviewConnectionAsync(config.Clone(), manifest, stateDir, ct, launchPermissions);

    public async Task ConnectOrStartAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        if (!config.ReadOnlyConnection) throw new InvalidOperationException("此操作只适用于只读接入。");
        if (!await CheckComfyReuseAsync(config, ct)) await StartComfy(config, manifest, ct);
    }

    private static async Task VerifyLaunchListenerAsync(OwnedProcess record, CancellationToken ct)
    {
        var binding = record.LaunchOnly ?? throw new InvalidDataException("缺少启动身份。");
        var config = new LauncherConfig { ComfyRoot = binding.Root, Python = record.Executable,
            ComfyPort = binding.Port, WebPort = binding.WebPort, ExternalEnvironmentMode = "readOnly" };
        config.Validate();
        var before = await ReadComfyProcessIdentity(config, await FindPortOwner(binding.Port, ct), ct);
        var stats = await Json(config.ComfyUrl + "/system_stats", ct, TimeSpan.FromSeconds(5));
        var after = await ReadComfyProcessIdentity(config, await FindPortOwner(binding.Port, ct), ct);
        if (record.Role != "ComfyUI" || !ProcessStillMatches(record)
            || !ComfyProcessIdentityMatches(config, before.Process, after.Process, before.Launcher, after.Launcher)
            || !SameProcessIdentity(record, after.Launcher ?? after.Process!)
            || stats is null || !SameRoot(stats.Value, binding.Root)
            || !stats.Value.GetProperty("system").GetProperty("argv").EnumerateArray().Select(a => a.GetString()).SequenceEqual(binding.Arguments))
            throw new IOException("无法再次确认所启动的 ComfyUI 进程、端口与参数，服务保持原状。");
    }

    private static async Task CheckLaunchOnlyStopAsync(OwnedProcess record, CancellationToken ct)
    {
        if (record.LaunchOnly is not { } binding) return;
        await VerifyLaunchListenerAsync(record, ct);
        var webRunning = await PortOpen(binding.WebPort, ct);
        JsonElement? batch = null;
        if (webRunning)
        {
            var config = new LauncherConfig { AppRoot = binding.AppRoot, DataDir = binding.DataDir,
                WebPort = binding.WebPort, ComfyPort = binding.Port };
            var health = await Json(config.WebUrl + "/api/launcher-health", ct, TimeSpan.FromSeconds(5));
            if (!IsWorkbenchHealth(health) || !IsOurWebUi(health, config))
                throw new IOException("无法确认工作台身份，保留已启动的服务。");
            batch = await Json(config.WebUrl + "/api/batches/current", ct, TimeSpan.FromSeconds(5));
        }
        var queue = await Json($"http://127.0.0.1:{binding.Port}/queue", ct, TimeSpan.FromSeconds(5));
        var issue = FeaturePreparation.QueueIssue(true, queue, webRunning, batch);
        if (issue.Length != 0) throw new IOException(issue);
        await VerifyLaunchListenerAsync(record, ct);
    }
}
