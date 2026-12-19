using System.Text.Json;

namespace Anima.Launcher.Core;

/// <summary>Only Python converts data. Desktop code consumes the same committed decision.</summary>
internal static class WorkbenchDataPair
{
    private const string Managed = ".atelier-pairs";

    internal static bool Supported(LauncherConfig config) =>
        File.Exists(Path.Combine(config.AppRoot, "anima_webui", "data_pair.py"));

    internal static void ValidateRoot(string directory)
    {
        if (string.IsNullOrWhiteSpace(directory)) return;
        if (!Path.IsPathFullyQualified(directory) ||
            ExternalWorkbench.ResolveDirectory(directory).Split(Path.DirectorySeparatorChar).Contains(Managed, StringComparer.OrdinalIgnoreCase))
            throw new InvalidDataException("请指定工作台的完整资料根目录，不能单独打开版本子目录。");
    }

    internal static string Pointer(LauncherConfig config) => Path.Combine(config.DataDir, Managed, "pair.json");

    private static string ValidateCurrent(string root, JsonElement record)
    {
        var slot = record.GetProperty("slot").GetString();
        var id = record.GetProperty("library_id").GetString();
        if (!Guid.TryParseExact(slot, "N", out _) || !Guid.TryParseExact(id, "N", out _))
            throw new InvalidDataException("资料版本或标识损坏。");
        var path = Path.Combine(ExternalWorkbench.ResolveDirectory(root), Managed, slot!, "current");
        var marker = Path.Combine(path, ".history.sqlite3.atelier");
        if (!string.Equals(ExternalWorkbench.ResolveDirectory(path), path, StringComparison.OrdinalIgnoreCase)
            || !File.Exists(marker) || new FileInfo(marker).LinkTarget is not null
            || new FileInfo(marker).Length != 35 || File.ReadAllText(marker) != "v1:" + id)
            throw new InvalidDataException("无法确认工作台资料归属。");
        return path;
    }

    internal static string ActiveDirectory(LauncherConfig config)
    {
        ValidateRoot(config.DataDir);
        var pointer = Pointer(config);
        if (!File.Exists(pointer))
        {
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
            using var doc = JsonDocument.Parse(File.ReadAllBytes(pointer));
            var state = doc.RootElement;
            var current = Supported(config);
            if (state.GetProperty("format").GetInt32() != 1 ||
                state.GetProperty("active").GetString() != (current ? "current" : "legacy"))
                throw new InvalidDataException("程序与工作台资料未配对，请先通过版本切换核对资料。");
            return current ? ValidateCurrent(config.DataDir, state) : config.DataDir;
        }
        catch (Exception e) when (e is KeyNotFoundException or InvalidOperationException or JsonException or FormatException)
        {
            throw new InvalidDataException("资料配对记录损坏，请保留完整目录。", e);
        }
    }

    internal static void ValidateLaunch(LauncherConfig config)
    {
        ValidateRoot(config.DataDir);
        // A new executable finishes or retries its own conversion under the root lock.
        if (!Supported(config) && !string.IsNullOrWhiteSpace(config.DataDir)) ActiveDirectory(config);
    }

    internal static bool Matches(JsonElement response, LauncherConfig config)
    {
        if (!Supported(config))
        {
            ValidateLaunch(config);
            return true;
        }
        if (!File.Exists(Pointer(config))) return false;
        var actual = response.GetProperty("active_data_dir").GetString();
        var active = ActiveDirectory(config);
        if (response.TryGetProperty("library_id", out var library) && library.ValueKind != JsonValueKind.Null
            && File.ReadAllText(Path.Combine(active, ".history.sqlite3.atelier")) != "v1:" + library.GetString()) return false;
        return response.GetProperty("data_format").GetInt32() == 1 && Path.IsPathFullyQualified(actual!)
            && string.Equals(ExternalWorkbench.ResolveDirectory(actual!), active, StringComparison.OrdinalIgnoreCase);
    }
}

public sealed partial class ServiceManager
{
    /// <summary>Before publishing an update, including when the workbench was stopped.</summary>
    public async Task SelectWorkbenchDataAsync(LauncherConfig previous, LauncherConfig target, RuntimeManifest manifest,
        CancellationToken ct)
    {
        ExternalWorkbench.ValidateDataDirectory(target);
        var current = WorkbenchDataPair.Supported(target);
        if (!current && !File.Exists(WorkbenchDataPair.Pointer(target)))
        {
            WorkbenchDataPair.ValidateLaunch(target);
            return;
        }
        if (!current && !WorkbenchDataPair.Supported(previous))
        {
            // Both programs are legacy. They can reuse only an already verified legacy selection.
            WorkbenchDataPair.ValidateLaunch(target);
            return;
        }
        var verifier = current ? target : previous;
        if (!string.Equals(ExternalWorkbench.ResolveDirectory(target.DataDir),
                           ExternalWorkbench.ResolveDirectory(verifier.DataDir), StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("回退资料目录与当前版本不一致。");
        var python = await WorkbenchInterpreterAsync(verifier, manifest, ct);
        var generation = current ? "current" : "legacy";
        try
        {
            var output = await Commands.Run(python.Python, [Path.Combine(verifier.AppRoot, "run.py"),
                "--data-dir", target.DataDir, "--select-data", generation],
                verifier.AppRoot, null, ct, WorkbenchEnvironment(verifier));
            using var doc = JsonDocument.Parse(output);
            var result = doc.RootElement;
            if (result.GetProperty("active").GetString() != generation || !File.Exists(WorkbenchDataPair.Pointer(target))
                || !string.Equals(ExternalWorkbench.ResolveDirectory(result.GetProperty("active_data_dir").GetString()!),
                                  ExternalWorkbench.ResolveDirectory(WorkbenchDataPair.ActiveDirectory(target)), StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("工作台未确认目标版本的资料。");
        }
        catch (Exception ex) when (ex is CommandFailureException or JsonException or KeyNotFoundException or FormatException)
        {
            throw new IOException("工作台资料核对失败，已保留两个版本的资料。" + ex.Message, ex);
        }
        log(current ? "新版资料副本已核对，升级前资料保留。" : "已选择升级前资料，新版增量保留在独立副本。");
    }
}
