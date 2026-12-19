using System.Text.Json;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

public enum WorkbenchActivity { Unknown, Idle, Busy }

/// <summary>Pure decisions shared by the launcher UI and its regression tests.</summary>
public static class RuntimePolicies
{
    // Installed entry points and transactions written by older launchers do
    // not pass through the interactive configuration reader. Preserve the
    // snapshot itself for recovery, and apply the same access rules to a copy.
    public static LauncherConfig NormalizeUpdateConfig(LauncherConfig source, string stateDir)
    {
        var effective = source.Clone();
        effective.Validate(validateArguments: false);
        EnsureWorkbenchDefaults(effective, "", Path.Combine(stateDir, "data"));
        if (!effective.InstallPending && MissingEnvironmentDecision(effective))
            UseReadOnlyEnvironment(effective, stateDir);
        return effective;
    }

    public static bool MissingEnvironmentDecision(LauncherConfig config) =>
        config.ExternalEnvironmentMode is null && !string.IsNullOrWhiteSpace(config.ComfyRoot) && !ManagedInstallation(config);

    private static bool ManagedInstallation(LauncherConfig config)
    {
        if (!config.ManagedComfy || !Path.IsPathFullyQualified(config.ComfyRoot)) return false;
        try
        {
            var file = Path.Combine(config.ComfyRoot, ".anima-revision.json");
            if (!File.Exists(file) || File.GetAttributes(file).HasFlag(FileAttributes.ReparsePoint)) return false;
            var marker = JsonFile.Read<Repository>(file);
            if (!string.Equals(marker.Id, "ComfyUI", StringComparison.OrdinalIgnoreCase) || string.IsNullOrWhiteSpace(marker.Commit))
                return false;
            Safety.Commit(marker.Commit);
            return true;
        }
        catch (Exception error) when (error is IOException or InvalidDataException or JsonException
            or UnauthorizedAccessException or ArgumentException or NotSupportedException) { return false; }
    }

    public static void UseReadOnlyEnvironment(LauncherConfig config, string stateDirectory)
    {
        config.ExternalEnvironmentMode = "readOnly";
        config.StartOnLaunch = false;
        config.ManagedComfy = false;
        config.RuntimeRoot = ExternalWorkbench.RuntimeRoot(stateDirectory, config.ComfyRoot);
    }

    /// <summary>Restore omitted launcher-owned paths without changing an explicit source checkout or version pin.</summary>
    public static bool EnsureWorkbenchDefaults(LauncherConfig config, string bundledAppRoot, string defaultDataDir)
    {
        var changed = false;
        if (string.IsNullOrWhiteSpace(config.AppRoot))
        {
            config.AppRoot = string.IsNullOrWhiteSpace(config.PinnedAppRoot) ? bundledAppRoot : config.PinnedAppRoot;
            changed = true;
        }
        if (string.IsNullOrWhiteSpace(config.DataDir))
        {
            config.DataDir = defaultDataDir;
            changed = true;
        }
        return changed;
    }

    public static void ValidateWorkbenchDirectory(string appRoot)
    {
        if (string.IsNullOrWhiteSpace(appRoot) || !Path.IsPathFullyQualified(appRoot))
            throw new InvalidDataException("工作台资源目录未配置为有效的绝对路径；请使用完整安装包启动或重新选择工作台版本。");
        if (!Directory.Exists(appRoot) || !File.Exists(Path.Combine(appRoot, "run.py")))
            throw new InvalidDataException("工作台资源目录缺少 run.py，请重新检查安装包或所选工作台版本：" + appRoot);
    }

    public static bool SynchronizeManagedSetupVersion(LauncherConfig draft, LauncherConfig current, string versionsRoot)
    {
        if (string.IsNullOrWhiteSpace(current.AppRoot)) return false;
        try
        {
            var versions = Path.GetFullPath(versionsRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar) + Path.DirectorySeparatorChar;
            if (!string.IsNullOrWhiteSpace(draft.AppRoot)
                && !Path.GetFullPath(draft.AppRoot).StartsWith(versions, StringComparison.OrdinalIgnoreCase)) return false;
            var changed = draft.AppRoot != current.AppRoot || draft.PinnedAppRoot != current.PinnedAppRoot;
            draft.AppRoot = current.AppRoot;
            draft.PinnedAppRoot = current.PinnedAppRoot;
            return changed;
        }
        catch { return false; }
    }

