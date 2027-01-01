using System.Diagnostics;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Contracts;
using Anima.Launcher.ComfyUI;

namespace Anima.Launcher.Core;

public static class Commands
{
    public static readonly TimeSpan DefaultTimeout = TimeSpan.FromMinutes(30);
    public static ProcessStartInfo Info(string exe, IEnumerable<string> args, string cwd, IDictionary<string, string>? env = null)
    {
        var info = new ProcessStartInfo(exe) { WorkingDirectory = cwd, UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true, StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8 };
        foreach (var arg in args) info.ArgumentList.Add(arg);
        info.Environment["PYTHONUTF8"] = "1";
        info.Environment["PYTHONIOENCODING"] = "utf-8";
        info.Environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1";
        info.Environment["GIT_TERMINAL_PROMPT"] = "0";
        if (env is not null) foreach (var pair in env)
        {
            if (pair.Value is null) info.Environment.Remove(pair.Key);
            else info.Environment[pair.Key] = pair.Value;
        }
        // GIT_TERMINAL_PROMPT does not disable Git Credential Manager's GUI.
        // Installer commands must fail explicitly instead of waiting for a hidden login.
        info.Environment["GCM_INTERACTIVE"] = "never";
        NetworkPolicy.Apply(info);
        ImportedPython.BindPackageEnvironment(info);
        return info;
    }
    public static async Task<string> Run(string exe, IEnumerable<string> args, string cwd, Action<string>? log, CancellationToken ct, IDictionary<string, string>? env = null, TimeSpan? timeout = null, bool terminateOnFailure = true, bool allowBackgroundChildren = false)
    {
        ct.ThrowIfCancellationRequested();
        var info = Info(exe, args, cwd, env);
        if (OperatingSystem.IsWindows() && terminateOnFailure)
            return await CommandProcessLifetime.RunAsync(info, log, ct, timeout ?? DefaultTimeout, allowBackgroundChildren);
        // Software-update recovery explicitly preserves its bootstrap on failure.
        // It must not acquire a kill-on-close job even if this call is cancelled.
        using var process = new Process { StartInfo = info };
        var output = new StringBuilder();
        var errors = new StringBuilder();
        process.OutputDataReceived += (_, e) => { if (e.Data is not null) { lock (output) output.AppendLine(e.Data); log?.Invoke(DiagnosticRedaction.Text(e.Data)); } };
        process.ErrorDataReceived += (_, e) => { if (e.Data is not null) { lock (errors) { errors.AppendLine(e.Data); if (errors.Length > 65536) errors.Remove(0, errors.Length - 65536); } log?.Invoke(DiagnosticRedaction.Text(e.Data)); } };
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(timeout ?? DefaultTimeout);
        process.Start(); process.BeginOutputReadLine(); process.BeginErrorReadLine();
        try { await process.WaitForExitAsync(deadline.Token); process.WaitForExit(); }
        catch
        {
            if (terminateOnFailure) { try { process.Kill(true); await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5)); } catch { } }
            if (!ct.IsCancellationRequested && deadline.IsCancellationRequested) throw new TimeoutException($"{Path.GetFileName(exe)} 执行超时，{(terminateOnFailure ? "已终止" : "已保留进程，未强制结束")}；请查看日志确认是否长时间无输出。");
            throw;
        }
        if (process.ExitCode != 0)
        {
            throw new CommandFailureException(exe, process.ExitCode, output.ToString(), errors.ToString());
        }
        return output.ToString();
    }
    public static string? Find(string name)
    {
        foreach (var dir in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator))
        {
            try { var path = Path.Combine(dir.Trim('"'), name); if (File.Exists(path)) return path; } catch { }
        }
        return null;
    }
}

public sealed class PortConflictException(int port) : Exception($"端口 {port} 被其他程序或其他目录的实例占用，请修改端口后重试。") { public int Port { get; } = port; }
public sealed record OwnedProcess(int Pid, long StartTimeUtcTicks, string Executable, string Role, string? ShutdownToken = null)
{
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public LaunchOnlyBinding? LaunchOnly { get; init; }
}
public enum IdleShutdownResult { Stopped, Busy, Unsupported, MissingToken, IdentityMismatch, Failed }

public sealed class IdleShutdownException(IdleShutdownResult result) : IOException(result switch
{
    IdleShutdownResult.Busy => "工作台正在处理请求、任务或导出。请等待完成后重试。",
    IdleShutdownResult.Unsupported => "当前工作台无法确认安全停机能力。请在原版本中正常停止后重试。",
    IdleShutdownResult.MissingToken => "无法取得当前工作台的停机凭据。请用启动它的原程序正常停止后重试。",
    IdleShutdownResult.IdentityMismatch => "工作台进程或运行目录已变化，现有服务保持运行。请核对原实例后重试。",
    _ => "无法确认工作台已安全停止，未强制结束任何进程，请检查服务后重试。",
})
{
    public IdleShutdownResult Result { get; } = result;
}

