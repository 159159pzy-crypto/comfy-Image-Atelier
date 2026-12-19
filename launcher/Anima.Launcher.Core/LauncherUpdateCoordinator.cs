using System.Diagnostics;

namespace Anima.Launcher.Core;

/// <summary>Runs before the desktop UI in a separate copy of the single EXE. Never overwrites a running binary.</summary>
public sealed partial class LauncherUpdateCoordinator(LauncherUpdates updates, Action<string>? logger = null,
    Func<(string AppRoot, RuntimeManifest Runtime)>? recoveryBundle = null, Action<string>? recoveryNotice = null)
{
    // The earliest verified --show contract predates the in-app updater.
    // Older builds may start services even when asked to show their window.
    private static readonly Version WindowOnlySince = new(1, 0, 1);
    // Earlier recoveries used config.Python directly, ignoring readOnly.
    private static readonly Version ReadOnlySince = new(1, 8, 0);
    private readonly Action<string> log = text => { try { logger?.Invoke(text); } catch { } };
    private LauncherUpdateStore Store => updates.Store;
    public static string ExitEventName(UpdateTransaction transaction) => "Local\\AnimaLauncherUpdateExit-" + transaction.Id + "-" + transaction.Token[..16];

    // Windows mutex ownership is thread-affine: keep acquisition/release on this synchronous thread.
    public int Run(string id, string token, bool recoverOnly = false)
    {
        using var cacheUse = LauncherCache.AcquireUseAsync(Store.StateDirectory).GetAwaiter().GetResult();
        using var mutex = new Mutex(false, Store.MutexName);
        bool acquired;
        try { acquired = mutex.WaitOne(TimeSpan.FromSeconds(10)); } catch (AbandonedMutexException) { acquired = true; }
        if (!acquired) return 2;
        try { return RunAsync(id, token, recoverOnly).GetAwaiter().GetResult(); }
        catch (Exception ex) { log("更新协调器失败：" + ex.Message); return 1; }
        finally { mutex.ReleaseMutex(); }
    }
    // Called only under the update mutex. Never mark an unrelated transaction
    // as failed, or let a stale request republish the wrong previous package.
    private void RequirePrevious(LauncherUpdateState state, UpdateTransaction transaction)
    {
        if (state.PendingTransactionId != transaction.Id)
            throw new InvalidDataException("此更新事务已失效。");
        // The first update can be prepared before any active entry exists.
        if (state.Active is null || state.Active == transaction.Previous) return;
        const string reason = "活动启动器与更新前记录不符。请核对安装版本，暂不替换程序或配置。";
        if (transaction.ProtocolVersion == UpdateTransaction.PairedHandover)
        {
            transaction.Phase = "recovery-required";
            if (transaction.Error?.EndsWith(reason, StringComparison.Ordinal) != true)
                transaction.Error = string.IsNullOrEmpty(transaction.Error) ? reason : transaction.Error + "\n" + reason;
            Store.WriteTransaction(transaction);
        }
        throw new InvalidDataException(reason);
    }

    private async Task<int> RunAsync(string id, string token, bool recoverOnly)
    {
        var transaction = Store.ReadTransaction(id, token);
        var state = Store.Load();
        // Replaying an older successful update must not clear a newer
        // transaction's handover fence, even if its candidate is still active.
        if (state.PendingTransactionId is { } pending && pending != transaction.Id)
            throw new InvalidDataException("另一笔更新尚未完成，请先恢复当前更新。");
        if (state.Active == transaction.Candidate)
        {
            transaction.Phase = "committed"; Store.WriteTransaction(transaction);
            state.PendingTransactionId = null; Store.Save(state); return 0;
        }
        RequirePrevious(state, transaction);
        if (!recoverOnly && (transaction.ProtocolVersion != 1 || transaction.Phase != "prepared"))
            throw new InvalidDataException("此更新已启动，请从新版启动器恢复未完成的更新。");
        transaction.Coordinator = LauncherUpdateStore.Identity(Process.GetCurrentProcess());
        Store.WriteTransaction(transaction);
        if (recoverOnly) return await Rollback(transaction, "上一次更新中断，已进入恢复流程。");
        var committed = false;
        try
        {
            await WaitExit(transaction.Parent, TimeSpan.FromSeconds(60));
            if (!await Downloads.Verify(transaction.Candidate.Executable, transaction.Candidate.Size, transaction.Candidate.Sha256, default))
                throw new InvalidDataException("待启动的新版本文件校验失败。");
            var receipt = Store.ReceiptPath(id);
            if (File.Exists(receipt)) File.Delete(receipt);
            RequirePrevious(Store.Load(), transaction);
            // The v1 parent has now acknowledged our PID and exited. Fence
            // older coordinators before the child can select a data copy.
            transaction.ProtocolVersion = UpdateTransaction.PairedHandover;
            transaction.Phase = "starting";
            Store.WriteTransaction(transaction);
            // An earlier parent may have captured an in-memory connection and
            // the text of a different on-disk configuration in the same plan.
            Store.CheckCandidateConnection(transaction);
            using var child = Process.Start(updates.ProcessInfo(transaction.Candidate.Executable, "--update-candidate", transaction))
                ?? throw new IOException("无法打开新版本启动器。");
            transaction.CandidateProcess = LauncherUpdateStore.Identity(child);
            transaction.Phase = "candidate"; Store.WriteTransaction(transaction);
            var ready = await WaitReady(transaction, child, TimeSpan.FromMinutes(8));
            if (!ready.Success) throw new IOException(ready.Error ?? "新版本初始化失败。");
            var candidate = new UpdateConnectionSnapshot(Store.StateDirectory, transaction.PreviousConfig, transaction.PreviousConfigText);
            var config = candidate.Current ?? throw new InvalidDataException("新版本尚未保存工作台配置。");
            config.Validate();
            if (config.AppRoot != ready.AppRoot || config.PinnedAppRoot.Length != 0) throw new IOException("新版本尚未完成工作台切换。");
            var versions = Path.GetFullPath(Path.Combine(Store.StateDirectory, "versions")) + Path.DirectorySeparatorChar;
            if (!Path.GetFullPath(config.AppRoot).StartsWith(versions, StringComparison.OrdinalIgnoreCase)) throw new IOException("新工作台目录不属于启动器快照。");
            if (transaction.WorkbenchWasRunning)
            {
                using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
                var health = await ServiceManager.Json(config.WebUrl + "/api/launcher-health", deadline.Token);
                if (!ServiceManager.IsOurWebUi(health, config)) throw new IOException("新工作台健康验证未通过。");
            }
            state = Store.Load();
            RequirePrevious(state, transaction);
            candidate.VerifyUnchanged();
            state.Previous = transaction.Previous; state.Active = transaction.Candidate; state.PendingTransactionId = null;
            state.Failed.RemoveAll(x => x.Version == transaction.Candidate.Version && x.Sha256 == transaction.Candidate.Sha256);
            Store.Save(state); // Commit point: normal entries can now select the new EXE.
            committed = true;
            transaction.Phase = "committed"; Store.WriteTransaction(transaction);
            log("启动器和工作台更新成功：" + transaction.Candidate.Version);
            return 0;
        }
        catch (Exception ex)
        {
            if (committed) { log("更新已提交，完成记录稍后恢复：" + ex.Message); return 0; }
            return await Rollback(transaction, ex.Message);
        }
    }
    private async Task<int> Rollback(UpdateTransaction transaction, string reason)
    {
        RequirePrevious(Store.Load(), transaction);
        if (!LauncherUpdateStore.IsRunning(transaction.Parent))
            transaction.ProtocolVersion = UpdateTransaction.PairedHandover;
        transaction.Phase = "rolling-back"; transaction.Error = reason; Store.WriteTransaction(transaction);
        try
        {
            if (LauncherUpdateStore.IsRunning(transaction.CandidateProcess))
            {
                if (OperatingSystem.IsWindows() && EventWaitHandle.TryOpenExisting(ExitEventName(transaction), out var exit)) { using (exit) exit.Set(); }
                await WaitExit(transaction.CandidateProcess, TimeSpan.FromSeconds(30));
            }
            // The backup may have changed since PrepareAsync. Hold it open
            // across verification, data selection and the subsequent launch.
            var reopen = !LauncherUpdateStore.IsRunning(transaction.Parent);
            var package = transaction.Previous;
            using var pinned = reopen && File.Exists(package.Executable) ? File.OpenRead(package.Executable) : null;
            if (reopen && (pinned is null || !await Downloads.Verify(package.Executable, package.Size, package.Sha256, default)))
                throw new IOException("上一版本启动器缺失或与备份不符。请恢复已核验的原安装包，再从新版启动器重试。");
            var configPath = Path.Combine(Store.StateDirectory, "launcher.json");
            var (state, reviewAccess) = await RestoreDataSelectionAsync(transaction);
            var version = LauncherUpdates.ParseVersion(package.Version);
            var supportsWindowOnly = version >= WindowOnlySince;
            var incompatible = transaction.PreviousConfig.ReadOnlyConnection && version < ReadOnlySince;
            // Old recovery saves the snapshot even when no service was running.
            var showOnly = reviewAccess || incompatible
                || transaction.PreviousConfigText is null && !transaction.WorkbenchWasRunning;
            var manual = reopen && showOnly && !supportsWindowOnly;
            string? notice = null;
            if (manual)
                notice = "已恢复上一版本的程序、资料和配置。无法确认旧版能否只打开窗口，未自动启动。请先核对环境及自动启动设置，再手动打开启动器。";
            else if (reopen && incompatible && showOnly)
                notice = "上一版本不支持只读连接，本次仅打开启动器窗口。请勿在旧版启动或维护此外部环境，请使用支持只读连接的版本。";
            if (notice is not null)
            {
                reason += "\n" + notice;
                transaction.Error = reason;
            }
            if (transaction.PreviousConfigText is not null)
                JsonFile.WriteConfigurationText(configPath, transaction.PreviousConfigText);
            else if (File.Exists(configPath)) File.Delete(configPath);
            state.Active = transaction.Previous; state.PendingTransactionId = null;
            state.Failed.RemoveAll(x => x.Version == transaction.Candidate.Version && x.Sha256 == transaction.Candidate.Sha256);
            state.Failed.Add(new(transaction.Candidate.Version, transaction.Candidate.Sha256, reason, DateTimeOffset.UtcNow));
            if (state.Failed.Count > 20) state.Failed.RemoveRange(0, state.Failed.Count - 20);
            Store.Save(state);
            transaction.ProtocolVersion = 1; // --recover-update may still run in a pre-pair executable.
            transaction.Phase = "failed"; Store.WriteTransaction(transaction);
            if (notice is not null)
            {
                try { recoveryNotice?.Invoke(notice); }
                catch (Exception error) { log("显示恢复提示失败：" + error.Message); }
            }
            if (reopen && !manual)
            {
                var launch = updates.ProcessInfo(transaction.Previous.Executable, "--recover-update", transaction);
                if (showOnly)
                {
                    // Legacy recovery can directly run an unreviewed external
                    // interpreter, then save the frozen snapshot. Leave both
                    // it and first-run defaults to ordinary window startup.
                    launch.ArgumentList.Clear(); launch.ArgumentList.Add("--show");
                    if (reviewAccess) log("旧配置未记录外部环境的维护授权。仅打开上一版本的启动器窗口，请核对环境后再启动服务。");
                }
                using var previous = Process.Start(launch);
                if (previous is null) throw new IOException("配置已恢复，但旧启动器未能重新打开。");
            }
            log("更新未完成，已保留原版本：" + reason);
        }
        catch (Exception ex)
        {
            transaction.Phase = "recovery-required";
            transaction.Error = reason + "\n" + ex.Message;
            Store.WriteTransaction(transaction);
            log("更新恢复需要重试：" + transaction.Error);
        }
        return 1;
    }
    internal async Task<UpdateReady> WaitReady(UpdateTransaction transaction, Process child, TimeSpan timeout)
    {
        var clock = Stopwatch.StartNew();
        var path = Store.ReceiptPath(transaction.Id);
        while (clock.Elapsed < timeout)
        {
            // The candidate can publish a refusal and exit between polls. Sample
            // exit first so our last read includes any receipt it left behind.
            var exited = child.HasExited;
            if (File.Exists(path))
            {
                var ready = JsonFile.ReadStrict<UpdateReady>(path);
                if (ready.Token != transaction.Token || ready.Pid != child.Id) throw new InvalidDataException("新启动器确认消息身份无效。");
                if (!ready.Success || !child.HasExited) return ready;
                exited = true;
            }
            if (exited) throw new IOException("新启动器在完成验证前退出。");
            await Task.Delay(150);
        }
        throw new TimeoutException("新启动器未能在规定时间内完成窗口与工作台验证。");
    }
    private static async Task WaitExit(OwnedProcess? identity, TimeSpan timeout)
    {
        var clock = Stopwatch.StartNew();
        while (LauncherUpdateStore.IsRunning(identity))
        {
            if (clock.Elapsed > timeout) throw new IOException("启动器进程仍在运行，保持当前文件和配置。");
            await Task.Delay(100);
        }
    }
}
