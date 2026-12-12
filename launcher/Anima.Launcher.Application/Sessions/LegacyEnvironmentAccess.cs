using System.Security.Cryptography;
using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher;

/// <summary>Apply migration at the session boundary. Never rewrite a frozen plan or its fingerprint.</summary>
internal static class LegacyEnvironmentAccess
{
    public const string ReviewNotice = "旧任务没有记录此环境的维护授权。已保留下载进度，请重新检查已有环境，需要补齐时再确认改动。";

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

    private static bool MissingDecision(LauncherConfig config) =>
        config.ExternalEnvironmentMode is null && !string.IsNullOrWhiteSpace(config.ComfyRoot) && !ManagedInstallation(config);

    public static bool NeedsMigration(LauncherConfig config) => !config.InstallPending && MissingDecision(config);

    public static void UseReadOnly(LauncherConfig config, string stateDirectory)
    {
        config.ExternalEnvironmentMode = "readOnly";
        config.StartOnLaunch = false;
        config.ManagedComfy = false;
        config.RuntimeRoot = ExternalWorkbench.RuntimeRoot(stateDirectory, config.ComfyRoot);
    }

    public static (string Path, bool Created) Backup(string file)
    {
        // Reopening an unchanged file before the user's next Save must not create duplicate copies.
        var bytes = File.ReadAllBytes(file);
        var backup = file + ".before-readonly-" + Convert.ToHexStringLower(SHA256.HashData(bytes))[..16];
        var created = !File.Exists(backup);
        if (created) File.Copy(file, backup, false);
        if (!File.ReadAllBytes(backup).AsSpan().SequenceEqual(bytes))
            throw new IOException("无法核对旧配置备份：" + backup);
        return (backup, created);
    }

    public static bool ProtectSetup(SetupRecord saved, string setupFile, string stateDirectory)
    {
        if (saved.Fresh || saved.Step == SetupStep.Finished) return false;
        var oldDraft = MissingDecision(saved.Draft);
        var oldPlan = saved.ReviewedPlan is { Fresh: false } plan && MissingDecision(plan.CreateConfig());
        if (!oldDraft && !oldPlan) return false;
        Backup(setupFile);
        if (oldDraft) UseReadOnly(saved.Draft, stateDirectory);
        saved.Step = SetupStep.Location;
        saved.SelectionNeedsReview = true;
        saved.ReviewedPlan = null;
        saved.InstallationOwnerId = null;
        saved.InstallStarted = saved.InstallFinished = saved.ModelsPending = saved.RuntimeVerified = false;
        return true;
    }

    public static void RequireReviewedOwner(DownloadOwnerRecord owner)
    {
        if (owner.Kind is not ("setup" or "install" or "models")) return;
        if (!Path.IsPathFullyQualified(owner.EnvironmentRoot)
            || !LauncherUpdateStore.SamePath(owner.EnvironmentRoot, owner.Configuration.ComfyRoot))
            throw new InvalidDataException(ReviewNotice);
        if (owner.Kind is "setup" or "install")
        {
            // Inspect only the frozen access decision. A full plan can contain thousands of model files.
            if (owner.Payload is not { ValueKind: JsonValueKind.Object } plan
                || !plan.TryGetProperty("configurationJson", out var json) || json.ValueKind != JsonValueKind.String)
                throw new InvalidDataException(ReviewNotice);
            var frozen = JsonSerializer.Deserialize<LauncherConfig>(json.GetString()!, JsonFile.Options)
                ?? throw new InvalidDataException(ReviewNotice);
            if (frozen.ExternalEnvironmentMode != owner.Configuration.ExternalEnvironmentMode
                || !SetupRouting.TargetsMatch(frozen, owner.Configuration, false))
                throw new InvalidDataException(ReviewNotice);
            if (plan.TryGetProperty("fresh", out var fresh) && fresh.ValueKind == JsonValueKind.True) return;
            if (MissingDecision(frozen)) throw new InvalidOperationException(ReviewNotice);
        }
        if (MissingDecision(owner.Configuration)) throw new InvalidOperationException(ReviewNotice);
    }
}
