using System.Text.Json;

namespace Anima.Launcher.Core;

/// <summary>One operation's effective connection and the exact on-disk configuration it observed.</summary>
public sealed class UpdateConnectionSnapshot
{
    private readonly string directory;
    public LauncherConfig Previous { get; }
    internal LauncherConfig? Saved { get; }
    internal LauncherConfig? Current { get; }
    internal string? CurrentText { get; }
    internal bool ReviewAccess { get; }

    internal UpdateConnectionSnapshot(string stateDirectory, LauncherConfig previous, string? savedText = null,
        Action<LauncherConfig>? validateRestoreTarget = null)
    {
        directory = stateDirectory;
        Previous = RuntimePolicies.NormalizeUpdateConfig(previous, directory);
        // Either prior selection may be opened by the legacy program. Identify
        // its specific recovery hazards before reporting a connection mismatch.
        validateRestoreTarget?.Invoke(Previous);
        ReviewAccess = NeedsAccessReview(previous, Previous);
        if (savedText is not null)
        {
            var saved = Parse(savedText);
            Saved = RuntimePolicies.NormalizeUpdateConfig(saved, directory);
            RuntimePolicies.EnsureWorkbenchDefaults(Saved, Previous.AppRoot, Previous.DataDir);
            validateRestoreTarget?.Invoke(Saved);
            CheckConnection(Saved);
            ReviewAccess |= NeedsAccessReview(saved, Saved);
        }
        CurrentText = ReadCurrent();
        if (CurrentText is not null)
            Current = RequireConnection(Parse(CurrentText));
    }

    public static UpdateConnectionSnapshot ForSession(string directory, LauncherConfig previous,
        LauncherConfig loaded, UpdateTransaction? transaction)
    {
        var snapshot = new UpdateConnectionSnapshot(directory, previous, transaction?.PreviousConfigText);
        if (transaction is not null)
        {
            snapshot.RequireConnection(transaction.PreviousConfig);
            snapshot.RequireSavedFile();
        }
        snapshot.VerifySession(loaded);
        return snapshot;
    }

    public void VerifySession(LauncherConfig loaded)
    {
        // With no file, an unconfigured desktop only has temporary defaults.
        if (Current is not null || Previous.SetupComplete || loaded.SetupComplete
            || Previous.InstallPending || loaded.InstallPending
            || !string.IsNullOrWhiteSpace(Previous.ComfyRoot) || !string.IsNullOrWhiteSpace(loaded.ComfyRoot))
            RequireConnection(loaded);
        VerifyUnchanged();
    }

    internal void RequireSavedFile()
    {
        if (Saved is not null && Current is null)
            throw new InvalidDataException("更新前保存的启动器配置已缺失。请先核对配置原件和环境。");
    }

    public void VerifyUnchanged()
    {
        if (ReadCurrent() != CurrentText)
            throw new InvalidDataException("更新或恢复期间启动器配置已变化，已保留当前配置。请核对后重试。");
    }

    private string? ReadCurrent()
    {
        var path = Path.Combine(directory, "launcher.json");
        try
        {
            if ((File.GetAttributes(path) & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                throw new InvalidDataException("启动器配置文件路径异常，请核对 launcher.json。");
            return File.ReadAllText(path);
        }
        catch (FileNotFoundException) { return null; }
    }

    private static LauncherConfig Parse(string text)
    {
        try
        {
            return JsonSerializer.Deserialize<LauncherConfig>(text, JsonFile.StrictOptions)
                ?? throw new InvalidDataException("无法核对更新时的启动器配置。");
        }
        catch (JsonException ex)
        {
            throw new InvalidDataException("启动器配置不完整或包含重复字段。请保留配置文件并核对原始备份。", ex);
        }
    }

    private static bool NeedsAccessReview(LauncherConfig original, LauncherConfig effective) =>
        original.ExternalEnvironmentMode is null && (effective.ReadOnlyConnection
            || original.InstallPending && RuntimePolicies.MissingEnvironmentDecision(original));

    internal LauncherConfig RequireConnection(LauncherConfig config)
    {
        var effective = RuntimePolicies.NormalizeUpdateConfig(config, directory);
        CheckConnection(effective);
        return effective;
    }

    private void CheckConnection(LauncherConfig effective)
    {
        ExternalWorkbench.ValidateDataDirectory(effective);
        if (!SameConnection(Previous, effective))
            throw new InvalidDataException("更新前后资料目录、端口、安装状态或生成环境不一致。请保留原有资料并核对环境后重试。");
    }

    // AppRoot and the version pin intentionally change during the update.
    // Blank connection paths are valid before setup and must never resolve to the launcher's cwd.
    private static bool SameConnection(LauncherConfig first, LauncherConfig second)
    {
        static bool SamePath(string left, string right) =>
            string.IsNullOrWhiteSpace(left) ? string.IsNullOrWhiteSpace(right)
                : !string.IsNullOrWhiteSpace(right) && LauncherUpdateStore.SamePath(left, right);
        return first.WebPort == second.WebPort && first.ComfyPort == second.ComfyPort
            && first.InstallPending == second.InstallPending && first.SetupComplete == second.SetupComplete
            && first.ExternalEnvironmentMode == second.ExternalEnvironmentMode && first.ManagedComfy == second.ManagedComfy
            && first.PythonExplicit == second.PythonExplicit && first.ComfyArguments.SequenceEqual(second.ComfyArguments)
            && SamePath(first.ComfyRoot, second.ComfyRoot) && SamePath(first.Python, second.Python)
            && string.Equals(ExternalWorkbench.ResolveDirectory(first.DataDir), ExternalWorkbench.ResolveDirectory(second.DataDir),
                             StringComparison.OrdinalIgnoreCase);
    }
}
