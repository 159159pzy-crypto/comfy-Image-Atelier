using System.Buffers;
using System.Collections.Immutable;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Anima.Launcher.Core;

public static partial class ExternalRepairBackup
{
    private const string ReceiptName = "manifest.json";
    private const string InstructionsName = "恢复说明.txt";
    private const int ReceiptVersion = 1;
    private sealed record FileEntry(string RelativePath, bool Directory, long Bytes, string Sha256);
    private sealed record ContentIdentity(bool Existed, bool IsDirectory, long Bytes, string Sha256);
    private sealed record Target(string Original, string Copy, bool Existed, bool IsDirectory, long Bytes)
    {
        public FileEntry[]? Entries { get; init; }
        [System.Text.Json.Serialization.JsonIgnore]
        public ContentIdentity Identity => Identify(Existed, IsDirectory, Entries ?? throw new InvalidDataException("备份缺少内容清单。"));
    }
    private sealed record Receipt(string Binding, DateTimeOffset Created, Target[] Targets)
    {
        public int FormatVersion { get; init; }
    }

    private static readonly string[] RepairConfigurationPaths = ComfyUpdateCoordinator.ConfigurationPaths.Where(path => path != "user")
        .Concat([".anima-constraints.txt", "custom_nodes/skip_download_model", "custom_nodes/" + ResourceInspectionExtension.DirectoryName]).ToArray();
    private static readonly JsonSerializerOptions CompactJson = new(JsonFile.Options) { WriteIndented = false };

    private static string Destination(InstallationPlan plan)
    {
        if (!Guid.TryParseExact(plan.ExternalRepairBackupId, "N", out _))
            throw new InvalidDataException("修复计划缺少备份身份，请重新检查后确认。");
        return Path.Combine(plan.RuntimeRoot, "external-repair-backups", plan.ExternalRepairBackupId);
    }

    public static string Preview(InstallationPlan plan) => !plan.Fresh && plan.CreateConfig().ExternalEnvironmentMode == "repair"
        ? "修复前会备份完整的独立 Python、所选节点和环境配置。模型、作品和 user 目录保持原位。备份与恢复说明保存在：" + Destination(plan) : "";

