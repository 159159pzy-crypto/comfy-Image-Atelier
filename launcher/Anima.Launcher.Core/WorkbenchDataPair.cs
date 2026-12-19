using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

/// <summary>Only Python converts data. Desktop code consumes the same committed decision.</summary>
internal static class WorkbenchDataPair
{
    private const string Managed = ".atelier-pairs";
    private const string SnapshotError = "无法确认工作台使用的资料格式。请恢复完整的工作台快照和配套的 payload.zip，再重试。";
    internal static readonly JsonDocumentOptions PairOptions = new() { AllowDuplicateProperties = false };

    internal static bool Supported(LauncherConfig config) =>
        !string.IsNullOrWhiteSpace(config.AppRoot) && File.Exists(Path.Combine(config.AppRoot, "anima_webui", "data_pair.py"));

    // Recovery can publish a legacy writer before the previous launcher has
    // repaired its extracted resources. A missing module alone proves nothing.
    // Both generations can identify as 2.0.0. Match the actual snapshot,
    // which can also be pinned to a different version from the executable.
    internal static bool RecoverySupported(LauncherConfig config, string previousVersion, string stateDirectory)
    {
        if (string.IsNullOrWhiteSpace(config.AppRoot))
        {
            // A first update of the original 1.x packages may have no extracted
            // path at all. Only those versions unambiguously predate pairing.
            var version = LauncherUpdates.ParseVersion(previousVersion);
            if (version.Major == 1 && version <= new Version(1, 9, 0)) return false;
            throw new InvalidDataException(SnapshotError);
        }

        return InstalledSupport(config.AppRoot, stateDirectory) ?? throw new InvalidDataException(SnapshotError);
    }

