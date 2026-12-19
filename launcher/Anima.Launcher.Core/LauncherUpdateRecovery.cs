using System.Text.Json;

namespace Anima.Launcher.Core;

public sealed partial class LauncherUpdateCoordinator
{
    // A pre-pair --recover-update can immediately open the root, even when the
    // candidate failed before saving launcher.json. Neither a restored config
    // nor an apparently idle port proves which copy is allowed to be written.
    private async Task<(LauncherUpdateState State, bool ReviewAccess)> RestoreDataSelectionAsync(UpdateTransaction transaction)
    {
        RequirePrevious(Store.Load(), transaction);
        var snapshot = new UpdateConnectionSnapshot(Store.StateDirectory, transaction.PreviousConfig,
            transaction.PreviousConfigText, validateRestoreTarget: ServiceManager.ValidateStoredSelection);
        // Preparing the verifier and reconciling the databases can both take
        // time. Never publish over a replacement config or active package.
        LauncherUpdateState Recheck()
        {
            var state = Store.Load();
            RequirePrevious(state, transaction);
            snapshot.VerifyUnchanged();
            return state;
        }

        var target = snapshot.Previous;
        var managed = HasPairDirectory(target);
        bool RecoveryGeneration(LauncherConfig config) =>
            WorkbenchDataPair.RecoverySupported(config, transaction.Previous.Version, Store.StateDirectory);
        var currentGeneration = managed && RecoveryGeneration(target);
        if (snapshot.Saved is { } saved)
        {
            // On a subsequent launch the exact persisted config wins. Never
            // switch a second, unrelated library to reconcile differing drafts.
            if (managed && RecoveryGeneration(saved) != currentGeneration)
                throw new InvalidDataException("更新前保存的配置与运行中的工作台不一致。请保留完整资料并核对目录、端口和环境。");
        }

        var running = await CheckLiveWorkbenchAsync(target, snapshot.Current, transaction.WorkbenchWasRunning, managed);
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
        return (Recheck(), snapshot.ReviewAccess);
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

    private async Task<bool> CheckLiveWorkbenchAsync(LauncherConfig previous, LauncherConfig? current, bool wasRunning, bool managed)
    {
        if (current is null && !wasRunning && !managed) return false;
        current ??= previous;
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