public sealed partial class ServiceManager(string stateDir, Action<string> log, Downloads? workbenchDownloads = null,
    ILaunchPermissionStore? launchPermissions = null)
{
    private readonly List<Process> owned = [];
    private readonly List<OwnedProcess> records = [];
    private static readonly HttpClient Http = new(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false }) { Timeout = Timeout.InfiniteTimeSpan };
    public static async Task<JsonElement?> Json(string url, CancellationToken ct = default, TimeSpan? requestTimeout = null)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(requestTimeout ?? TimeSpan.FromSeconds(30));
        try { using var d = JsonDocument.Parse(await Http.GetStringAsync(url, deadline.Token)); return d.RootElement.Clone(); }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { throw new TimeoutException("本地服务响应超时，请查看服务日志后重试。"); }
        catch (OperationCanceledException) { throw; }
        catch { return null; }
    }
    public static async Task<bool> PortOpen(int port, CancellationToken ct = default)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(TimeSpan.FromSeconds(2));
        try { using var client = new TcpClient(); await client.ConnectAsync("127.0.0.1", port, deadline.Token); return true; }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
        catch (Exception error) when (error is OperationCanceledException or SocketException or IOException)
        {
            // A full accept queue also causes ConnectAsync to time out. Before treating a
            // service as stopped, check the OS snapshot with the caller's unexpired token.
            return await WindowsProcessInspection.HasLoopbackListenerAsync(port, ct);
        }
    }
    public static bool SameRoot(JsonElement stats, string root)
    {
        try
        {
            if (stats.ValueKind != JsonValueKind.Object || !stats.TryGetProperty("system", out var sys) || sys.ValueKind != JsonValueKind.Object || !sys.TryGetProperty("argv", out var argv) || argv.ValueKind != JsonValueKind.Array) return false;
            if (argv.GetArrayLength() == 0 || argv[0].ValueKind != JsonValueKind.String) return false;
            var text = argv[0].GetString();
            if (text is not null && Path.IsPathFullyQualified(text) && Path.GetFileName(text).Equals("main.py", StringComparison.OrdinalIgnoreCase))
                return Path.GetFullPath(text).Equals(Path.Combine(Path.GetFullPath(root), "main.py"), StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
        return false;
    }
    public static bool IsOurWebUi(JsonElement? health, LauncherConfig config)
    {
        try
        {
            if (health is null) return false;
            var value = health.Value;
            if (value.ValueKind != JsonValueKind.Object) return false;
            // Any missing or malformed field means the port belongs to something else.
            if (!value.TryGetProperty("app_dir", out var app) || app.ValueKind != JsonValueKind.String || app.GetString() is not { Length: > 0 } appDir) return false;
            if (!value.TryGetProperty("data_dir", out var data) || data.ValueKind != JsonValueKind.String || data.GetString() is not { Length: > 0 } dataDir) return false;
            if (!value.TryGetProperty("comfy_url", out var comfy) || comfy.ValueKind != JsonValueKind.String || comfy.GetString() is not { Length: > 0 } comfyUrl) return false;
            return Path.IsPathFullyQualified(appDir) && Path.IsPathFullyQualified(dataDir)
                && Path.IsPathFullyQualified(config.AppRoot) && Path.IsPathFullyQualified(config.DataDir)
                && Path.GetFullPath(appDir).Equals(Path.GetFullPath(config.AppRoot), StringComparison.OrdinalIgnoreCase)
                && Path.GetFullPath(dataDir).Equals(Path.GetFullPath(config.DataDir), StringComparison.OrdinalIgnoreCase)
                && comfyUrl.TrimEnd('/') == config.ComfyUrl
                && WorkbenchDataPair.Matches(value, config)
                && (!SupportsLocalWorkbench(config) || HasWorkbenchCapabilities(value));
        }
        catch { return false; }
    }
    /// <summary>One read-only snapshot for start paths and service status; null means stopped.</summary>
    public static async Task<ComfyArgumentComparison?> InspectComfyReuseAsync(LauncherConfig config, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        config.Validate();
        ComfyLaunchArguments.ValidatedOptions(config);
        if (!await PortOpen(config.ComfyPort, ct)) return null;
        var before = await ReadComfyProcessIdentity(config, await FindPortOwner(config.ComfyPort, ct), ct);
        JsonElement? stats;
        try { stats = await Json(config.ComfyUrl + "/system_stats", ct); }
        catch (TimeoutException)
        {
            if (!await PortOpen(config.ComfyPort, ct)) return null;
            throw;
        }
        if (stats is null)
        {
            // An external process can finish exiting between the TCP and HTTP probes.
            if (!await PortOpen(config.ComfyPort, ct)) return null;
            return new(false, false, "当前端口未返回可确认的 ComfyUI 状态。");
        }
        ComfyArgumentComparison comparison;
        if (config.ReadOnlyConnection)
        {
            // The external launcher owns its arguments. Keep both directory and process identity checks.
            var matches = SameRoot(stats.Value, config.ComfyRoot);
            if (!matches && stats.Value.TryGetProperty("system", out var system)
                && system.TryGetProperty("argv", out var arguments) && arguments.ValueKind == JsonValueKind.Array
                && arguments.GetArrayLength() > 0 && arguments[0].GetString() is { } main
                && !Path.IsPathFullyQualified(main) && Path.GetFileName(main).Equals("main.py", StringComparison.OrdinalIgnoreCase))
            {
                var paths = await Json(config.ComfyUrl + "/internal/folder_paths", ct);
                matches = paths is { ValueKind: JsonValueKind.Object } folders && folders.TryGetProperty("custom_nodes", out var roots)
                    && roots.ValueKind == JsonValueKind.Array && roots.EnumerateArray().Any(dir =>
                        dir.ValueKind == JsonValueKind.String && Path.IsPathFullyQualified(dir.GetString()!)
                        && SameExecutable(dir.GetString()!, Path.Combine(config.ComfyRoot, "custom_nodes")));
            }
            comparison = new(matches, matches, matches ? "" : "正在运行的 ComfyUI 与选定的目录不匹配。");
        }
        else comparison = ComfyLaunchArguments.Compare(stats.Value, config);
        if (!comparison.RootMatches) return comparison;
        var after = await ReadComfyProcessIdentity(config, await FindPortOwner(config.ComfyPort, ct), ct);
        if (!ComfyProcessIdentityMatches(config, before.Process, after.Process, before.Launcher, after.Launcher))
        {
            if (!await PortOpen(config.ComfyPort, ct)) return null;
            if (!comparison.Matches) return comparison;
            return new(true, false, "运行中的 ComfyUI 未使用所选 Python，或无法确认监听进程身份；需要停止对应服务后重试。启动器没有停止现有进程。\n期望 Python："
                + config.Python + "\n实际 Python：" + (after.Launcher?.Executable ?? after.Process?.Executable ?? "无法确认"));
        }
        return comparison with { Process = new(config.ComfyRoot, config.ComfyPort, after.Process!, after.Launcher) };
    }

    public static bool ComfyProcessIdentityMatches(LauncherConfig config, OwnedProcess? before, OwnedProcess? after,
        OwnedProcess? beforeLauncher = null, OwnedProcess? afterLauncher = null)
    {
        try
        {
            if (before is null || after is null || !SameProcessIdentity(before, after)) return false;
            if (SameExecutable(after.Executable, config.Python)) return true;
            // Windows venv python.exe is a redirector: the listening child runs the base
            // executable. Its still-live direct parent must be the selected venv launcher,
            // and cannot have been recycled after the child started.
            return beforeLauncher is not null && afterLauncher is not null && SameProcessIdentity(beforeLauncher, afterLauncher)
                && afterLauncher.StartTimeUtcTicks <= after.StartTimeUtcTicks
                && SameExecutable(afterLauncher.Executable, config.Python)
                && VenvBasePython(config.Python) is { } basePython && SameExecutable(after.Executable, basePython);
        }
        catch (Exception ex) when (ex is ArgumentException or NotSupportedException or PathTooLongException) { return false; }
    }

    private static bool SameExecutable(string left, string right) =>
        Path.GetFullPath(left).Equals(Path.GetFullPath(right), StringComparison.OrdinalIgnoreCase);

    private static string? VenvBasePython(string python)
    {
        try
        {
            var scripts = Path.GetDirectoryName(Path.GetFullPath(python))!;
            if (!Path.GetFileName(scripts).Equals("Scripts", StringComparison.OrdinalIgnoreCase)) return null;
            var cfg = Path.Combine(Path.GetDirectoryName(scripts)!, "pyvenv.cfg");
            if (!File.Exists(cfg)) return null;
            var home = File.ReadLines(cfg).Select(line => line.Split('=', 2))
                .FirstOrDefault(parts => parts.Length == 2 && parts[0].Trim().Equals("home", StringComparison.OrdinalIgnoreCase))?[1].Trim();
            return home is not null && Path.IsPathFullyQualified(home) ? Path.Combine(home, Path.GetFileName(python)) : null;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ArgumentException) { return null; }
    }

    private static async Task<(OwnedProcess? Process, OwnedProcess? Launcher)> ReadComfyProcessIdentity(LauncherConfig config, int pid, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var process = ReadProcessIdentity(pid, "ComfyUI");
        if (process is null || SameExecutable(process.Executable, config.Python)
            || VenvBasePython(config.Python) is not { } basePython || !SameExecutable(process.Executable, basePython)) return (process, null);
        var parent = await WindowsProcessInspection.FindParentProcessIdAsync(pid, ct, process.StartTimeUtcTicks);
        return (process, parent > 0 ? ReadProcessIdentity(parent, "ComfyUI launcher") : null);
    }

    private static OwnedProcess? ReadProcessIdentity(int pid, string role)
    {
        if (pid <= 0) return null;
        try
        {
            using var process = Process.GetProcessById(pid);
            return process.HasExited || process.MainModule?.FileName is not { Length: > 0 } executable ? null
                : new(pid, process.StartTime.ToUniversalTime().Ticks, executable, role);
        }
        catch { return null; }
    }

    /// <summary>Read-only preflight before starting or stopping any related service.</summary>
    public static async Task<bool> CheckComfyReuseAsync(LauncherConfig config, CancellationToken ct)
        => await CheckedComfyAsync(config, ct) is not null;

    private static async Task<ComfyArgumentComparison?> CheckedComfyAsync(LauncherConfig config, CancellationToken ct)
    {
        var comparison = await InspectComfyReuseAsync(config, ct);
        if (comparison is null) return null;
        if (!comparison.RootMatches) throw new PortConflictException(config.ComfyPort);
        if (!comparison.Matches) throw new ComfyArgumentsMismatchException(comparison.Detail);
        return comparison;
    }

    /// <summary>Ensure ComfyUI is reachable: reuse a matching external instance or start a managed one, then verify nodes and write resource bindings.</summary>
    public async Task<ServiceLogSession?> StartComfy(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct) =>
        (await StartComfySessionAsync(config, manifest, ct))?.Log;

    /// <summary>A newly launched service carries its exact owner for scoped cleanup. Reuse returns null.</summary>
    public async Task<(ServiceLogSession Log, OwnedProcess Owner)?> StartComfySessionAsync(
        LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        config = config.Clone();
        config.Validate();
        if (config.ReadOnlyConnection) _ = ExternalWorkbench.RuntimeRoot(stateDir, config.ComfyRoot);
        if (!config.ReadOnlyConnection)
            log(ResourceInspectionExtension.Ensure(config, await PortOpen(config.ComfyPort, ct)).Message);
        (ServiceLogSession Log, OwnedProcess Owner)? session = null;
        try
        {
            if (await CheckComfyReuseAsync(config, ct))
            {
                log("已核对并复用运行中的 ComfyUI。外部进程将保持由原启动器管理。");
            }
            else
            {
                // Optional compatibility patches are prepared by selected installation
                // features. Starting the core service never edits dormant plugins.
                var launch = config.ReadOnlyConnection ? await RequireLaunchAsync(config, ct) : null;
                IEnumerable<string> args = launch is null ? ComfyLaunchArguments.Build(config) : launch.Arguments;
                var env = launch is null ? PrepareRuntimeEnvironment(config) : ExternalLaunch.PrepareRuntime(launch);
                var binding = launch is null ? null : new LaunchOnlyBinding(launch.Root, config.ComfyPort, config.WebPort,
                    config.AppRoot, config.DataDir, launch.Arguments.Skip(2).ToArray());
                var started = await StartProcess(config.Python, args, config.ComfyRoot, "ComfyUI", ct, env, binding: binding);
                session = (started.Log, started.Owner);
                await Ready(config.ComfyUrl + "/system_stats", started.Process, ct, "ComfyUI", started.Log.Path);
                var active = await CheckedComfyAsync(config, ct);
                if (active is null || ComfyOwner(active) != started.Owner)
                    throw new IOException("新启动的 ComfyUI 已退出或监听进程发生变化，未接管其他服务。");
                if (binding is not null) await VerifyLaunchListenerAsync(started.Owner, ct);
            }
            var nodes = await Json(config.ComfyUrl + "/object_info", ct) ?? throw new IOException("ComfyUI 节点清单不可读取。");
            // Check the full core contract; selected optional capabilities receive
            // their additional checks in the installation completion probe.
            string[] core = ["UNETLoader", "CLIPLoader", "VAELoader", "KSampler", "KSamplerAdvanced", "VAEDecodeTiled", "EmptyLatentImage"];
            var missing = RuntimeCapabilities.StartupClasses(manifest).Concat(core).Distinct().Where(n => !nodes.TryGetProperty(n, out _)).ToArray();
            if (missing.Length > 0)
            {
                var detail = "缺少节点或导入失败：" + string.Join("、", missing);
                if (!config.ReadOnlyConnection) throw new InvalidOperationException(detail);
                log(detail);
            }
            var bindings = ResourceBindings(nodes);
            var resourceFile = ExternalWorkbench.ResourceBindingsFile(stateDir, config);
            JsonFile.Write(resourceFile, bindings);
            return session;
        }
        catch
        {
            if (session is { } launched) await RollbackBackendAsync(launched.Owner);
            throw;
        }
    }

    /// <summary>Ensure ComfyUI then start (or reuse) the Anima WebUI and verify it reports online.</summary>
    private async Task<LauncherConfig> WorkbenchInterpreterAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        ExternalWorkbench.RequireWorkbenchRuntime(config);
        if (!ExternalWorkbench.UsesIsolatedRuntime(config))
        {
            await WorkbenchDependencies.ValidateAsync(config, ct);
            return config;
        }
        using var fallback = workbenchDownloads is null ? new Downloads(engineOptions: new()
            { NetworkPolicyResolver = () => NetworkPolicySnapshot.Capture(config) }) : null;
        return await ExternalWorkbench.PrepareAsync(config, manifest, stateDir, workbenchDownloads ?? fallback!, log, ct);
    }

    private async Task VerifyWorkbenchBindingAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        if (SupportsLocalWorkbench(config))
        {
            await InspectWorkbenchAsync(config, manifest, ct);
            return;
        }
        if (!config.HasIsolatedWorkbench) return;
        var expected = config.Clone();
        expected.Python = ExternalWorkbench.ExpectedPython(config, manifest, stateDir);
        var before = await ReadComfyProcessIdentity(expected, await FindPortOwner(config.WebPort, ct), ct);
        var health = await Json(config.WebUrl + "/api/launcher-health", ct);
        var after = await ReadComfyProcessIdentity(expected, await FindPortOwner(config.WebPort, ct), ct);
        if (!IsOurWebUi(health, config) || !ComfyProcessIdentityMatches(expected, before.Process, after.Process, before.Launcher, after.Launcher))
            throw new IOException($"工作台端口 {config.WebPort} 的进程与本次独立 Python 不匹配。请关闭原工作台或更换工作台端口。");
    }

    public async Task StartWebUI(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct,
        WorkbenchSwitch? change = null)
    {
        config.Validate();
        ExternalWorkbench.ValidateDataDirectory(config);
        WorkbenchDataPair.ValidateLaunch(config);
        RuntimePolicies.ValidateWorkbenchDirectory(config.AppRoot);
        ExternalWorkbench.RequireWorkbenchRuntime(config);
        var supportsLocal = SupportsLocalWorkbench(config);
        var writer = await PreviousWriterAsync(change, config, manifest, ct);
        var existing = writer is null && supportsLocal && await PortOpen(config.WebPort, ct)
            ? await InspectWorkbenchAsync(config, manifest, ct) : null;
        var nodeDirectories = Inventory.ResolveNodeDirectories(config.ComfyRoot, SetupFeatures.SelectRuntime(manifest, []));
        OwnedProcess? startedBackend = null;
        var keepWorkbench = false;
        try
        {
            if (writer is not null)
                await AwaitFrozenWriterAsync(change!, writer.Instance, writer.Id,
                    (action, attempt, token) => SignalSwitchAsync(writer, action, attempt, token), ct);
            if (config.ReadOnlyConnection) startedBackend = (await StartComfySessionAsync(config, manifest, ct))?.Owner;
            var interpreter = writer is not null || !await PortOpen(config.WebPort, ct)
                ? await WorkbenchInterpreterAsync(config, manifest, ct) : null;
            if (!config.ReadOnlyConnection) startedBackend = (await StartComfySessionAsync(config, manifest, ct))?.Owner;
            if (!config.ReadOnlyConnection) await ModelMetadata.SynchronizePendingAsync(config, ct, log);
            var resourceFile = ExternalWorkbench.ResourceBindingsFile(stateDir, config);
            var source = supportsLocal ? (await InspectComfyReuseAsync(config, ct))?.Listener
                ?? throw new IOException("无法确认所选生成环境，已保留本机工作台。") : null;
            if (writer is not null)
            {
                // Only the acknowledged old writer may exit. Its ComfyUI process and
                // all independent clients stay alive, including when this start fails.
                var stopped = await RequestIdleShutdownAsync(writer.Config, null, ct, null, null, [writer.Owner.Record], writer);
                if (stopped != IdleShutdownResult.Stopped) throw new IdleShutdownException(stopped);
                writer.Released = true;
            }
            if (existing is { Online: false })
            {
                // Keep the local writer available until its replacement backend
                // has been proved. A busy, unknown or independently owned writer
                // must never be forcibly replaced to enable generation.
                var current = await InspectWorkbenchAsync(config, manifest, ct);
                if (current.InstanceId != existing.InstanceId) throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
                if (!current.Online)
                {
                    var stopped = await StopWorkbenchWhenIdleAsync(config, ct);
                    if (stopped != IdleShutdownResult.Stopped) throw new IdleShutdownException(stopped);
                }
            }
            if (await PortOpen(config.WebPort, ct))
            {
                var current = await Json(config.WebUrl + "/api/launcher-health", ct);
                if (!IsOurWebUi(current, config)) throw new PortConflictException(config.WebPort);
                WorkbenchDataPair.ValidateLaunch(config);
                log("复用已有 Anima WebUI。");
            }
            else
            {
                // A reused service does not need another package scan; a new process does,
                // including legacy installations whose frozen plan predates this contract.
                interpreter ??= await WorkbenchInterpreterAsync(config, manifest, ct);
                // Per-run token lets the launcher ask this instance to stop during a version
                // switch. Only payloads that implement the endpoint get the argument —
                // rolling back to an older snapshot must not crash its argparse.
                var supportsShutdown = SupportsShutdownEndpoint(config.AppRoot);
                var shutdownToken = supportsShutdown ? Convert.ToHexString(RandomNumberGenerator.GetBytes(16)).ToLowerInvariant() : null;
                var argv = WebUiArguments(config, resourceFile, nodeDirectories);
                if (source is not null) AddEnvironmentArguments(argv, config, source);
                if (shutdownToken is not null) { argv.Add("--shutdown-token"); argv.Add(shutdownToken); }
                // A legacy listener may already have accepted work before its readiness check fails.
                keepWorkbench = true;
                var environment = WorkbenchEnvironment(config);
                StudioCredentialEnvironment.BindFromCredentialManager(environment);
                var started = await StartProcess(interpreter.Python, argv, config.AppRoot, "WebUI", ct, environment, shutdownToken,
                    preserveOnFailure: true);
                await Ready(config.WebUrl + "/api/launcher-health", started.Process, ct, "WebUI", started.Log.Path);
            }
            await VerifyWorkbenchBindingAsync(config, manifest, ct);
            var status = await Json(config.WebUrl + "/api/status", ct);
            if (status is null || !status.Value.TryGetProperty("online", out var online) || !online.GetBoolean())
                throw new IOException("工作台已启动，但尚未连接 ComfyUI。可打开本机工作台继续浏览，或核对目录和启动器映射。");
            var canGenerate = true;
            if (supportsLocal)
            {
                var access = await InspectWorkbenchAsync(config, manifest, ct);
                if (!access.Online || access.InstanceId != status.Value.GetProperty("instance_id").GetString())
                    throw new IOException("工作台实例或生成环境已变化，未启动生成。请核对现有服务。");
                canGenerate = access.CanGenerate;
            }
            if (!config.ReadOnlyConnection) await ModelMetadata.ConfirmPendingAsync(config, ct, log);
            log(canGenerate ? "ComfyUI 与工作台已就绪。" : "本机工作台已连接，生成资源或存储仍需检查。");
        }
        catch
        {
            if (writer is { Released: false }) await ReleaseFrozenWriterAsync(writer);
            if (!keepWorkbench && startedBackend is not null) await RollbackBackendAsync(startedBackend);
            throw;
        }
    }

    public static List<string> WebUiArguments(LauncherConfig config, string? resourceFile, IReadOnlyDictionary<string, string> nodeDirectories)
    {
        WorkbenchDataPair.ValidateLaunch(config);
        var args = new List<string> { Path.Combine(config.AppRoot, "run.py"), "--host", "127.0.0.1", "--port", config.WebPort.ToString(), "--comfy-url", config.ComfyUrl, "--data-dir", config.DataDir, "--no-browser" };
        if (resourceFile is not null) args.AddRange(["--resource-paths", resourceFile]);
        if (nodeDirectories.TryGetValue(AnimaToolsDiscovery.NodeId, out var tools) && Directory.Exists(tools))
        {
            args.Add("--anima-tools-dir");
            args.Add(tools);
        }
        return args;
    }

    internal async Task<(List<string> Args, Dictionary<string, string> Environment)> UpdateWorkbenchLaunchAsync(
        LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var supportsLocal = SupportsLocalWorkbench(config);
        // A standalone workbench need not have a configured generation root.
        // Do not resolve nodes relative to the launcher or probe an unrelated port.
        if (supportsLocal && !Directory.Exists(config.ComfyRoot))
            return (LocalWorkbenchArguments(config), IsolatedWorkbenchEnvironment());
        var nodes = Inventory.ResolveNodeDirectories(config.ComfyRoot, manifest);
        var args = WebUiArguments(config, ExternalWorkbench.ResourceBindingsFile(stateDir, config), nodes);
        if (supportsLocal)
        {
            if ((await InspectComfyReuseAsync(config, ct))?.Listener is { } listener)
                AddEnvironmentArguments(args, config, listener);
            else args.Add("--local-only");
        }
        return (args, WorkbenchEnvironment(config));
    }

    /// <summary>
    /// Restore only the workbench during an update. ComfyUI's existing running or
    /// stopped state is preserved. A failed or cancelled startup retains the child
    /// and its ownership record for the coordinator's atomic idle-shutdown check.
    /// </summary>
    public async Task StartWebUIForSoftwareUpdateAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct)
    {
        config.Validate();
        ExternalWorkbench.ValidateDataDirectory(config);
        WorkbenchDataPair.ValidateLaunch(config);
        RuntimePolicies.ValidateWorkbenchDirectory(config.AppRoot);
        ct.ThrowIfCancellationRequested();
        if (!await PortOpen(config.WebPort, ct))
        {
            var interpreter = await WorkbenchInterpreterAsync(config, manifest, ct);
            var (args, environment) = await UpdateWorkbenchLaunchAsync(config, manifest, ct);
            var token = SupportsShutdownEndpoint(config.AppRoot) ? Convert.ToHexString(RandomNumberGenerator.GetBytes(16)).ToLowerInvariant() : null;
            if (token is not null) { args.Add("--shutdown-token"); args.Add(token); }
            StudioCredentialEnvironment.BindFromCredentialManager(environment);
            var started = await StartProcess(interpreter.Python, args, config.AppRoot, "WebUI", ct,
                environment, token, preserveOnFailure: true);
            await Ready(config.WebUrl + "/api/launcher-health", started.Process, ct, "WebUI", started.Log.Path);
        }
        var health = await Json(config.WebUrl + "/api/launcher-health", ct);
        if (!IsWorkbenchHealth(health) || !IsOurWebUi(health, config)) throw new PortConflictException(config.WebPort);
        WorkbenchDataPair.ValidateLaunch(config);
        await VerifyWorkbenchBindingAsync(config, manifest, ct);
        var status = await Json(config.WebUrl + "/api/status", ct);
        if (status is not { ValueKind: JsonValueKind.Object } value || !value.TryGetProperty("online", out var online)
            || online.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            throw new IOException("新版工作台的状态检查未通过；现有进程已保留，等待安全恢复。");
        log(online.ValueKind == JsonValueKind.True ? "工作台已就绪；ComfyUI 保持原状态。" : "工作台已就绪（ComfyUI 离线，未启动或停止其进程）。");
    }

    /// <summary>Child-process overrides only; never changes the launcher's or user's environment.</summary>
    public static Dictionary<string, string> BuildRuntimeEnvironment(LauncherConfig config, bool hasManagedMarker = false)
    {
        var env = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        // Imported environments retain their existing cache and LoRA Manager settings.
        if (!config.ManagedComfy && !hasManagedMarker) return env;
        env["LORA_MANAGER_PORTABLE"] = "1";
        // Legacy configurations did not choose a runtime volume. Preserve their defaults.
        if (string.IsNullOrWhiteSpace(config.RuntimeRoot)) return env;
        var runtime = Path.GetFullPath(config.RuntimeRoot.Trim().Trim('"'));
        var cache = Path.Combine(runtime, "cache");
        var huggingFace = Path.Combine(cache, "huggingface");
        var hub = Path.Combine(huggingFace, "hub");
        env["HF_HOME"] = huggingFace;
        env["HF_HUB_CACHE"] = hub;
        env["HUGGINGFACE_HUB_CACHE"] = hub;
        env["TRANSFORMERS_CACHE"] = hub;
        env["HF_ASSETS_CACHE"] = Path.Combine(huggingFace, "assets");
        env["HF_XET_CACHE"] = Path.Combine(huggingFace, "xet");
        env["TORCH_HOME"] = Path.Combine(cache, "torch");
        env["TORCH_EXTENSIONS_DIR"] = Path.Combine(cache, "torch", "extensions");
        env["TORCHINDUCTOR_CACHE_DIR"] = Path.Combine(cache, "torch", "inductor");
        env["TRITON_CACHE_DIR"] = Path.Combine(cache, "triton");
        env["CUDA_CACHE_PATH"] = Path.Combine(cache, "cuda");
        env["XDG_CACHE_HOME"] = cache;
        env["PIP_CACHE_DIR"] = Path.Combine(cache, "pip");
        env["UV_CACHE_DIR"] = Path.Combine(cache, "uv");
        env["TEMP"] = env["TMP"] = env["TMPDIR"] = Path.Combine(runtime, "temp");
        return env;
    }

    private static Dictionary<string, string> IsolatedWorkbenchEnvironment() =>
        new() { ["PYTHONHOME"] = "", ["PYTHONPATH"] = "", ["PYTHONNOUSERSITE"] = "1", ["PYTHONDONTWRITEBYTECODE"] = "1" };

    private static Dictionary<string, string> WorkbenchEnvironment(LauncherConfig config) =>
        ExternalWorkbench.UsesIsolatedRuntime(config) ? IsolatedWorkbenchEnvironment() : PrepareRuntimeEnvironment(config);

    private static Dictionary<string, string> PrepareRuntimeEnvironment(LauncherConfig config)
    {
        var env = BuildRuntimeEnvironment(config, File.Exists(Path.Combine(config.ComfyRoot, ".anima-revision.json")));
        // Python tempfile may fall back to the system drive when its configured
        // directory does not exist. Create cache/temp roots before bootstrapping.
        foreach (var path in env.Where(pair => pair.Key != "LORA_MANAGER_PORTABLE").Select(pair => pair.Value).Distinct(StringComparer.OrdinalIgnoreCase))
            Directory.CreateDirectory(path);
        return env;
    }

    /// <summary>Startup rollback is coordinated by StartWebUI, preserving a usable local writer.</summary>
    public Task Start(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct) =>
        StartWebUI(config, manifest, ct);
    public static Dictionary<string, string> ResourceBindings(JsonElement nodes)
    {
        var bindings = new Dictionary<string, string>();
        (string Node, string Input, string Name)[] resources = [
            ("UNETLoader", "unet_name", "anima-base-v1.0.safetensors"),
            ("UNETLoader", "unet_name", "krea2_turbo_int8_convrot.safetensors"),
            ("UNETLoader", "unet_name", "moss_image_sft_int8_convrot.safetensors"),
            ("UNETLoader", "unet_name", "moss_image_base_int8_convrot.safetensors"),
            ("CLIPLoader", "clip_name", "qwen3.5_9b_w4a8_gptq.safetensors"),
            ("VAELoader", "vae_name", "flux2-vae_small.safetensors"),
            ("CLIPLoader", "clip_name", "qwen_3_06b_base.safetensors"),
            ("CLIPLoader", "clip_name", "qwen3vl_4b_fp8_scaled.safetensors"),
            ("VAELoader", "vae_name", "qwen_image_vae.safetensors"),
            ("UNETLoader", "unet_name", "seedvr2_3b_int8_convrot.safetensors"),
            ("VAELoader", "vae_name", "ema_vae_fp16.safetensors")
        ];
        if (nodes.ValueKind != JsonValueKind.Object) return bindings;
        foreach (var item in resources)
        {
            string[] values = [];
            if (nodes.TryGetProperty(item.Node, out var node) && node.ValueKind == JsonValueKind.Object && node.TryGetProperty("input", out var input) && input.ValueKind == JsonValueKind.Object && input.TryGetProperty("required", out var fields) && fields.ValueKind == JsonValueKind.Object && fields.TryGetProperty(item.Input, out var choices) && choices.ValueKind == JsonValueKind.Array && choices.GetArrayLength() > 0)
            {
                if (choices[0].ValueKind == JsonValueKind.Array) values = choices[0].EnumerateArray().Where(x => x.ValueKind == JsonValueKind.String).Select(x => x.GetString()!).ToArray();
                else if (choices.GetArrayLength() > 1 && choices[1].ValueKind == JsonValueKind.Object && choices[1].TryGetProperty("options", out var options) && options.ValueKind == JsonValueKind.Array) values = options.EnumerateArray().Where(x => x.ValueKind == JsonValueKind.String).Select(x => x.GetString()!).ToArray();
            }
            // ComfyUI validates combo inputs against the original option string.
            values = values.Distinct(StringComparer.Ordinal).ToArray();
            var exact = values.FirstOrDefault(value => value.Equals(item.Name, StringComparison.OrdinalIgnoreCase));
            var matches = values.Where(value => Path.GetFileName(value.Replace('\\', '/')).Equals(item.Name, StringComparison.OrdinalIgnoreCase)).ToArray();
            if (exact is not null) bindings[item.Name] = exact;
            else if (matches.Length == 1) bindings[item.Name] = matches[0];
            else if (matches.Length == 0 && item.Name == "ema_vae_fp16.safetensors")
            {
                // The model manifest declares this historical name for the same
                // verified SeedVR2 VAE. Bind its real ComfyUI path so an imported
                // installation works without renaming a user's existing model.
                const string alias = "seedvr2_ema_vae_fp16.safetensors";
                var aliasExact = values.FirstOrDefault(value => value.Equals(alias, StringComparison.OrdinalIgnoreCase));
                var aliases = values.Where(value => Path.GetFileName(value.Replace('\\', '/')).Equals(alias, StringComparison.OrdinalIgnoreCase)).ToArray();
                if (aliasExact is not null) bindings[item.Name] = aliasExact;
                else if (aliases.Length == 1) bindings[item.Name] = aliases[0];
            }
            // Missing or ambiguous resources belong in the workbench's resource checks.
            // They must not prevent opening the workbench to configure another model.
        }
        return bindings;
    }
    private async Task<(Process Process, ServiceLogSession Log, OwnedProcess Owner)> StartProcess(string exe, IEnumerable<string> args, string cwd, string role, CancellationToken ct, IDictionary<string, string>? env = null, string? shutdownToken = null, bool preserveOnFailure = false, LaunchOnlyBinding? binding = null)
    {
        var candidates = ServiceLogCandidates(stateDir, role);
        var output = await Commands.Run(exe, ["-I", "-S", "-B", "-c", ServiceBootstrap, JsonSerializer.Serialize(candidates),
            JsonSerializer.Serialize(new[] { exe }.Concat(args)), cwd], cwd, null, ct, env, terminateOnFailure: !preserveOnFailure, allowBackgroundChildren: true);
        var result = JsonSerializer.Deserialize<ServiceBootstrapResult>(output, JsonFile.Options) ?? throw new InvalidDataException("服务引导未返回启动结果。");
        if (result.Path is null) throw new IOException($"{role} 无法创建或打开服务日志，启动已停止。请检查以下路径的写入权限与占用情况：\n" + string.Join("\n", result.OpenErrors));
        if (!candidates.Contains(result.Path, StringComparer.Ordinal) || result.StartOffset < 0) throw new InvalidDataException("服务引导返回了无效的日志位置。");
        var session = new ServiceLogSession(result.Path, result.StartOffset);
        RecordServiceLog(role, session);
        if (result.StartError is not null) throw new IOException($"{role} 进程启动失败：{result.StartError}。日志：{session.Path}");
        if (result.Pid <= 0) throw new InvalidDataException("服务引导未返回进程号。");
        Process? process = null;
        long started;
        try
        {
            process = Process.GetProcessById(result.Pid);
            started = process.StartTime.ToUniversalTime().Ticks;
            if (process.HasExited) throw StartupFailure(process, role, session.Path);
        }
        catch (Exception ex)
        {
            var failure = StartupFailure(process, role, session.Path, ex);
            if (!preserveOnFailure && process is not null) Stop(process);
            process?.Dispose();
            throw failure;
        }
        string module;
        try { module = process.MainModule?.FileName ?? exe; } catch { module = exe; }
        // The child may exit while its module is inspected; never re-read StartTime
        // outside the startup guard and replace the useful service failure with a runtime error.
        var owner = new OwnedProcess(process.Id, started, module, role, shutdownToken) { LaunchOnly = binding };
        owned.Add(process);
        records.Add(owner);
        try
        {
            Save();
            if (result.OpenErrors.Length > 0) log($"{role} 已改用备用日志：{session.Path}。原日志无法写入：{result.OpenErrors[0]}");
            log($"{role} 已启动；日志：{session.Path}");
            return (process, session, owner);
        }
        catch
        {
            if (!preserveOnFailure) await RollbackBackendAsync(owner);
            throw;
        }
    }
    private static IOException StartupFailure(Process? process, string role, string logPath, Exception? cause = null)
    {
        var exit = "";
        // GetProcessById attaches to the bootstrap child. Once it exits, Windows/.NET
        // may know it exited without retaining an exit code for this Process object.
        try { if (process is not null) exit = $"，退出码 {process.ExitCode}"; }
        catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception) { }
        return new IOException($"{role} 服务启动失败{exit}；请查看日志：{logPath}。", cause);
    }
    private static async Task Ready(string url, Process process, CancellationToken ct, string role, string logPath)
    {
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromMinutes(6));
        try
        {
            while (true)
            {
                timeout.Token.ThrowIfCancellationRequested();
                if (process.HasExited) throw StartupFailure(process, role, logPath);
                // A slow first request may happen while custom nodes load. The overall
                // startup deadline, rather than a single HTTP request, controls readiness.
                try { if (await Json(url, timeout.Token) is not null) return; }
                catch (TimeoutException) { }
                await Task.Delay(750, timeout.Token);
            }
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { throw new TimeoutException($"{role} 在 6 分钟内未就绪，请查看服务日志：{logPath}"); }
    }
    public void RecoverOwned()
    {
        var path = Path.Combine(stateDir, "processes.json");
        if (!File.Exists(path)) return;
        OwnedProcess[] saved;
        try { saved = JsonFile.ReadStrict<OwnedProcess[]>(path); }
        catch (Exception ex) when (ex is JsonException or InvalidDataException or IOException or UnauthorizedAccessException)
        {
            // A damaged ownership file must never make the launcher unusable or
            // authorize stopping a process. Keep the evidence and recover no owners.
            var backup = path + ".corrupt-" + DateTime.UtcNow.ToString("yyyyMMddHHmmssfff") + "-" + Guid.NewGuid().ToString("N")[..8];
            try { File.Move(path, backup); log("进程恢复记录损坏，已备份：" + backup); }
            catch { log("进程恢复记录不可读取，已跳过所有权恢复：" + path); }
            return;
        }
        // A PID can be reused. For one incarnation, never let row order
        // decide whether a busy workbench is eligible for a backend kill.
        var instances = saved.Where(r => r is { Pid: > 0, StartTimeUtcTicks: > 0 })
            .GroupBy(r => (r.Pid, r.StartTimeUtcTicks));
        foreach (var instance in instances)
        {
            var record = instance.First();
            if (records.Any(r => r.Pid == record.Pid)) continue;
            // Compare repeated bindings by value, including the launch argument array.
            if (instance.Count() > 1 && instance.DistinctBy(r => JsonSerializer.Serialize(r, JsonFile.Options)).Skip(1).Any()
                || record.Role is not ("ComfyUI" or "WebUI") || string.IsNullOrWhiteSpace(record.Executable)
                || record.Role == "ComfyUI" && !string.IsNullOrEmpty(record.ShutdownToken)
                || record.Role == "WebUI" && record.LaunchOnly is not null)
            {
                log($"进程 {record.Pid} 的恢复记录无效或存在冲突，未接管该进程。请核对正在运行的服务。");
                continue;
            }
            try
            {
                var process = Process.GetProcessById(record.Pid);
                if (process.StartTime.ToUniversalTime().Ticks == record.StartTimeUtcTicks && string.Equals(process.MainModule?.FileName, record.Executable, StringComparison.OrdinalIgnoreCase)) { owned.Add(process); records.Add(record); }
                else process.Dispose();
            }
            catch { }
        }
    }
    private void Save()
    {
        records.RemoveAll(r => !owned.Any(p => p.Id == r.Pid && !p.HasExited));
        JsonFile.Write(Path.Combine(stateDir, "processes.json"), records.ToArray());
    }
    private static bool Stop(Process p)
    {
        try { if (p.HasExited) return true; p.Kill(true); return p.WaitForExit(5000); }
        catch { try { return p.HasExited; } catch { return false; } }
    }
    // A concurrent launch can add other processes while this one is checking its nodes.
    // Rollback receives the one record issued by this launch, never a list difference.
    private async Task RollbackBackendAsync(OwnedProcess record)
    {
        if (record.Role != "ComfyUI") return;
        try
        {
            if (record.LaunchOnly is { } launch && RunningOwned().Contains(record))
            {
                // Before the first listener exists, this failed launch cannot have accepted a queue.
                if (await PortOpen(launch.Port)) await CheckLaunchOnlyStopAsync(record, default);
                else if (!ProcessStillMatches(record)) throw new IOException("启动身份已变化。");
            }
            await StopProcessesAsync([record], CancellationToken.None);
        }
        catch (Exception error)
        {
            log("未能确认本次启动的 ComfyUI 已安全停止，请核对服务及所属记录。" + error.Message);
        }
    }
    /// <summary>True when a service with this role ("ComfyUI" or "WebUI") is currently owned and running.</summary>
    public bool IsOwnedRunning(string role) => records.Where(r => r.Role == role).Any(r => owned.Any(p => p.Id == r.Pid && !p.HasExited));

    public OwnedProcess[] RunningOwned() => records.Where(record =>
        owned.Any(process => process.Id == record.Pid && !process.HasExited)).ToArray();

    public async Task StopStartedServicesAsync(LauncherConfig config, IEnumerable<OwnedProcess> started)
    {
        var selected = started.ToHashSet();
        var web = RunningOwned().Where(record => record.Role == "WebUI" && selected.Contains(record)).ToArray();
        if (web.Length > 0)
        {
            var result = await RequestIdleShutdownAsync(config, null, CancellationToken.None, null, null, web);
            if (result != IdleShutdownResult.Stopped) throw new IdleShutdownException(result);
            if (web.Any(ProcessStillMatches)) throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
        }
        var backends = RunningOwned().Where(r => r.Role == "ComfyUI" && selected.Contains(r)).Reverse().ToArray();
        foreach (var record in backends.Where(r => r.LaunchOnly is not null))
            await CheckLaunchOnlyStopAsync(record, default);
        if (backends.Length > 0) await StopProcessesAsync(backends, CancellationToken.None);
    }

    /// <summary>True when the payload's server.py implements /api/launcher-shutdown.</summary>
    public static bool SupportsShutdownEndpoint(string appRoot)
    {
        try { return File.ReadAllText(Path.Combine(appRoot, "anima_webui", "server.py")).Contains("launcher-shutdown"); }
        catch { return false; }
    }

    /// <summary>Reported app kind string of our workbench on /api/launcher-health.</summary>
    public const string WorkbenchAppName = "anima-random-studio";

    /// <summary>True when the health payload identifies our workbench app.</summary>
    public static bool IsWorkbenchHealth(JsonElement? health)
    {
        try { return health is { } value && value.ValueKind == JsonValueKind.Object && value.TryGetProperty("app", out var app) && app.GetString() == WorkbenchAppName; }
        catch { return false; }
    }

    private static bool SupportsIdleShutdown(JsonElement? health, string appRoot)
    {
        if (health is { } value && value.TryGetProperty("idle_shutdown_supported", out var supported))
            return supported.ValueKind == JsonValueKind.True;
        // Release 1.1.0 predates the capability flag but already implements the
        // atomic guard. This fallback is only used for the proven local snapshot.
        try
        {
            return File.ReadAllText(Path.Combine(appRoot, "anima_webui", "server.py")).Contains("await manager.begin_idle_shutdown()", StringComparison.Ordinal)
                && File.ReadAllText(Path.Combine(appRoot, "anima_webui", "runner.py")).Contains("async def begin_idle_shutdown(", StringComparison.Ordinal);
        }
        catch { return false; }
    }

    /// <summary>
    /// Atomically asks a proven, owned snapshot to stop only while idle. Refusal,
    /// missing credentials, unsupported old servers and network failures never
    /// authorize terminating the process. Optional deadlines support bounded callers.
    /// </summary>
    public Task<IdleShutdownResult> TryStopWebUiWhenIdleAsync(LauncherConfig config, string versionsRoot,
        CancellationToken ct = default, TimeSpan? requestTimeout = null, TimeSpan? exitTimeout = null) =>
        RequestIdleShutdownAsync(config, versionsRoot, ct, requestTimeout, exitTimeout);

    public Task<IdleShutdownResult> StopWorkbenchWhenIdleAsync(LauncherConfig config, CancellationToken ct, string? instanceId = null) =>
        RequestIdleShutdownAsync(config, null, ct, null, null, instanceId: instanceId);

    /// <summary>A failed transition can undo only the writer it started. Never select another data pair while that process is alive.</summary>
    public async Task<IdleShutdownResult> StopNewWorkbenchWhenIdleAsync(LauncherConfig candidate, string versionsRoot,
        IReadOnlyList<OwnedProcess> previousOwners, CancellationToken ct)
    {
        var created = RunningOwned().Where(record => record.Role == "WebUI"
            && !previousOwners.Any(previous => SameProcessIdentity(record, previous))).ToArray();
        var result = await RequestIdleShutdownAsync(candidate, versionsRoot, ct, null, null, created);
        if (result == IdleShutdownResult.Stopped && created.Any(ProcessStillMatches))
            return IdleShutdownResult.Failed;
        return result;
    }

    private async Task<IdleShutdownResult> RequestIdleShutdownAsync(LauncherConfig config, string? versionsRoot,
        CancellationToken ct, TimeSpan? requestTimeout, TimeSpan? exitTimeout, OwnedProcess[]? expected = null,
        FrozenWriter? writer = null, string? instanceId = null)
    {
        ct.ThrowIfCancellationRequested();
        if (!await PortOpen(config.WebPort, ct)) return writer is null ? IdleShutdownResult.Stopped : IdleShutdownResult.IdentityMismatch;
        if (versionsRoot is not null && !PathUnder(versionsRoot, config.AppRoot)) return IdleShutdownResult.IdentityMismatch;
        var health = await Json(config.WebUrl + "/api/launcher-health", ct);
        if (!IsWorkbenchHealth(health) || !IsOurWebUi(health, config)) return IdleShutdownResult.IdentityMismatch;
        if (instanceId is not null && (!health!.Value.TryGetProperty("instance_id", out var current)
            || current.GetString() != instanceId)) return IdleShutdownResult.IdentityMismatch;
        var pid = await FindPortOwner(config.WebPort, ct);
        if (pid <= 0) return writer is null && !await PortOpen(config.WebPort, ct) ? IdleShutdownResult.Stopped : IdleShutdownResult.IdentityMismatch;
        try
        {
            using var process = Process.GetProcessById(pid);
            // Keep the original native process handle through the shutdown wait.
            // A reused PID must never change which process we observe for exit.
            _ = process.SafeHandle;
            var identity = new OwnedProcess(pid, process.StartTime.ToUniversalTime().Ticks, process.MainModule!.FileName!, "WebUI");
            var ownership = await FindWebUiOwnerAsync(identity, ct);
            var record = ownership?.Record;
            if (string.IsNullOrEmpty(record?.ShutdownToken)) return IdleShutdownResult.MissingToken;
            if (expected is not null && !expected.Contains(record)) return IdleShutdownResult.IdentityMismatch;
            if (!SupportsIdleShutdown(health, config.AppRoot)) return IdleShutdownResult.Unsupported;
            var latest = await Json(config.WebUrl + "/api/launcher-health", ct);
            if (!IsWorkbenchHealth(latest) || !IsOurWebUi(latest, config)
                || !SupportsIdleShutdown(latest, config.AppRoot)
                || SupportsLocalWorkbench(config) && !SameWorkbenchInstance(health!.Value, latest!.Value, pid)
                || await FindPortOwner(config.WebPort, ct) != pid || !await WebUiOwnerStillMatchesAsync(ownership!, ct))
                return IdleShutdownResult.IdentityMismatch;
            if (writer is not null && (pid != writer.Owner.Listener.Pid
                || latest!.Value.GetProperty("instance_id").GetString() != writer.Instance
                || latest.Value.GetProperty("switch_id").GetString() != writer.Id
                || latest.Value.GetProperty("switch_status").GetString() != "ready"))
                return IdleShutdownResult.IdentityMismatch;
            if (SupportsLocalWorkbench(config) && !latest!.Value.GetProperty("capabilities").GetProperty("idle_shutdown").GetBoolean())
                return IdleShutdownResult.Busy;
            // The workbench checks again atomically if work starts after this observation.
            ct.ThrowIfCancellationRequested();
            using (var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct))
            {
                deadline.CancelAfter(requestTimeout ?? TimeSpan.FromSeconds(10));
                try
                {
                    var payload = writer is null ? JsonSerializer.Serialize(new { token = record.ShutdownToken })
                        : JsonSerializer.Serialize(new { token = record.ShutdownToken, instance_id = writer.Instance, switch_id = writer.Id });
                    using var body = new StringContent(payload, Encoding.UTF8, "application/json");
                    using var response = await Http.PostAsync(config.WebUrl + "/api/launcher-shutdown", body, deadline.Token);
                    if (response.StatusCode == System.Net.HttpStatusCode.Conflict) return IdleShutdownResult.Busy;
                    if (response.StatusCode is System.Net.HttpStatusCode.NotFound or System.Net.HttpStatusCode.MethodNotAllowed)
                        return IdleShutdownResult.Unsupported;
                    if (response.StatusCode is System.Net.HttpStatusCode.Forbidden or System.Net.HttpStatusCode.Unauthorized)
                        return IdleShutdownResult.Failed;
                    // A success, lost response or server cleanup error may all be
                    // followed by exit. Observe the original process, never kill it.
                }
                catch (OperationCanceledException) when (ct.IsCancellationRequested) { throw; }
                catch (Exception ex) when (ex is HttpRequestException or OperationCanceledException or IOException) { }
            }
            var result = await ObserveIdleShutdownExitAsync(process, config.WebPort,
                exitTimeout ?? TimeSpan.FromSeconds(10), ct);
            if (result != IdleShutdownResult.Failed) await ForgetExitedWebUiOwnerAsync(ownership!, ct);
            if (result == IdleShutdownResult.Stopped)
            {
                log($"工作台进程 {pid} 已空闲停机。");
            }
            else if (result == IdleShutdownResult.IdentityMismatch)
                log($"工作台原进程 {pid} 已退出，但端口 {config.WebPort} 仍有服务监听，未停止其他进程。");
            else log($"工作台进程 {pid} 未在退出期限内停止，未强制结束进程。");
            return result;
        }
        catch (OperationCanceledException) { throw; }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception or IOException)
        {
            log("工作台安全停机未完成：" + ex.Message);
            return IdleShutdownResult.Failed;
        }
    }

    private static async Task<IdleShutdownResult> ObserveIdleShutdownExitAsync(Process process, int webPort,
        TimeSpan exitTimeout, CancellationToken ct)
    {
        // Wait on the proven process, including exit before event registration.
        // Re-querying its PID between HasExited checks races with normal exit and
        // incorrectly treats an already-exited process as an identity mismatch.
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(exitTimeout);
        try { await process.WaitForExitAsync(deadline.Token); }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { return IdleShutdownResult.Failed; }
        ct.ThrowIfCancellationRequested();
        return await PortOpen(webPort, ct) ? IdleShutdownResult.IdentityMismatch : IdleShutdownResult.Stopped;
    }

    /// <summary>
    /// Switch a bundled workbench while retaining the pre-update running state.
    /// This method never writes launcher configuration and never force-stops work.
    /// </summary>
    public async Task SwitchWorkbenchWhenIdleAsync(LauncherConfig previous, LauncherConfig target, RuntimeManifest manifest,
        string versionsRoot, bool workbenchWasRunning, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        if (!File.Exists(Path.Combine(target.AppRoot, "run.py"))) throw new IOException("目标工作台版本资源不存在。");
        ValidateWorkbenchHandover(target);
        if (workbenchWasRunning) ValidateInstalledWorkbench(target.AppRoot);
        var running = await PortOpen(previous.WebPort, ct);
        if (!workbenchWasRunning)
        {
            // A service started after the update snapshot belongs to a newer
            // user action; do not silently stop it or change its configuration.
            if (running) throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
            await SelectWorkbenchDataAsync(previous, target, manifest, ct, stoppedForUpdate: true);
            return;
        }
        if (running)
        {
            var health = await Json(previous.WebUrl + "/api/launcher-health", ct);
            if (!IsWorkbenchHealth(health)) throw new IdleShutdownException(IdleShutdownResult.IdentityMismatch);
            if (!IsOurWebUi(health, target))
            {
                var stopped = await TryStopWebUiWhenIdleAsync(previous, versionsRoot, ct);
                if (stopped != IdleShutdownResult.Stopped) throw new IdleShutdownException(stopped);
            }
        }
        if (!await PortOpen(target.WebPort, ct))
            await SelectWorkbenchDataAsync(previous, target, manifest, ct);
        await StartWebUIForSoftwareUpdateAsync(target, manifest, ct);
    }

    /// <summary>Ordinary shutdown observes the same owner, token and idle guard as upgrades.</summary>
    public async Task<bool> TryStopWebUiAsync(LauncherConfig config, string versionsRoot, CancellationToken ct = default) =>
        await TryStopWebUiWhenIdleAsync(config, versionsRoot, ct) == IdleShutdownResult.Stopped;

    public static bool SameProcessIdentity(OwnedProcess recorded, OwnedProcess current) =>
        recorded.Pid > 0 && recorded.Pid == current.Pid && recorded.StartTimeUtcTicks > 0
        && recorded.StartTimeUtcTicks == current.StartTimeUtcTicks
        && !string.IsNullOrWhiteSpace(recorded.Executable)
        && string.Equals(recorded.Executable, current.Executable, StringComparison.OrdinalIgnoreCase);

    private sealed record WebUiOwner(OwnedProcess Record, OwnedProcess Listener, OwnedProcess? Parent);

    // Parent snapshots must come from the listener's direct OS parent, never an
    // executable-name search. Keep the persisted launcher identity/token unchanged
    // so records saved by older versions also work with Windows venv redirectors.
    internal static bool WebUiOwnerMatches(OwnedProcess record, OwnedProcess? before, OwnedProcess? after,
        OwnedProcess? beforeParent = null, OwnedProcess? afterParent = null)
    {
        try
        {
            if (record.Role != "WebUI" || before is null || after is null || !SameProcessIdentity(before, after)) return false;
            if (SameProcessIdentity(record, after)) return true;
            return beforeParent is not null && afterParent is not null
                && SameProcessIdentity(record, beforeParent) && SameProcessIdentity(record, afterParent)
                && record.StartTimeUtcTicks <= after.StartTimeUtcTicks
                && VenvBasePython(record.Executable) is { } basePython && SameExecutable(after.Executable, basePython);
        }
        catch (Exception ex) when (ex is ArgumentException or NotSupportedException or PathTooLongException) { return false; }
    }

    private static async Task<OwnedProcess?> ReadWebUiParentAsync(OwnedProcess listener, CancellationToken ct)
    {
        var parentPid = await WindowsProcessInspection.FindParentProcessIdAsync(listener.Pid, ct, listener.StartTimeUtcTicks);
        return parentPid > 0 ? ReadProcessIdentity(parentPid, "WebUI launcher") : null;
    }

    private async Task<WebUiOwner?> FindWebUiOwnerAsync(OwnedProcess listener, CancellationToken ct)
    {
        var direct = records.SingleOrDefault(record => WebUiOwnerMatches(record, listener, listener));
        if (direct is not null) return new(direct, listener, null);
        var parent = await ReadWebUiParentAsync(listener, ct);
        var owner = records.SingleOrDefault(record => WebUiOwnerMatches(record, listener, listener, parent, parent));
        return owner is null ? null : new(owner, listener, parent);
    }

    private static async Task<bool> WebUiOwnerStillMatchesAsync(WebUiOwner owner, CancellationToken ct)
    {
        var parent = owner.Parent is null ? null : await ReadWebUiParentAsync(owner.Listener, ct);
        var listener = ReadProcessIdentity(owner.Listener.Pid, "WebUI");
        return WebUiOwnerMatches(owner.Record, owner.Listener, listener, owner.Parent, parent);
    }

    private async Task ForgetExitedWebUiOwnerAsync(WebUiOwner owner, CancellationToken ct)
    {
        // Observe the original owned Process handle. The port belongs to the child,
        // but processes.json and the stop-all list still identify the venv parent.
        var process = owned.SingleOrDefault(item => item.Id == owner.Record.Pid);
        if (process is not null && !process.HasExited)
        {
            try { await process.WaitForExitAsync(ct).WaitAsync(TimeSpan.FromSeconds(2), ct); }
            catch (TimeoutException)
            {
                log($"工作台已退出，但启动进程 {owner.Record.Pid} 尚未退出，保留其所有权记录。");
                return;
            }
        }
        ForgetOwned(owner.Record.Pid);
    }

    private static bool ProcessStillMatches(OwnedProcess identity)
    {
        try
        {
            using var current = Process.GetProcessById(identity.Pid);
            return !current.HasExited && SameProcessIdentity(identity,
                new(current.Id, current.StartTime.ToUniversalTime().Ticks, current.MainModule!.FileName!, "WebUI"));
        }
        catch { return false; }
    }

    private void ForgetOwned(int pid)
    {
        foreach (var process in owned.Where(p => p.Id == pid).ToArray()) { owned.Remove(process); process.Dispose(); }
        records.RemoveAll(r => r.Pid == pid);
        Save();
    }

    private static bool PathUnder(string root, string path)
    {
        try
        {
            var fullRoot = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            return Path.GetFullPath(path).StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    /// <summary>True when PID's command line launches run.py from the given app dir (any interpreter).</summary>
    public static async Task<bool> ProcessCommandLineMatchesAsync(int pid, string appDir, CancellationToken ct = default)
    {
        var commandLine = await ProcessCommandLine(pid, ct);
        return RuntimePolicies.CommandLineMatchesSnapshot(commandLine, appDir);
    }

    /// <summary>Read-only process inspection for environment update guards; never grants ownership.</summary>
    public static Task<string?> ReadProcessCommandLineAsync(int pid, CancellationToken ct = default) => ProcessCommandLine(pid, ct);

    /// <summary>Process command line via WMIC (absent on some newer Windows) with a PowerShell fallback.</summary>
    private static async Task<string?> ProcessCommandLine(int pid, CancellationToken ct)
    {
        foreach (var (exe, args, prefix) in new (string, string[], string)[]
        {
            ("wmic.exe", ["process", "where", $"processid={pid}", "get", "commandline", "/format:list"], "CommandLine="),
            ("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", $"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"], ""),
        })
        {
            var path = Commands.Find(exe);
            if (path is null) continue;
            try
            {
                var output = await Commands.Run(path, args, Environment.CurrentDirectory, null, ct, timeout: TimeSpan.FromSeconds(10));
                var text = output.Trim();
                if (text.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)) text = text[prefix.Length..].Trim();
                if (text.Length > 0) return text;
            }
            catch (OperationCanceledException) { throw; }
            catch { }
        }
        return null;
    }

    /// <summary>Owning PID of a 127.0.0.1 LISTEN socket on <paramref name="port"/>; 0 when unknown.</summary>
    private static Task<int> FindPortOwner(int port, CancellationToken ct) => WindowsProcessInspection.FindLoopbackListenerAsync(port, ct);

    private OwnedProcess? ComfyOwner(ComfyArgumentComparison comparison)
    {
        if (comparison is not { RootMatches: true, Process: { } verified }) return null;
        var expected = verified.Launcher ?? verified.Listener;
        return RunningOwned().SingleOrDefault(record => record.Role == "ComfyUI" && SameProcessIdentity(record, expected));
    }

    public bool OwnsComfy(ComfyArgumentComparison comparison) => ComfyOwner(comparison) is not null;

    /// <summary>Only stop the instance displayed when the service action was requested.</summary>
    public async Task StopComfyAsync(LauncherConfig config, ComfyArgumentComparison displayed, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        var record = ComfyOwner(displayed) ?? throw new IOException("此 ComfyUI 不由启动器管理，未停止任何服务。");
        await CheckLaunchOnlyStopAsync(record, ct);
        var current = await InspectComfyReuseAsync(config.Clone(), ct);
        if (current is null || current.Process != displayed.Process || ComfyOwner(current) != record)
            throw new IOException("所选 ComfyUI 的监听进程或环境已变化，未停止任何服务。请刷新状态后重试。");
        await StopProcessesAsync([record], ct);
        log("已停止所选的 ComfyUI。其他环境保持运行。");
    }

    /// <summary>Keep the UI responsive while waiting for owned processes to exit.</summary>
    public async Task StopOwnedAsync(string? role = null, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        var selected = RunningOwned().Where(r => role is null || role == r.Role).ToArray();
        foreach (var record in selected.Where(r => r.LaunchOnly is not null))
            await CheckLaunchOnlyStopAsync(record, ct);
        await StopProcessesAsync(selected, ct);
        log("已停止启动器拥有的" + (role ?? "全部服务") + "；外部服务保持运行。");
    }

    private async Task StopProcessesAsync(OwnedProcess[] selected, CancellationToken ct)
    {
        var failed = new List<int>();
        try
        {
            foreach (var record in selected)
            {
                ct.ThrowIfCancellationRequested();
                var id = record.Pid;
                try
                {
                    var p = owned.SingleOrDefault(item => item.Id == id && !item.HasExited);
                    if (p is null) continue;
                    _ = p.SafeHandle;
                    if (p.StartTime.ToUniversalTime().Ticks != record.StartTimeUtcTicks ||
                        !string.Equals(p.MainModule?.FileName, record.Executable, StringComparison.OrdinalIgnoreCase))
                        throw new IOException("进程身份已变化。");
                    ct.ThrowIfCancellationRequested();
                    p.Kill(entireProcessTree: true);
                    await p.WaitForExitAsync(ct).WaitAsync(TimeSpan.FromSeconds(5), ct);
                    owned.Remove(p);
                    p.Dispose();
                }
                catch (OperationCanceledException) { throw; }
                catch { failed.Add(id); }
            }
        }
        finally { Save(); }
        if (failed.Count > 0) throw new IOException($"服务未能在 5 秒内停止，进程 {string.Join(", ", failed)} 的所有权已保留，请重试或查看日志。");
    }

    /// <summary>Stop only the managed processes of one role; external services are never touched.</summary>
    public void StopOwned(string role)
    {
        if (records.Any(r => r.LaunchOnly is not null && r.Role == role))
        {
            Task.Run(() => StopOwnedAsync(role)).GetAwaiter().GetResult();
            return;
        }
        var pids = records.Where(r => r.Role == role).Select(r => r.Pid).ToHashSet();
        var failed = new List<int>();
        foreach (var p in owned.Where(p => pids.Contains(p.Id)).ToArray())
        {
            if (Stop(p)) { owned.Remove(p); p.Dispose(); }
            else failed.Add(p.Id);
        }
        Save();
        if (failed.Count > 0) throw new IOException($"{role} 未能在 5 秒内停止，进程 {string.Join(", ", failed)} 的所有权已保留，请重试或查看日志。");
        log($"已停止启动器拥有的 {role}；外部服务保持运行。");
    }
    public void StopOwned()
    {
        if (records.Any(r => r.LaunchOnly is not null))
        {
            Task.Run(() => StopOwnedAsync()).GetAwaiter().GetResult();
            return;
        }
        var failed = new List<int>();
        foreach (var p in owned.ToArray())
        {
            if (Stop(p)) { owned.Remove(p); p.Dispose(); }
            else failed.Add(p.Id);
        }
        Save();
        if (failed.Count > 0) throw new IOException($"部分服务未能在 5 秒内停止，进程 {string.Join(", ", failed)} 的所有权已保留，请重试或查看日志。");
        log("已停止启动器拥有的服务；外部服务保持运行。");
    }
}
