namespace Anima.Launcher.Core;

public sealed record ExternalRepairRecoveryReview(string Status, string Message, string BackupDirectory,
    bool CanRestore, string[] AffectedPaths, string ReviewId);

public static partial class ExternalRepairBackup
{
    private const int TransactionVersion = 1;
    private const string Applying = "applying";
    private const string Applied = "applied";
    private const string Restoring = "restoring";
    private const string AwaitingValidation = "awaiting-validation";
    private const string Restored = "restored";

    private sealed record RepairTransaction(int Version, string Root, string Python, string BackupId, string BackupBinding, string BackupFingerprint,
        string Phase, string ReviewId, ContentIdentity[]? AppliedContents)
    {
        public string CoreIdentity { get; init; } = "";
        public DateTimeOffset RecordedAt { get; init; }
        public string RestoreId { get; init; } = "";
        public string ValidationError { get; init; } = "";
    }

    private sealed record RestoreTarget(Target Backup, ContentIdentity Applied, string Workspace)
    {
        public string Preserved => Path.Combine(Workspace, "preserved");
        public string Replacement => Path.Combine(Workspace, "replacement");
        public string Copying => Path.Combine(Workspace, "copying");
    }

    private static string EnvironmentKey(LauncherConfig config) => Hash(Path.TrimEndingDirectorySeparator(Path.GetFullPath(config.ComfyRoot)).ToUpperInvariant());
    private static string TransactionPath(LauncherConfig config, string stateDir) => Path.Combine(stateDir, "external-repairs", EnvironmentKey(config) + ".json");

    internal static async Task<EnvironmentOperationLease> AcquireEnvironmentAsync(LauncherConfig config, CancellationToken ct)
    {
        if (string.IsNullOrWhiteSpace(config.ComfyRoot)) return await EnvironmentOperationLease.AcquireAsync("", true, ct);
        // The launcher UI holds the usual environment lease outside this operation.
        // Use a separate key for direct core callers and restore lifetime checks.
        var key = Path.Combine(Path.GetTempPath(), "ComfyImageAtelier", "EnvironmentLocks", EnvironmentKey(config));
        RejectLinkedParents(key);
        return await EnvironmentOperationLease.AcquireAsync(key, true, ct);
    }

    internal static void RequireNoPending(LauncherConfig config, string stateDir)
    {
        if (string.IsNullOrWhiteSpace(config.ComfyRoot)) return;
        if (ReadTransaction(config, stateDir) is { Phase: Applying or Restoring or AwaitingValidation })
            throw new InvalidOperationException("此环境有尚未处理的外部修复任务，请先在环境维护页查看备份与恢复状态。");
    }

    private static RepairTransaction? ReadTransaction(LauncherConfig config, string stateDir)
    {
        var file = TransactionPath(config, stateDir);
        RejectLinkedParents(file);
        if (!File.Exists(file))
        {
            if (File.Exists(JsonFile.PreviousPath(file))) throw new InvalidDataException("找不到外部修复当前记录，已保留上次记录：" + JsonFile.PreviousPath(file));
            return null;
        }
        var record = JsonFile.Read<RepairTransaction>(file);
        if (record.Version != TransactionVersion || !LauncherUpdateStore.SamePath(record.Root, config.ComfyRoot)
            || !LauncherUpdateStore.SamePath(record.Python, config.Python) || !Guid.TryParseExact(record.BackupId, "N", out _)
            || !Guid.TryParseExact(record.ReviewId, "N", out _) || record.RecordedAt == default
            || record.Phase is not (Applying or Applied or Restoring or AwaitingValidation or Restored)
            || record.Phase is (Restoring or AwaitingValidation or Restored) && !Guid.TryParseExact(record.RestoreId, "N", out _))
            throw new InvalidDataException("外部修复记录版本或环境身份与当前配置不匹配，原记录已保留：" + file);
        return record;
    }

    private static (string Directory, Receipt Receipt) FromTransaction(LauncherConfig config, string stateDir, RepairTransaction record)
    {
        var directory = Path.Combine(InstallationPlanner.ResolveRuntimeRoot(config, stateDir), "external-repair-backups", record.BackupId);
        var receipt = ReadReceipt(directory);
        if (receipt.FormatVersion != ReceiptVersion || receipt.Binding != record.BackupBinding || Hash(receipt) != record.BackupFingerprint
            || record.AppliedContents is { } applied && (applied.Length != receipt.Targets.Length || applied.Any(identity => identity is null)))
            throw new InvalidDataException("外部修复记录与原备份清单不匹配，已保留：" + directory);
        ValidateTargets(config, TargetPaths(receipt));
        foreach (var target in receipt.Targets)
            if (SameOrInside(directory, target.Original)) throw new InvalidDataException("备份位于待恢复目录内，不能写入：" + directory);
        return (directory, receipt);
    }