    private static List<(string Original, string Copy)> Sources(InstallationPlan plan, IReadOnlyList<NodeInstallPlan> nodes, bool legacy = false)
    {
        var config = plan.CreateConfig();
        if (plan.Fresh || config.ExternalEnvironmentMode != "repair") throw new InvalidOperationException("备份必须来自已确认的外部修复计划。");
        var destination = Path.GetFullPath(Destination(plan));
        var python = ComfyUpdateCoordinator.IndependentPythonDirectory(config);
        var comfy = Path.GetFullPath(config.ComfyRoot);
        foreach (var protectedRoot in new[] { comfy, python })
            if (destination.Equals(protectedRoot, StringComparison.OrdinalIgnoreCase)
                || destination.StartsWith(Path.TrimEndingDirectorySeparator(protectedRoot) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new IOException("修复备份目录必须位于 ComfyUI 和独立 Python 之外。");
        RejectLinkedParents(destination);
        var sources = new List<(string Original, string Copy)> { (python, "python") };
        foreach (var node in nodes.OrderBy(item => item.Repository.Id, StringComparer.Ordinal))
            sources.Add((node.Directory, "nodes/" + node.Repository.Id));
        var configuration = legacy ? ComfyUpdateCoordinator.ConfigurationPaths.Concat([".anima-constraints.txt", ".anima-revision.json",
            "custom_nodes/skip_download_model", "custom_nodes/" + ResourceInspectionExtension.DirectoryName]) : RepairConfigurationPaths;
        foreach (var relative in configuration)
            sources.Add((Safety.Under(comfy, relative), "configuration/" + relative));
        ValidateTargets(config, sources, legacy);
        return sources;
    }

    public static async Task<PreflightResult> ReviewSpaceAsync(InstallationPlan plan, PreflightResult preflight, CancellationToken ct)
    {
        if (plan.Fresh || plan.CreateConfig().ExternalEnvironmentMode != "repair") return preflight;
        await ImportedPython.ValidateForWriteAsync(plan.CreateConfig(), ct);
        var destination = Destination(plan);
        if (Directory.Exists(destination))
            return preflight with { Issues = preflight.Issues.Add(new("repair_backup", "继续时将校验并复用已有修复备份：" + destination, false)) };
        var bytes = await Task.Run(() => Sources(plan, Installer.PlanNodes(plan.ComfyRoot, plan.ResolvedRuntime
            ?? throw new InvalidDataException("修复计划尚未固定节点版本。"))).Sum(item =>
        {
            ct.ThrowIfCancellationRequested();
            RejectLinkedParents(item.Original);
            return Directory.Exists(item.Original) ? Measure(item.Original, true, ct) : File.Exists(item.Original) ? Measure(item.Original, false, ct) : 0;
        }), ct);
        var volume = DownloadDiskSpace.VolumeRoot(destination);
        var volumes = preflight.Volumes.ToList();
        var index = volumes.FindIndex(v => string.Equals(v.Volume, volume, StringComparison.OrdinalIgnoreCase));
        var available = await DownloadDiskSpace.AvailableForPlanningAsync(destination, ct);
        var needed = checked(bytes + (index < 0 ? 256L * 1024 * 1024 : volumes[index].RequiredBytes));
        var estimate = new VolumeEstimate(volume, needed, available);
        if (index < 0) volumes.Add(estimate); else volumes[index] = estimate;
        var detail = $"修复备份需 {bytes / 1073741824d:N2} GiB，加上安装空间共需 {needed / 1073741824d:N2} GiB，{volume} 可用 {available / 1073741824d:N2} GiB。备份目录：" + destination;
        return preflight with { Volumes = volumes.ToImmutableArray(), Issues = preflight.Issues.Add(new("repair_backup", detail, available < needed)) };
    }

    internal static async Task<string> EnsureAsync(InstallationPlan plan, IReadOnlyList<NodeInstallPlan> nodes,
        IEnumerable<VolumeEstimate> installSpace, Action<string> log, CancellationToken ct)
    {
        var config = plan.CreateConfig();
        var comfy = Path.GetFullPath(config.ComfyRoot);
        await ImportedPython.ValidateForWriteAsync(config, ct);
        var sources = Sources(plan, nodes);
        var destination = Path.GetFullPath(Destination(plan));
        string Binding(IEnumerable<(string Original, string Copy)> items, bool legacy = false) => Hash(new
        {
            plan.ExternalRepairBackupId, Root = comfy, Python = config.Python, plan.Purpose,
            Sources = items.Select(item => new { item.Original, item.Copy }),
            Nodes = nodes.OrderBy(node => node.Repository.Id, StringComparer.Ordinal).Select(node => node.Repository),
        }, legacy);
        var binding = Binding(sources);

        using var lease = await DownloadTargetLease.AcquireAsync(destination, ct);
        return await Task.Run(() => CreateOrReuse(), ct);

        string CreateOrReuse()
        {
            ct.ThrowIfCancellationRequested();
            if (Directory.Exists(destination))
            {
                var receipt = ReadReceipt(destination);
                if (receipt.FormatVersion == 0)
                {
                    var previous = Sources(plan, nodes, legacy: true);
                    if (receipt.Binding != Binding(previous, legacy: true) || !TargetPaths(receipt).SequenceEqual(previous))
                        throw new InvalidDataException("旧修复备份与当前计划不匹配，已保留：" + destination);
                    // Historical byte counts cannot prove an old backup is unmodified. Only
                    // promote it when every retained copy exactly matches the still-live source.
                    var promoted = sources.Select(item =>
                    {
                        var original = receipt.Targets.Single(target => target.Copy == item.Copy);
                        var (identity, entries) = Capture(Safety.Under(destination, item.Copy), ct);
                        if (identity.Existed != original.Existed || identity.IsDirectory != original.IsDirectory || identity.Bytes != original.Bytes
                            || Capture(item.Original, ct).Identity != identity)
                            throw new InvalidDataException("旧修复备份无内容校验，且当前环境已发生变化。请按备份目录的说明手工检查：" + destination);
                        return original with { Entries = entries };
                    }).ToArray();
                    receipt = new(binding, receipt.Created, promoted) { FormatVersion = ReceiptVersion };
                    JsonFile.WriteRecoverable(Path.Combine(destination, ReceiptName), receipt);
                    log("已用未修改的环境内容校验并升级旧备份清单：" + destination);
                }
                if (receipt.FormatVersion != ReceiptVersion || receipt.Binding != binding || !TargetPaths(receipt).SequenceEqual(sources))
                    throw new InvalidDataException("原修复备份与当前计划不匹配，请检查备份记录：" + destination);
                VerifyCopies(destination, receipt, ct);
                return destination;
            }
            var stage = destination + ".preparing";
            var owner = Path.Combine(stage, ".anima-backup-owner");
            if (Directory.Exists(stage))
            {
                RejectLinkedParents(owner);
                if (!File.Exists(owner) || File.ReadAllText(owner) != binding)
                    throw new IOException("未完成的备份位于其他任务目录，已保留：" + stage);
                ClearStaging(stage, destination);
            }
            var targets = sources.Select(item =>
            {
                RejectLinkedParents(item.Original);
                var isDirectory = Directory.Exists(item.Original);
                var exists = isDirectory || File.Exists(item.Original);
                return new Target(item.Original, item.Copy, exists, isDirectory, exists ? Measure(item.Original, isDirectory, ct) : 0);
            }).ToArray();
            var volume = DownloadDiskSpace.VolumeRoot(destination);
            var reserve = installSpace.FirstOrDefault(v => string.Equals(v.Volume, volume, StringComparison.OrdinalIgnoreCase))?.RequiredBytes ?? 256L * 1024 * 1024;
            var bytes = targets.Sum(item => item.Bytes);
            var needed = checked(bytes + reserve);
            var available = DownloadDiskSpace.AvailableForPlanningAsync(destination, ct).GetAwaiter().GetResult();
            if (available < needed)
                throw new IOException($"修复备份需 {bytes / 1073741824d:N2} GiB，加上安装空间共需 {needed / 1073741824d:N2} GiB，{volume} 可用 {available / 1073741824d:N2} GiB。请释放空间再继续。");
            log($"正在备份独立 Python、所选节点和配置（{bytes / 1073741824d:N2} GiB）：{destination}");
            Directory.CreateDirectory(stage);
            File.WriteAllText(owner, binding);
            try
            {
                for (var index = 0; index < targets.Length; index++)
                {
                    ct.ThrowIfCancellationRequested();
                    var item = targets[index];
                    var copy = Safety.Under(stage, item.Copy);
                    if (item.Existed) Copy(item.Original, copy, item.IsDirectory, ct);
                    var (identity, entries) = Capture(copy, ct);
                    if (identity.Existed != item.Existed || identity.IsDirectory != item.IsDirectory || identity.Bytes != item.Bytes
                        || Capture(item.Original, ct).Identity != identity)
                        throw new IOException("备份过程中源内容发生变化，请关闭占用程序后重试：" + item.Original);
                    targets[index] = item with { Entries = entries };
                }
                var receipt = new Receipt(binding, DateTimeOffset.UtcNow, targets) { FormatVersion = ReceiptVersion };
                JsonFile.Write(Path.Combine(stage, ReceiptName), receipt);
                var instructions = new List<string>
                {
                    "外部 ComfyUI 修复前备份", "1. 关闭启动器、原整合包和使用此 Python 的所有服务。",
                    "2. 对下列原路径逐项操作。若原路径现在存在，先将其移到单独目录保存。对于有备份的项，将备份文件或整个目录复制回原路径。",
                    "3. 标为“原先不存在”的项仅移出原路径。处理完成后按原整合包方式启动并验证。"
                };
                instructions.AddRange(targets.Select(item => item.Existed
                    ? "备份 " + item.Copy + " → 原路径 " + item.Original : "原先不存在：" + item.Original));
                File.WriteAllLines(Path.Combine(stage, InstructionsName), instructions, Encoding.UTF8);
                ct.ThrowIfCancellationRequested();
                Directory.Move(stage, destination);
                return destination;
            }
            finally
            {
                if (Directory.Exists(stage)) ClearStaging(stage, destination);
            }
        }
    }

    private static Receipt ReadReceipt(string directory)
    {
        var file = Path.Combine(directory, ReceiptName);
        RejectLinkedParents(file);
        RejectLinkedParents(Path.Combine(directory, InstructionsName));
        if (!File.Exists(Path.Combine(directory, InstructionsName))) throw new InvalidDataException("修复备份缺少恢复说明：" + directory);
        var receipt = JsonFile.Read<Receipt>(file);
        if (string.IsNullOrWhiteSpace(receipt.Binding) || receipt.Targets is null || receipt.Targets.Length == 0
            || receipt.Targets.Any(t => t is null || string.IsNullOrWhiteSpace(t.Original) || string.IsNullOrWhiteSpace(t.Copy)
                || t.Bytes < 0 || t.Entries?.Any(entry => entry is null || entry.RelativePath is null || entry.Sha256 is null || entry.Bytes < 0) == true))
            throw new InvalidDataException("修复备份缺少目标清单：" + directory);
        return receipt;
    }

    private static IEnumerable<(string Original, string Copy)> TargetPaths(Receipt receipt) => receipt.Targets.Select(t => (t.Original, t.Copy));

    private static void ValidateTargets(LauncherConfig config, IEnumerable<(string Original, string Copy)> source, bool legacy = false)
    {
        var targets = source.ToArray();
        if (targets.Select(t => t.Copy).Distinct(StringComparer.OrdinalIgnoreCase).Count() != targets.Length
            || targets.Count(t => t.Copy == "python") != 1)
            throw new InvalidDataException("修复备份的目标重复或缺少 Python。");
        var nodeRoot = Path.Combine(config.ComfyRoot, "custom_nodes");
        foreach (var (original, copy) in targets)
        {
            var allowed = copy switch
            {
                "python" => ImportedPython.IsRecoveryDirectory(config, original),
                _ when copy.StartsWith("nodes/", StringComparison.Ordinal) => copy.Length > 6 && copy[6..].All(ch => char.IsAsciiLetterOrDigit(ch) || ch is '_' or '-' or '.')
                    && copy[6..] is not ("." or "..") && LauncherUpdateStore.SamePath(Path.GetDirectoryName(original)!, nodeRoot),
                _ when copy.StartsWith("configuration/", StringComparison.Ordinal) => (RepairConfigurationPaths.Contains(copy[14..], StringComparer.Ordinal)
                    || legacy && copy[14..] is "user" or ".anima-revision.json")
                    && LauncherUpdateStore.SamePath(original, Safety.Under(config.ComfyRoot, copy[14..])),
                _ => false
            };
            if (!Path.IsPathFullyQualified(original) || !allowed || targets.Any(other => other.Copy != copy && SameOrInside(original, other.Original)))
                throw new InvalidDataException("修复备份目标超出允许范围或路径重叠：" + original);
        }
    }

    private static bool SameOrInside(string path, string parent) => LauncherUpdateStore.SamePath(path, parent)
        || Path.GetFullPath(path).StartsWith(Path.TrimEndingDirectorySeparator(Path.GetFullPath(parent)) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);

    private static void VerifyCopies(string destination, Receipt receipt, CancellationToken ct)
    {
        foreach (var item in receipt.Targets)
        {
            var expected = item.Identity;
            if (expected.Bytes != item.Bytes || Capture(Safety.Under(destination, item.Copy), ct).Identity != expected)
                throw new InvalidDataException("修复备份内容与清单不符，已保留：" + item.Copy);
        }
    }

    private static string Hash<T>(T value, bool legacy = false) => Convert.ToHexString(
        SHA256.HashData(JsonSerializer.SerializeToUtf8Bytes(value, legacy ? JsonFile.Options : CompactJson)));

    private static ContentIdentity Identify(bool exists, bool directory, FileEntry[] entries) => new(exists, directory,
        entries.Sum(item => item.Bytes), Hash(entries));

    private static (ContentIdentity Identity, FileEntry[] Entries) Capture(string path, CancellationToken ct)
    {
        RejectLinkedParents(path);
        var directory = Directory.Exists(path);
        var exists = directory || File.Exists(path);
        var entries = new List<FileEntry>();
        if (exists) Visit(path, "");
        var sorted = entries.OrderBy(item => item.RelativePath, StringComparer.Ordinal).ToArray();
        return (Identify(exists, directory, sorted), sorted);

        void Visit(string entry, string relative)
        {
            ct.ThrowIfCancellationRequested();
            var attributes = File.GetAttributes(entry);
            if ((attributes & FileAttributes.ReparsePoint) != 0) throw new IOException("修复备份不支持符号链接或联接目录：" + entry);
            if ((attributes & FileAttributes.Directory) != 0)
            {
                entries.Add(new(relative, true, 0, ""));
                foreach (var child in Directory.EnumerateFileSystemEntries(entry))
                    Visit(child, relative.Length == 0 ? Path.GetFileName(child) : relative + "/" + Path.GetFileName(child));
                return;
            }
            using var stream = new FileStream(entry, FileMode.Open, FileAccess.Read, FileShare.Read, 128 * 1024, FileOptions.SequentialScan);
            using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            var buffer = ArrayPool<byte>.Shared.Rent(128 * 1024);
            try
            {
                var length = stream.Length;
                int read;
                while ((read = stream.Read(buffer, 0, buffer.Length)) != 0)
                {
                    ct.ThrowIfCancellationRequested();
                    hash.AppendData(buffer.AsSpan(0, read));
                }
                if (stream.Position != length || stream.Length != length) throw new IOException("读取期间内容发生变化：" + entry);
                entries.Add(new(relative, false, length, Convert.ToHexString(hash.GetHashAndReset())));
            }
            finally { ArrayPool<byte>.Shared.Return(buffer); }
        }
    }

    private static void Copy(string source, string destination, bool directory, CancellationToken ct)
    {
        RejectLinkedParents(source);
        RejectLinkedParents(destination);
        Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
        CopyEntry(source, destination, directory);

        void CopyEntry(string entry, string target, bool isDirectory)
        {
            ct.ThrowIfCancellationRequested();
            ComfyUpdateCoordinator.RejectLink(entry);
            if (isDirectory)
            {
                Directory.CreateDirectory(target);
                foreach (var child in Directory.EnumerateFileSystemEntries(entry))
                    CopyEntry(child, Path.Combine(target, Path.GetFileName(child)), Directory.Exists(child));
                return;
            }
            File.Copy(entry, target);
            var attributes = File.GetAttributes(target);
            var readOnly = (attributes & FileAttributes.ReadOnly) != 0;
            if (readOnly) File.SetAttributes(target, attributes & ~FileAttributes.ReadOnly);
            try
            {
                using var copy = new FileStream(target, FileMode.Open, FileAccess.Write, FileShare.Read);
                copy.Flush(flushToDisk: true);
            }
            finally { if (readOnly) File.SetAttributes(target, attributes); }
        }
    }

    private static void RejectLinkedParents(string path)
    {
        for (var current = Path.GetFullPath(path); current is not null; current = Path.GetDirectoryName(current))
        {
            try { ComfyUpdateCoordinator.RejectLink(current); }
            catch (Exception error) when (error is FileNotFoundException or DirectoryNotFoundException) { }
        }
    }

    private static long Measure(string path, bool directory, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        ComfyUpdateCoordinator.RejectLink(path);
        if (!directory) return new FileInfo(path).Length;
        long size = 0;
        foreach (var entry in Directory.EnumerateFileSystemEntries(path))
            size = checked(size + Measure(entry, Directory.Exists(entry), ct));
        return size;
    }

    private static void ClearStaging(string stage, string destination)
    {
        if (Path.GetFullPath(stage) != Path.GetFullPath(destination) + ".preparing")
            throw new IOException("备份暂存路径不匹配。");
        RejectLinkedParents(stage);
        InstallationTemporaryDirectory.DeleteTree(stage, stage);
    }
}
