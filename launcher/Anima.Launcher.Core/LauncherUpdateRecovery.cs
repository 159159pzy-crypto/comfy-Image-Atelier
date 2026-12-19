using System.Text.Json;

namespace Anima.Launcher.Core;

public sealed partial class LauncherUpdateCoordinator
{
    // A pre-pair --recover-update can immediately open the root, even when the
    // candidate failed before saving launcher.json. Neither a restored config
    // nor an apparently idle port proves which copy is allowed to be written.
    private async Task<(LauncherUpdateState State, bool ReviewAccess)> RestoreDataSelectionAsync(
        UpdateTransaction transaction, string configPath)
    {
        string? CurrentText()
        {
            try { return File.ReadAllText(configPath); }
            catch (FileNotFoundException) { return null; }
        }
        RequirePrevious(Store.Load(), transaction);
        var observed = CurrentText();
        // Preparing the verifier and reconciling the databases can both take
        // time. Never publish over a replacement config or active package.
        LauncherUpdateState Recheck()
        {
            var state = Store.Load();
            RequirePrevious(state, transaction);
            if (CurrentText() != observed)
                throw new IOException("恢复期间启动器配置已变化，已保留当前配置。请核对后重试。");
            return state;
        }

        var target = RuntimePolicies.NormalizeUpdateConfig(transaction.PreviousConfig, Store.StateDirectory);
        var review = NeedsAccessReview(transaction.PreviousConfig, target);
        ServiceManager.ValidateStoredSelection(target);
        var managed = HasPairDirectory(target);
        bool RecoveryGeneration(LauncherConfig config) =>
            WorkbenchDataPair.RecoverySupported(config, transaction.Previous.Version, Store.StateDirectory);
        var currentGeneration = managed && RecoveryGeneration(target);
        if (transaction.PreviousConfigText is { } text)
        {
            var saved = EffectiveConfig(text, target, out var savedNeedsReview);
            review |= savedNeedsReview;
            ServiceManager.ValidateStoredSelection(saved);
            // On a subsequent launch the exact persisted config wins. Never
            // switch a second, unrelated library to reconcile differing drafts.
            if (!SameConnection(saved, target) || managed && RecoveryGeneration(saved) != currentGeneration)
                throw new InvalidDataException("更新前保存的配置与运行中的工作台不一致。请保留完整资料并核对目录、端口和环境。");
        }

        var running = await CheckLiveWorkbenchAsync(target, observed, transaction.WorkbenchWasRunning, managed);
        if (managed && !running)
        {
            if (recoveryBundle is null)
                throw new IOException("请从新版启动器重试恢复，以核对与上一版本配套的资料。");
            var bundle = recoveryBundle();
            Recheck();
            using var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(8));
            await new ServiceManager(Store.StateDirectory, log).RestoreWorkbenchDataAsync(
                target, bundle.AppRoot, bundle.Runtime, transaction.Previous.Version, currentGeneration, deadline.Token);
        }
        WorkbenchDataPair.ValidateLaunch(target);
        if (managed)
        {
            if (RecoveryGeneration(target) != currentGeneration)
                throw new InvalidDataException("恢复期间上一版本工作台已发生变化，请核对安装包后再重试。");
            WorkbenchDataPair.ValidateSelection(target);
        }
        return (Recheck(), review);
    }

    private static bool HasPairDirectory(LauncherConfig config)
    {
        FileAttributes attributes;
        try { attributes = File.GetAttributes(Path.GetDirectoryName(WorkbenchDataPair.Pointer(config))!); }
        catch (Exception ex) when (ex is FileNotFoundException or DirectoryNotFoundException) { return false; }
        if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != FileAttributes.Directory)
            throw new InvalidDataException("工作台资料配对目录损坏或指向其他位置。请保留完整资料，核对后再重试。");
        return true;
    }

    private static readonly JsonSerializerOptions RecoveryOptions = new(JsonFile.Options) { AllowDuplicateProperties = false };

    private static bool NeedsAccessReview(LauncherConfig original, LauncherConfig effective) =>
        original.ExternalEnvironmentMode is null && (effective.ReadOnlyConnection
            || original.InstallPending && RuntimePolicies.MissingEnvironmentDecision(original));

    private LauncherConfig EffectiveConfig(string text, LauncherConfig previous, out bool review)
    {
        try
        {
            var config = JsonSerializer.Deserialize<LauncherConfig>(text, RecoveryOptions)
                ?? throw new InvalidDataException("无法核对更新时的启动器配置。");
            var effective = RuntimePolicies.NormalizeUpdateConfig(config, Store.StateDirectory);
            review = NeedsAccessReview(config, effective);
            RuntimePolicies.EnsureWorkbenchDefaults(effective, previous.AppRoot, previous.DataDir);
            ExternalWorkbench.ValidateDataDirectory(effective);
            return effective;
        }
        catch (JsonException ex)
        {
            throw new InvalidDataException("启动器配置不完整或包含重复字段。请保留配置文件并核对原始备份。", ex);
        }
    }

    // AppRoot and the version pin intentionally change during the update.
    // Blank connection paths are valid before setup and must never resolve to the launcher's cwd.
    private static bool SameConnection(LauncherConfig first, LauncherConfig second)
    {
        static bool SamePath(string left, string right) =>
            string.IsNullOrWhiteSpace(left) ? string.IsNullOrWhiteSpace(right)
                : !string.IsNullOrWhiteSpace(right) && LauncherUpdateStore.SamePath(left, right);
        return first.WebPort == second.WebPort && first.ComfyPort == second.ComfyPort
            && first.ExternalEnvironmentMode == second.ExternalEnvironmentMode && first.ManagedComfy == second.ManagedComfy
            && first.PythonExplicit == second.PythonExplicit && first.ComfyArguments.SequenceEqual(second.ComfyArguments)
            && SamePath(first.ComfyRoot, second.ComfyRoot) && SamePath(first.Python, second.Python)
            && string.Equals(ExternalWorkbench.ResolveDirectory(first.DataDir), ExternalWorkbench.ResolveDirectory(second.DataDir),
                             StringComparison.OrdinalIgnoreCase);
    }

    private async Task<bool> CheckLiveWorkbenchAsync(LauncherConfig previous, string? currentText, bool wasRunning, bool managed)
    {
        if (currentText is null && !wasRunning && !managed) return false;
        var current = currentText is null ? previous : EffectiveConfig(currentText, previous, out _);
        if (!SameConnection(current, previous))
            throw new IOException("资料目录、端口或生成环境已变化，暂不恢复旧配置。请先核对当前环境。");
        if (!await ServiceManager.PortOpen(current.WebPort)) return false;

        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var health = await ServiceManager.Json(current.WebUrl + "/api/launcher-health", deadline.Token);
        var live = current.Clone();
        if (!ServiceManager.IsWorkbenchHealth(health) || !health!.Value.TryGetProperty("app_dir", out var liveRoot)
            || liveRoot.ValueKind != JsonValueKind.String) throw new IOException("不能确认运行中的工作台归属，保持现状。");
        live.AppRoot = liveRoot.GetString()!;
        if (!ServiceManager.IsOurWebUi(health, live)) throw new IOException("工作台端口属于其他环境，保持现状。");
        if (!wasRunning) throw new IOException("更新期间有工作台另行启动，暂不恢复旧配置。请确认任务结束后关闭工作台，再重试。");
        if (LauncherUpdateStore.SamePath(live.AppRoot, previous.AppRoot)) return true;
        var services = new ServiceManager(Store.StateDirectory, log);
        services.RecoverOwned();
        var stopped = await services.TryStopWebUiWhenIdleAsync(live, Path.Combine(Store.StateDirectory, "versions"));
        if (stopped != IdleShutdownResult.Stopped)
            throw new IOException("新版工作台尚不能安全停止，暂不覆盖配置。请等待任务结束后重新打开启动器。");
        return false;
    }
}