    private static string NewId() => Guid.NewGuid().ToString("N");

    internal static async Task BeginTransactionAsync(InstallationPlan plan, string stateDir, string directory, CancellationToken ct)
    {
        var config = plan.CreateConfig();
        var receipt = ReadReceipt(directory);
        var previous = ReadTransaction(config, stateDir);
        if (previous?.Phase is (Restoring or AwaitingValidation) || previous?.Phase == Restored && previous.BackupId == plan.ExternalRepairBackupId
            || previous?.Phase == Applying && previous.BackupId != plan.ExternalRepairBackupId)
            throw new InvalidOperationException("另一个外部修复操作已使用该环境，请先处理上次记录。");
        var fingerprint = Hash(receipt);
        if (previous?.BackupId == plan.ExternalRepairBackupId && previous.BackupFingerprint != fingerprint)
            throw new InvalidDataException("重试计划的备份清单发生了变化，已暂停操作。");
        var expected = previous?.BackupId == plan.ExternalRepairBackupId && previous.AppliedContents is not null
            ? previous.AppliedContents : receipt.Targets.Select(target => target.Identity).ToArray();
        var core = await Task.Run(() =>
        {
            VerifyCurrent(receipt, expected, ct);
            return CoreIdentity(config.ComfyRoot, ct);
        }, ct);
        ct.ThrowIfCancellationRequested();
        JsonFile.WriteRecoverable(TransactionPath(config, stateDir), new RepairTransaction(TransactionVersion, Path.GetFullPath(config.ComfyRoot),
            Path.GetFullPath(config.Python), plan.ExternalRepairBackupId, receipt.Binding, fingerprint, Applying, NewId(),
            previous?.BackupId == plan.ExternalRepairBackupId ? previous.AppliedContents : null) { CoreIdentity = core, RecordedAt = DateTimeOffset.UtcNow });
    }

    internal static async Task CompleteTransactionAsync(LauncherConfig config, string stateDir, string backupId, CancellationToken ct)
    {
        var record = ReadTransaction(config, stateDir);
        if (record?.Phase != Applying || record.BackupId != backupId)
            throw new InvalidOperationException("外部修复记录已变化，无法安全提交。");
        var (_, receipt) = FromTransaction(config, stateDir, record);
        var applied = await Task.Run(() =>
        {
            VerifyCoreIdentity(config, record, ct);
            return receipt.Targets.Select(target => Capture(target.Original, ct).Identity).ToArray();
        }, ct);
        JsonFile.WriteRecoverable(TransactionPath(config, stateDir), record with { Phase = Applied, ReviewId = NewId(), AppliedContents = applied });
    }

    private static void VerifyCurrent(Receipt receipt, ContentIdentity[] expected, CancellationToken ct)
    {
        if (expected.Length != receipt.Targets.Length) throw new InvalidDataException("外部修复记录的目标数量不匹配。");
        for (var index = 0; index < expected.Length; index++)
            if (Capture(receipt.Targets[index].Original, ct).Identity != expected[index])
                throw new InvalidOperationException("检测到修复范围内的文件发生变化，已保留当前内容。请按备份说明检查：" + receipt.Targets[index].Original);
    }

    private static string CoreIdentity(string root, CancellationToken ct) => Hash(new[] { "main.py", "comfy/cli_args.py" }
        .Select(relative => Capture(Safety.Under(root, relative), ct).Identity).ToArray());

    private static void VerifyCoreIdentity(LauncherConfig config, RepairTransaction record, CancellationToken ct)
    {
        if (CoreIdentity(config.ComfyRoot, ct) != record.CoreIdentity)
            throw new InvalidOperationException("外部修复期间 ComfyUI 核心启动文件发生变化，请先按备份说明核对环境。");
    }