    // Source checkouts have no package receipt. Their ordinary version switches
    // keep feature detection, but they cannot vouch for an installed rollback.
    internal static bool? InstalledSupport(string appRoot, string stateDirectory)
    {
        if (string.IsNullOrWhiteSpace(appRoot) || !Path.IsPathFullyQualified(appRoot)) return null;
        var app = new DirectoryInfo(appRoot);
        if (app.Parent is not { Parent: { } versions } bundle
            || !LauncherUpdateStore.SamePath(versions.FullName, Path.Combine(stateDirectory, "versions")))
            return null;
        var packaged = Regex.IsMatch(bundle.Name, @"^[0-9]+\.[0-9]+\.[0-9]+-[0-9a-fA-F]{16}$");
        var extracted = Regex.IsMatch(app.Name, "^app-[0-9a-f]{16}$", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        if (!packaged && !extracted) return null;
        if (!packaged || !extracted) throw new InvalidDataException(SnapshotError);
        try
        {
            LauncherUpdateStore.RequireNoLinks(Path.Combine(app.FullName, "anima_webui"));
            using var payload = OpenFile(Path.Combine(bundle.FullName, "payload.zip"));
            var id = Convert.ToHexString(SHA256.HashData(payload))[..16];
            if (!app.Name.Equals("app-" + id, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException(SnapshotError);
            payload.Position = 0;
            using var zip = new ZipArchive(payload, ZipArchiveMode.Read);
            var index = zip.Entries.ToLookup(entry => entry.FullName.Replace('\\', '/'), StringComparer.OrdinalIgnoreCase);
            Match("run.py");
            Match("anima_webui/server.py");
            return Match("anima_webui/data_pair.py", optional: true);

            bool Match(string name, bool optional = false)
            {
                var entries = index[name].Take(2).ToArray();
                var file = Path.Combine(app.FullName, name);
                if (optional && entries.Length == 0)
                {
                    try { File.GetAttributes(file); }
                    catch (FileNotFoundException) { return false; }
                    throw new InvalidDataException(SnapshotError);
                }
                if (entries.Length != 1) throw new InvalidDataException(SnapshotError);
                using var installed = OpenFile(file);
                using var original = entries[0].Open();
                if (entries[0].Length != installed.Length
                    || !SHA256.HashData(original).AsSpan().SequenceEqual(SHA256.HashData(installed)))
                    throw new InvalidDataException(SnapshotError);
                return true;
            }

            static FileStream OpenFile(string path)
            {
                if ((File.GetAttributes(path) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                    throw new InvalidDataException(SnapshotError);
                return File.OpenRead(path);
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        { throw new InvalidDataException(SnapshotError, error); }
    }

    // A launcher can be updated before the first setup. With no previous
    // installation or data there is nothing to convert; Python will own the
    // first selection under its ordinary directory lock when setup is ready.
    internal static bool CanDeferFirstSelection(LauncherConfig previous, LauncherConfig target)
    {
        static bool Unconfigured(LauncherConfig config) =>
            !config.SetupComplete && !config.InstallPending && !config.ManagedComfy && !config.PythonExplicit
            && config.ExternalEnvironmentMode is null
            && string.IsNullOrWhiteSpace(config.ComfyRoot) && string.IsNullOrWhiteSpace(config.Python)
            && string.IsNullOrWhiteSpace(config.InstallRoot) && string.IsNullOrWhiteSpace(config.RuntimeRoot);

        if (previous.WebPort != target.WebPort || !Supported(target) || !Unconfigured(previous) || !Unconfigured(target)) return false;
        if (!Path.IsPathFullyQualified(previous.DataDir) || !Path.IsPathFullyQualified(target.DataDir)
            || !LauncherUpdateStore.SamePath(previous.DataDir, target.DataDir)) return false;

        var root = new DirectoryInfo(target.DataDir);
        if (root.Parent is null)
            throw new InvalidDataException("请指定单独的工作台资料目录。");
        // Directory.Exists also returns false on access errors. Only an absent
        // path or an enumerable empty directory (including hidden files) is safe.
        var present = false;
        for (var part = root; part is not null; part = part.Parent)
        {
            FileAttributes attributes;
            try { attributes = File.GetAttributes(part.FullName); }
            catch (Exception error) when (part.Parent is not null && error is (FileNotFoundException or DirectoryNotFoundException))
            { continue; }
            if ((attributes & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != FileAttributes.Directory)
                throw new InvalidDataException("工作台资料路径不是独立目录，请先核对原有资料。");
            if (part == root) present = true;
        }
        return !present || !root.EnumerateFileSystemInfos().Any();
    }

    internal static void ValidateRoot(string directory)
    {
        if (string.IsNullOrWhiteSpace(directory)) return;
        if (!Path.IsPathFullyQualified(directory) ||
            ExternalWorkbench.ResolveDirectory(directory).Split(Path.DirectorySeparatorChar).Contains(Managed, StringComparer.OrdinalIgnoreCase))
            throw new InvalidDataException("请指定工作台的完整资料根目录，不能单独打开版本子目录。");
    }

    internal static string Pointer(LauncherConfig config) => Path.Combine(config.DataDir, Managed, "pair.json");

    private static bool MatchesMarker(string path, string identity)
    {
        var marker = new FileInfo(path);
        return marker.Exists && !marker.Attributes.HasFlag(FileAttributes.ReparsePoint)
            && marker.Length == identity.Length && File.ReadAllText(path) == identity;
    }

    private static bool MatchesActivation(string directory, string slot)
    {
        var activation = new FileInfo(Path.Combine(directory, "activated"));
        if (!activation.Exists || activation.Attributes.HasFlag(FileAttributes.ReparsePoint) || activation.Length > 2048)
            return false;
        using var ticket = JsonDocument.Parse(File.ReadAllBytes(activation.FullName), PairOptions);
        return ticket.RootElement.GetPropertyCount() == 1
            && ticket.RootElement.GetProperty("slot").GetString() == slot;
    }

    // A healthy creative store can identify a running workbench when history failed
    // to open. This evidence never selects a directory for desktop writes or updates.
    private static bool MatchesCreativeOnly(string path, JsonElement record, string id)
    {
        var database = new FileInfo(Path.Combine(path, "creative.sqlite3"));
        return database.Exists && !database.Attributes.HasFlag(FileAttributes.ReparsePoint)
            && MatchesActivation(Path.GetDirectoryName(path)!, record.GetProperty("slot").GetString()!)
            && MatchesMarker(Path.Combine(path, ".creative.sqlite3.atelier"),
                $"v1:{record.GetProperty("library_id").GetString()}:{id}");
    }

    private static string ValidateCurrent(string root, JsonElement record, JsonElement? health)
    {
        var slot = record.GetProperty("slot").GetString();
        var id = record.GetProperty("library_id").GetString();
        if (!Guid.TryParseExact(slot, "N", out _) || !Guid.TryParseExact(id, "N", out _))
            throw new InvalidDataException("资料版本或标识损坏。");
        var path = Path.Combine(ExternalWorkbench.ResolveDirectory(root), Managed, slot!, "current");
        if (!string.Equals(ExternalWorkbench.ResolveDirectory(path), path, StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("无法确认工作台资料目录。");
        if (health is { } live)
        {
            var capabilities = live.GetProperty("capabilities");
            var history = live.GetProperty("library_id").GetString();
            var local = capabilities.GetProperty("local_read").GetBoolean();
            if (live.TryGetProperty("creative_id", out var reported))
            {
                var creative = reported.GetString();
                var reads = capabilities.GetProperty("creative_read").GetBoolean();
                var writes = capabilities.GetProperty("creative_write").GetBoolean();
                if (reads != (creative is not null) || writes && !reads
                    || creative is not null && (!Guid.TryParseExact(creative, "N", out _)
                        || creative != record.GetProperty("creative_id").GetString()))
                    throw new InvalidDataException("创作库身份与工作台能力或配对记录不符。");
                if (history is null && !local && creative is not null
                    && !capabilities.GetProperty("local_write").GetBoolean()
                    && !capabilities.GetProperty("generate").GetBoolean()
                    && MatchesCreativeOnly(path, record, creative)) return path;
            }
            // Older health responses identify only the history library.
            if (history != id || !local) throw new InvalidDataException("工作台与当前资料配对不符。");
        }
        if (!MatchesMarker(Path.Combine(path, ".history.sqlite3.atelier"), "v1:" + id))
            throw new InvalidDataException("无法确认工作台资料归属。");
        return path;
    }

    internal static string ActiveDirectory(LauncherConfig config) => ActiveDirectory(config, null);

    internal static void ValidateSelection(LauncherConfig config) => ActiveDirectory(config, null, writing: true);

    private static void RequireActivation(string root, JsonElement state)
    {
        // Use the published format-1 fields, never a partially readable pointer.
        // Python is responsible for hashing the copies during an actual handover.
        static bool Hex(string? value, int length) =>
            value?.Length == length && value.All(char.IsAsciiHexDigitLower);
        static bool DatabaseFile(string name) => name is
            "history.sqlite3" or "history.sqlite3-shm" or "history.sqlite3-wal" or "history.sqlite3-journal" or
            "creative.sqlite3" or "creative.sqlite3-shm" or "creative.sqlite3-wal" or "creative.sqlite3-journal" or
            ".history.sqlite3.atelier" or ".creative.sqlite3.atelier";
        var slot = state.GetProperty("slot").GetString();
        var legacy = state.GetProperty("legacy");
        if (!Hex(slot, 32) || !Hex(state.GetProperty("library_id").GetString(), 32)
            || !Hex(state.GetProperty("creative_id").GetString(), 32)
            || !Hex(state.GetProperty("verification").GetString(), 64)
            || state.TryGetProperty("inactive_digest", out var digest) && !Hex(digest.GetString(), 64)
            || state.GetProperty("had_history").GetBoolean() != legacy.TryGetProperty("history.sqlite3", out _)
            || legacy.EnumerateObject().Any(item => !DatabaseFile(item.Name) || !Hex(item.Value.GetString(), 64)))
            throw new InvalidDataException("工作台资料配对记录损坏。");
        var directory = Path.Combine(ExternalWorkbench.ResolveDirectory(root), Managed, slot!);
        var verification = new FileInfo(Path.Combine(directory, "verification.json"));
        if (!string.Equals(ExternalWorkbench.ResolveDirectory(directory), directory, StringComparison.OrdinalIgnoreCase)
            || !verification.Exists || verification.Attributes.HasFlag(FileAttributes.ReparsePoint)
            || !MatchesActivation(directory, slot!))
            throw new InvalidDataException("工作台资料尚未完成启用，请先使用配套版本重新启动。");
    }

    private static string ActiveDirectory(LauncherConfig config, JsonElement? health, bool writing = false)
    {
        ValidateRoot(config.DataDir);
        var pointer = Pointer(config);
        if (!File.Exists(pointer))
        {
            if (health is not null) throw new InvalidDataException("找不到当前工作台的配对记录。");
            var managed = Path.GetDirectoryName(pointer)!;
            // An interrupted first conversion never transferred ownership. A missing
            // pointer without the preparation record is a different, unsafe case.
            if (Directory.Exists(managed) && (Supported(config) || !File.Exists(Path.Combine(managed, "preparing.json"))))
                throw new InvalidDataException("工作台资料尚未完成核对，请先使用配套版本重新启动。");
            return config.DataDir;
        }
        if (new FileInfo(pointer).LinkTarget is not null || new FileInfo(pointer).Length > 16384)
            throw new InvalidDataException("资料配对记录异常。");
        try
        {
            using var doc = JsonDocument.Parse(File.ReadAllBytes(pointer), PairOptions);
            var state = doc.RootElement;
            var current = Supported(config);
            if (state.GetProperty("format").GetInt32() != 1 ||
                state.GetProperty("active").GetString() != (current ? "current" : "legacy"))
                throw new InvalidDataException("程序与工作台资料未配对，请先通过版本切换核对资料。");
            if (writing) RequireActivation(config.DataDir, state);
            return current ? ValidateCurrent(config.DataDir, state, health) : config.DataDir;
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or JsonException or FormatException)
        {
            throw new InvalidDataException("资料配对记录损坏，请保留完整目录。", e);
        }
    }

    /// <summary>Keep the chosen folder stable across file pickers and delayed saves.</summary>
    internal sealed class SettingsDirectory
    {
        private readonly LauncherConfig config;
        private readonly string root;
        private readonly string active;
        internal string Folder { get; }

        internal SettingsDirectory(LauncherConfig source, string name)
        {
            if (string.IsNullOrWhiteSpace(source.DataDir)) throw new ArgumentException("未设置工作台数据目录。");
            config = source.Clone();
            ExternalWorkbench.ValidateDataDirectory(config);
            root = ExternalWorkbench.ResolveDirectory(config.DataDir);
            active = ExternalWorkbench.ResolveDirectory(ActiveDirectory(config));
            Folder = Path.Combine(active, name);
        }

        private FileStream OpenHandover()
        {
            ExternalWorkbench.ValidateDataDirectory(config);
            if (!string.Equals(root, ExternalWorkbench.ResolveDirectory(config.DataDir), StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("工作台资料目录已变化，请重新打开设置。");
            var gate = new FileInfo(Path.Combine(root, ".atelier.lock"));
            if (gate.LinkTarget is not null || gate.Exists && gate.Attributes.HasFlag(FileAttributes.ReparsePoint))
                throw new InvalidDataException("工作台资料锁不能指向其他文件。");
            if (gate.Exists) return new(gate.FullName, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite);
            if (!string.Equals(root, active, StringComparison.OrdinalIgnoreCase) || Directory.Exists(Path.Combine(root, Managed)))
                throw new InvalidDataException("工作台资料锁缺失，请先通过工作台核对资料。");
            // A legacy-only installation has no service lock. CreateNew/None ensures
            // only this handle can own that name, even if the first conversion races us.
            Directory.CreateDirectory(root);
            return new(gate.FullName, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None, 1, FileOptions.DeleteOnClose);
        }

        internal IDisposable BeginWrite(string lockFile, FileOptions options = FileOptions.None)
        {
            // Byte zero belongs to the live service. Python holds byte one only while
            // verifying or changing the selection, before taking any per-file locks.
            var handover = OpenHandover();
            try
            {
                if (OperatingSystem.IsWindows()) handover.Lock(1, 1);
                var current = ActiveDirectory(config, null, writing: true);
                if (!string.Equals(active, ExternalWorkbench.ResolveDirectory(current), StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("工作台资料版本已切换，请重新打开设置。");
                if (Directory.CreateDirectory(Folder).Attributes.HasFlag(FileAttributes.ReparsePoint))
                    throw new InvalidDataException("工作台设置目录不能指向其他位置。");
                var mode = options.HasFlag(FileOptions.DeleteOnClose) ? FileMode.CreateNew : FileMode.OpenOrCreate;
                var writer = new FileStream(Path.Combine(Folder, lockFile), mode, FileAccess.Write,
                    FileShare.None, 1, options);
                return new Lease(handover, writer);
            }
            catch { handover.Dispose(); throw; }
        }

        private sealed class Lease(FileStream handover, FileStream writer) : IDisposable
        {
            public void Dispose()
            {
                try { writer.Dispose(); }
                finally { handover.Dispose(); }
            }
        }
    }

    internal static void ValidateLaunch(LauncherConfig config)
    {
        ValidateRoot(config.DataDir);
        LegacyFavoriteJournal.Validate(config);
        // A new executable finishes or retries its own conversion under the root lock.
        if (!Supported(config) && !string.IsNullOrWhiteSpace(config.DataDir)) ActiveDirectory(config);
    }

    internal static bool Matches(JsonElement response, LauncherConfig config)
    {
        if (!Supported(config))
        {
            // Identity is also used for authenticated shutdown. A journal
            // prevents new work or reuse, never the safe stop of its owner.
            ActiveDirectory(config);
            return true;
        }
        var actual = response.GetProperty("active_data_dir").GetString();
        var active = ActiveDirectory(config, response);
        return response.GetProperty("data_format").GetInt32() == 1 && Path.IsPathFullyQualified(actual!)
            && string.Equals(ExternalWorkbench.ResolveDirectory(actual!), active, StringComparison.OrdinalIgnoreCase);
    }
}

public sealed partial class ServiceManager
{
    public void ValidateInstalledWorkbench(string appRoot) =>
        WorkbenchDataPair.InstalledSupport(appRoot, stateDir);

    /// <summary>Reject unsafe legacy targets before disrupting the currently active version.</summary>
    public static void ValidateWorkbenchHandover(LauncherConfig target)
    {
        ValidateStoredSelection(target);
        ExternalWorkbench.RequireWorkbenchRuntime(target);
    }

    // A stopped, unpaired installation can be restored without ever executing
    // the draft interpreter. Actual data selection still needs a trusted runtime.
    internal static void ValidateStoredSelection(LauncherConfig target)
    {
        ExternalWorkbench.ValidateDataDirectory(target);
        LegacyFavoriteJournal.Validate(target);
    }

    /// <summary>Before publishing an update, including when the workbench was stopped.</summary>
    public async Task SelectWorkbenchDataAsync(LauncherConfig previous, LauncherConfig target, RuntimeManifest manifest,
        CancellationToken ct, bool stoppedForUpdate = false)
    {
        ValidateWorkbenchHandover(target);
        var installed = WorkbenchDataPair.InstalledSupport(target.AppRoot, stateDir);
        var current = installed ?? WorkbenchDataPair.Supported(target);
        if (stoppedForUpdate && current && WorkbenchDataPair.CanDeferFirstSelection(previous, target)) return;
        if (!current && !File.Exists(WorkbenchDataPair.Pointer(target)))
        {
            WorkbenchDataPair.ValidateLaunch(target);
            return;
        }
        if (!current && !(WorkbenchDataPair.InstalledSupport(previous.AppRoot, stateDir) ?? WorkbenchDataPair.Supported(previous)))
        {
            // Both programs are legacy. They can reuse only an already verified legacy selection.
            WorkbenchDataPair.ValidateLaunch(target);
            return;
        }
        var verifier = current ? target : previous;
        if (!string.Equals(ExternalWorkbench.ResolveDirectory(target.DataDir),
                           ExternalWorkbench.ResolveDirectory(verifier.DataDir), StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("回退资料目录与当前版本不一致。");
        if (!ExternalWorkbench.UsesIsolatedRuntime(verifier) && string.IsNullOrWhiteSpace(verifier.Python))
            throw new IOException("尚未准备可核对已有资料的工作台运行时。请保留原目录，准备好工作台后再更新。");
        var python = await WorkbenchInterpreterAsync(verifier, manifest, ct);
        await RunSelectionAsync(verifier, target, python.Python, requirePointer: true, ct, installed);
    }

    // During package recovery the bundled program is the only trusted
    // verifier. Never install a runtime or start ComfyUI to perform this check.
    internal async Task RestoreWorkbenchDataAsync(LauncherConfig target, string appRoot, RuntimeManifest runtime,
        string previousVersion, bool expectedCurrent, CancellationToken ct)
    {
        ValidateWorkbenchHandover(target);
        var verifier = target.Clone();
        verifier.AppRoot = appRoot;
        RuntimePolicies.ValidateWorkbenchDirectory(appRoot);
        if (!WorkbenchDataPair.Supported(verifier))
            throw new IOException("请从支持资料配对的新版启动器重新打开，以便恢复上一版本。");
        var python = await ExternalWorkbench.LocalPythonAsync(verifier, runtime, stateDir, ct);
        if (WorkbenchDataPair.RecoverySupported(target, previousVersion, stateDir) != expectedCurrent)
            throw new InvalidDataException("恢复期间上一版本工作台已发生变化，请核对安装包后再重试。");
        var requirePointer = expectedCurrent || File.Exists(WorkbenchDataPair.Pointer(target));
        await RunSelectionAsync(verifier, target, python, requirePointer, ct, expectedCurrent);
    }

    private async Task RunSelectionAsync(LauncherConfig verifier, LauncherConfig target, string python, bool requirePointer,
        CancellationToken ct, bool? verifiedCurrent)
    {
        // A fresh File.Exists failure may interrupt the transition, never retarget it.
        var current = WorkbenchDataPair.Supported(target);
        if (verifiedCurrent is { } expected && current != expected)
            throw new InvalidDataException("工作台文件已变化，请核对目标版本后再切换资料。");
        var generation = current ? "current" : "legacy";
        try
        {
            var output = await Commands.Run(python, [Path.Combine(verifier.AppRoot, "run.py"),
                "--data-dir", target.DataDir, "--select-data", generation],
                verifier.AppRoot, null, ct, WorkbenchEnvironment(verifier));
            using var doc = JsonDocument.Parse(output, WorkbenchDataPair.PairOptions);
            var result = doc.RootElement;
            if (result.GetProperty("active").GetString() != generation || requirePointer && !File.Exists(WorkbenchDataPair.Pointer(target))
                || !string.Equals(ExternalWorkbench.ResolveDirectory(result.GetProperty("active_data_dir").GetString()!),
                                  ExternalWorkbench.ResolveDirectory(WorkbenchDataPair.ActiveDirectory(target)), StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("工作台未确认目标版本的资料。");
        }
        catch (Exception ex) when (ex is CommandFailureException or JsonException or KeyNotFoundException or FormatException)
        {
            throw new IOException("工作台资料核对失败，已保留两个版本的资料。" + ex.Message, ex);
        }
        WorkbenchDataPair.ValidateLaunch(target);
        log(current ? "新版资料副本已核对，升级前资料保留。" : "已选择升级前资料，新版增量保留在独立副本。");
    }
}