    public static bool CanApplyBundledSoftwareUpdate(LauncherConfig previous, string versionsRoot, bool workbenchWasRunning)
    {
        if (string.IsNullOrWhiteSpace(previous.AppRoot)) return !previous.SetupComplete && !workbenchWasRunning;
        try
        {
            var versions = Path.GetFullPath(versionsRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar) + Path.DirectorySeparatorChar;
            return Path.GetFullPath(previous.AppRoot).StartsWith(versions, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    public static LauncherConfig SnapshotConfig(LauncherConfig config)
    {
        var snapshot = config.Clone();
        snapshot.Validate();
        return snapshot;
    }

    public static WorkbenchActivity WorkbenchActivity(JsonElement? snapshot)
    {
        const global::Anima.Launcher.Core.WorkbenchActivity unknown = global::Anima.Launcher.Core.WorkbenchActivity.Unknown;
        const global::Anima.Launcher.Core.WorkbenchActivity busy = global::Anima.Launcher.Core.WorkbenchActivity.Busy;
        if (snapshot is not { ValueKind: JsonValueKind.Object } value) return unknown;
        if (!value.TryGetProperty("queue", out var queue) || queue.ValueKind != JsonValueKind.Array) return unknown;
        if (queue.GetArrayLength() > 0) return busy;
        // Earlier workbenches expose all jobs in batch/queue and omit this flag.
        if (value.TryGetProperty("ai_busy", out var ai))
        {
            if (ai.ValueKind == JsonValueKind.True) return busy;
            if (ai.ValueKind != JsonValueKind.False) return unknown;
        }
        if (!value.TryGetProperty("batch", out var batch)) return unknown;
        if (batch.ValueKind == JsonValueKind.Null) return global::Anima.Launcher.Core.WorkbenchActivity.Idle;
        if (batch.ValueKind != JsonValueKind.Object || !batch.TryGetProperty("status", out var status) || status.ValueKind != JsonValueKind.String) return unknown;
        return status.GetString() switch
        {
            "running" or "stopping" => busy,
            "completed" or "stopped" or "error" or "cancelled" => global::Anima.Launcher.Core.WorkbenchActivity.Idle,
            _ => unknown,
        };
    }

    public static bool ShouldSwitchBundledVersion(string currentRoot, string bundledRoot, string versionsRoot, bool setupComplete, bool keepCurrentVersion)
    {
        if (!setupComplete || keepCurrentVersion || string.IsNullOrWhiteSpace(currentRoot) || string.IsNullOrWhiteSpace(bundledRoot)) return false;
        try
        {
            var current = Path.GetFullPath(currentRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            var bundled = Path.GetFullPath(bundledRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
            var versions = Path.GetFullPath(versionsRoot).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar) + Path.DirectorySeparatorChar;
            return current.StartsWith(versions, StringComparison.OrdinalIgnoreCase)
                && bundled.StartsWith(versions, StringComparison.OrdinalIgnoreCase)
                && !current.Equals(bundled, StringComparison.OrdinalIgnoreCase);
        }
        catch { return false; }
    }

    public static bool CommandLineMatchesSnapshot(string? commandLine, string appDir)
    {
        if (string.IsNullOrWhiteSpace(commandLine) || string.IsNullOrWhiteSpace(appDir)) return false;
        try
        {
            var script = Path.Combine(Path.GetFullPath(appDir), "run.py").Replace('/', '\\');
            // Match the script argument, not a directory mentioned in an unrelated
            // option or a similarly named sibling. Launcher starts use absolute argv.
            return Regex.IsMatch(commandLine.Replace('/', '\\'), "(?:^|[\\s\"])" + Regex.Escape(script) + "(?=$|[\\s\"])", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        }
        catch { return false; }
    }
}