    private static void VerifyUpdateOrdering(LauncherConfig config, string stateDir, RepairTransaction record)
    {
        var core = new ComfyUpdateCoordinator(stateDir, "git.exe").Previous(config);
        var nodes = new NodeUpdateCoordinator(stateDir, "git.exe").Previous(config);
        if (ComfyUpdateCoordinator.RequiresRecovery(core) || core is { Status: "complete" } && core.CreatedAt > record.RecordedAt
            || nodes?.Status is "updating" or "restoring" or "rollback-failed" || nodes is { Status: "complete" } && nodes.CreatedAt > record.RecordedAt)
            throw new InvalidOperationException("外部修复之后还有 ComfyUI 或节点更新记录，请按操作顺序先处理较新的更新。");
    }

    private static RepairTransaction ReviewInterrupted(LauncherConfig config, Receipt receipt, RepairTransaction record, CancellationToken ct)
    {
        if (record.Phase != Applying) return record;
        VerifyCoreIdentity(config, record, ct);
        var original = receipt.Targets.Select(target => target.Identity).ToArray();
        var current = receipt.Targets.Select(target => Capture(target.Original, ct).Identity).ToArray();
        if (!(current.SequenceEqual(original) || record.AppliedContents is { } previous && current.SequenceEqual(previous)))
            throw new InvalidOperationException("上次外部修复在写入期间中断，当前文件与已知状态不同。请核对备份说明和环境现状后处理。");
        return record with { Phase = Applied, AppliedContents = current };
    }

    public static async Task<ExternalRepairRecoveryReview?> ReviewLatestAsync(LauncherConfig config, string stateDir, CancellationToken ct)
    {
        if (config.ExternalEnvironmentMode != "repair" || string.IsNullOrWhiteSpace(config.ComfyRoot)) return null;
        var snapshot = config.Clone();
        using var lease = await AcquireEnvironmentAsync(snapshot, ct);
        return await Task.Run(() =>
        {
            var record = ReadTransaction(snapshot, stateDir);
            if (record is null) return null;
            var (directory, receipt) = FromTransaction(snapshot, stateDir, record);
            ExternalRepairRecoveryReview Review(string status, string message, bool canRestore = false, string[]? paths = null) =>
                new(status, message, directory, canRestore, paths ?? [], record.ReviewId);
            if (record.Phase == Restored) return Review(Restored, "已恢复备份内容，并完成恢复验证。");
            try
            {
                VerifyUpdateOrdering(snapshot, stateDir, record);
                VerifyCoreIdentity(snapshot, record, ct);
                VerifyCopies(directory, receipt, ct);
                var checkedRecord = ReviewInterrupted(snapshot, receipt, record, ct);
                if (checkedRecord.AppliedContents is null) throw new InvalidDataException("缺少修复完成时的内容清单。");
                var reviewRecord = checkedRecord.Phase == Applied ? checkedRecord with { RestoreId = NewId() } : checkedRecord;
                var targets = RestoreTargets(snapshot, receipt, reviewRecord);
                CheckRestoreTargets(receipt, reviewRecord, targets, ct);
                if (record.Phase == Applied && targets.All(target => target.Backup.Identity == target.Applied))
                    return Review("unchanged", "上次修复没有修改备份范围内的文件。");
                var paths = targets.Where(target => target.Backup.Identity != target.Applied).Select(target => target.Backup.Original).ToArray();
                return Review(record.Phase, record.Phase switch
                {
                    Applying => "上次修复中断。当前文件与已知状态匹配，可在运行验证后结清中断记录。",
                    Applied => "备份和当前文件均已校验。恢复时保留修复后的副本。",
                    Restoring => "上次恢复已中断，已核对可继续的恢复步骤。",
                    _ => record.ValidationError.Length > 0 ? "备份文件已恢复，运行验证失败。" + record.ValidationError : "备份文件已恢复，等待运行验证。"
                }, true, paths);
            }
            catch (Exception error) when (error is IOException or InvalidDataException or InvalidOperationException or UnauthorizedAccessException)
            {
                return Review("needs-review", DiagnosticRedaction.Text(error.Message));
            }
        }, ct);
    }

    public static Task RestoreAsync(LauncherConfig config, string stateDir, ExternalRepairRecoveryReview review,
        Func<LauncherConfig, CancellationToken, Task> validate, Action<string> log, CancellationToken ct) =>
        RestoreCoreAsync(config, stateDir, review, validate, log, ct, new ComfyUpdateCoordinator(stateDir, "git.exe").EnsureStoppedAsync);

    internal static async Task RestoreCoreAsync(LauncherConfig config, string stateDir, ExternalRepairRecoveryReview review,
        Func<LauncherConfig, CancellationToken, Task> validate, Action<string> log, CancellationToken ct,
        Func<LauncherConfig, CancellationToken, Task> ensureStopped)
    {
        if (config.ExternalEnvironmentMode != "repair" || !review.CanRestore) throw new InvalidOperationException("请先检查并确认外部环境恢复计划。");
        config = config.Clone();
        using var lease = await AcquireEnvironmentAsync(config, ct);
        var record = ReadTransaction(config, stateDir);
        if (record?.ReviewId != review.ReviewId || record.Phase is not (Applying or Applied or Restoring or AwaitingValidation))
            throw new InvalidOperationException("外部恢复计划已改变，请重新检查。");
        var (directory, receipt) = FromTransaction(config, stateDir, record);
        if (!LauncherUpdateStore.SamePath(directory, review.BackupDirectory)) throw new InvalidOperationException("外部恢复备份路径已改变，请重新检查。");
        VerifyUpdateOrdering(config, stateDir, record);
        await ensureStopped(config, ct);
        record = await Task.Run(() => ReviewInterrupted(config, receipt, record, ct), ct);
        var restore = record.Phase == Applied ? record with { Phase = Restoring, RestoreId = NewId(), ReviewId = NewId() } : record;
        var targets = RestoreTargets(config, receipt, restore);
        if (!targets.Where(target => target.Backup.Identity != target.Applied).Select(target => target.Backup.Original).SequenceEqual(review.AffectedPaths))
            throw new InvalidOperationException("外部恢复影响范围已改变，请重新检查。");
        var file = TransactionPath(config, stateDir);
        await Task.Run(() =>
        {
            VerifyCoreIdentity(config, record, ct);
            VerifyCopies(directory, receipt, ct);
            CheckRestoreTargets(receipt, record.Phase == Applied ? restore with { Phase = Applied } : restore, targets, ct);
            foreach (var target in targets.Where(target => target.Backup.Identity != target.Applied))
            {
                InstallationPlanner.CheckWriteAccess(target.Workspace);
                InstallationPlanner.CheckWriteAccess(Path.GetDirectoryName(target.Backup.Original)!);
            }
            foreach (var volume in targets.Where(target => target.Backup.Identity != target.Applied && target.Backup.Existed
                && !File.Exists(target.Replacement) && !Directory.Exists(target.Replacement)
                && Capture(target.Backup.Original, ct).Identity != target.Backup.Identity)
                .GroupBy(target => DownloadDiskSpace.VolumeRoot(target.Workspace), StringComparer.OrdinalIgnoreCase))
            {
                var available = DownloadDiskSpace.AvailableForPlanningAsync(volume.Key, ct).GetAwaiter().GetResult();
                if (available < volume.Sum(target => target.Backup.Bytes)) throw new IOException("恢复目标磁盘空间不足：" + volume.Key);
            }
            if (record.Phase == Applied) JsonFile.WriteRecoverable(file, restore);
            foreach (var target in targets.Where(item => item.Backup.Identity != item.Applied))
                RestoreOne(directory, target, log, () => ensureStopped(config, ct).GetAwaiter().GetResult(), ct);
        }, ct);
        await Task.Run(() => VerifyCurrent(receipt, receipt.Targets.Select(target => target.Identity).ToArray(), ct), ct);
        restore = restore with { Phase = AwaitingValidation, ValidationError = "" };
        JsonFile.WriteRecoverable(file, restore);
        try
        {
            await ImportedPython.ValidateForWriteAsync(config, ct);
            await validate(config, ct);
        }
        catch (Exception error) when (error is not OperationCanceledException)
        {
            JsonFile.WriteRecoverable(file, restore with { ValidationError = DiagnosticRedaction.Text(error.Message) });
            throw;
        }
        JsonFile.WriteRecoverable(file, restore with { Phase = Restored, ReviewId = NewId() });
    }

    private static RestoreTarget[] RestoreTargets(LauncherConfig config, Receipt receipt, RepairTransaction record)
    {
        if (record.AppliedContents is not { } applied) throw new InvalidDataException("缺少修复后的内容记录，无法安全恢复。");
        return receipt.Targets.Select((target, index) =>
        {
            var root = SameOrInside(target.Original, config.ComfyRoot) ? config.ComfyRoot : Path.GetDirectoryName(target.Original)!;
            var workspace = Path.Combine(root, ".atelier-external-recovery-" + record.RestoreId, index.ToString(System.Globalization.CultureInfo.InvariantCulture));
            return new RestoreTarget(target, applied[index], workspace);
        }).ToArray();
    }

    private static void CheckRestoreTargets(Receipt receipt, RepairTransaction record, RestoreTarget[] targets, CancellationToken ct)
    {
        if (record.Phase == Applied) VerifyCurrent(receipt, record.AppliedContents!, ct);
        foreach (var item in targets)
        {
            RejectLinkedParents(item.Workspace);
            if (record.Phase == Applied && (Directory.Exists(item.Workspace) || File.Exists(item.Workspace)))
                throw new IOException("外部恢复暂存路径已存在，已保留：" + item.Workspace);
            if (item.Applied == item.Backup.Identity)
            {
                if (record.Phase != Applied && Capture(item.Backup.Original, ct).Identity != item.Applied)
                    throw new IOException("恢复时发现原本未修改的文件发生变化：" + item.Backup.Original);
                continue;
            }
            if (record.Phase != Applied) _ = InspectRestoreStep(item, ct);
        }
    }

    private static (ContentIdentity Current, ContentIdentity Preserved, ContentIdentity Replacement) InspectRestoreStep(RestoreTarget target, CancellationToken ct)
    {
        var current = Capture(target.Backup.Original, ct).Identity;
        var preserved = Capture(target.Preserved, ct).Identity;
        var replacement = Capture(target.Replacement, ct).Identity;
        if (preserved.Existed && preserved != target.Applied || replacement.Existed && replacement != target.Backup.Identity
            || current == target.Applied && preserved.Existed
            || current == target.Backup.Identity && (target.Applied.Existed != preserved.Existed || replacement.Existed)
            || current != target.Applied && current != target.Backup.Identity && (current.Existed || !preserved.Existed))
            throw new IOException("恢复时发现未确认的文件变化，请核对原路径与保留目录：" + target.Backup.Original + "；" + target.Workspace);
        return (current, preserved, replacement);
    }

    private static void RestoreOne(string directory, RestoreTarget target, Action<string> log, Action ensureStopped, CancellationToken ct)
    {
        var (current, preserved, replacement) = InspectRestoreStep(target, ct);
        if (current == target.Backup.Identity) return;
        if (target.Backup.Existed && !replacement.Existed)
        {
            RejectLinkedParents(target.Copying);
            if (Directory.Exists(target.Copying) || File.Exists(target.Copying))
            {
                // Interrupted copies cannot be used. Keep them in this transaction's workspace.
                var abandoned = target.Copying + "-" + NewId();
                Move(target.Copying, abandoned, Directory.Exists(target.Copying));
            }
            var source = Safety.Under(directory, target.Backup.Copy);
            Copy(source, target.Copying, target.Backup.IsDirectory, ct);
            if (Capture(target.Copying, ct).Identity != target.Backup.Identity)
                throw new IOException("恢复副本校验失败：" + target.Copying);
            Move(target.Copying, target.Replacement, target.Backup.IsDirectory);
        }
        ct.ThrowIfCancellationRequested();
        ensureStopped();
        (current, preserved, _) = InspectRestoreStep(target, ct);
        Directory.CreateDirectory(target.Workspace);
        if (current == target.Applied && current.Existed)
        {
            Move(target.Backup.Original, target.Preserved, current.IsDirectory);
            var preservedCurrent = Capture(target.Preserved, ct).Identity;
            if (preservedCurrent != current)
            {
                Move(target.Preserved, target.Backup.Original, current.IsDirectory);
                throw new IOException("恢复目录在交换期间发生变化，已将其放回原路径：" + target.Backup.Original);
            }
            log("修复后的文件已保留：" + target.Preserved);
        }
        if (target.Backup.Existed && !File.Exists(target.Backup.Original) && !Directory.Exists(target.Backup.Original))
            Move(target.Replacement, target.Backup.Original, target.Backup.IsDirectory);
        if (InspectRestoreStep(target, ct).Current != target.Backup.Identity)
            throw new IOException("恢复后校验失败：" + target.Backup.Original);
    }

    private static void Move(string source, string destination, bool directory)
    {
        RejectLinkedParents(source);
        RejectLinkedParents(destination);
        if (directory) Directory.Move(source, destination);
        else File.Move(source, destination);
    }
}
