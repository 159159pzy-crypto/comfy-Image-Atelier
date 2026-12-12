using Anima.Launcher.Core;

namespace Anima.Launcher;

internal sealed class ConfigurationReader(string configFile, SessionRuntime hostRuntime)
{
    public string ConfigurationNotice { get; private set; } = "";
    public string? WriteError { get; private set; }

    public LauncherConfig Load()
    {
        var config = ReadWithRecovery();
        if (!LegacyEnvironmentAccess.NeedsMigration(config)) return config;
        try
        {
            LegacyEnvironmentAccess.UseReadOnly(config, hostRuntime.StateDir);
            var backup = ConfigurationNotice.Length == 0 ? LegacyEnvironmentAccess.Backup(configFile) : null;
            ConfigurationNotice += (ConfigurationNotice.Length > 0 ? "。" : "")
                + "旧配置未记录环境授权，已切换为只读接入并关闭自动启动。可连接正在运行的服务，或确认「仅允许启动」。"
                + (backup is null ? "" : "旧配置已备份至 " + backup);
            hostRuntime.WriteLog(ConfigurationNotice);
        }
        catch (Exception error) when (error is IOException or InvalidOperationException or ArgumentException
            or UnauthorizedAccessException or NotSupportedException)
        {
            // The in-memory restriction is already active even if a backup or path check fails.
            WriteError = "无法安全迁移旧配置，暂不覆盖原文件：" + configFile + "。" + error.Message;
            ConfigurationNotice = WriteError;
            hostRuntime.WriteLog(WriteError);
        }
        return config;
    }

    private LauncherConfig ReadWithRecovery()
    {
        // A changed ComfyUI version or an invalid editable argument must not erase the
        // selected environment. Surface it in settings/startup while preserving the configuration.
        try { var loaded = JsonFile.Read<LauncherConfig>(configFile); loaded.Validate(validateArguments: false); return loaded; }
        catch (Exception ex)
        {
            try
            {
                var backup = configFile + ".corrupt-" + DateTime.Now.ToString("yyyyMMddHHmmssfff");
                File.Copy(configFile, backup, false);
                hostRuntime.WriteLog("配置无法读取，已备份至 " + backup + "：" + ex.Message);
                ConfigurationNotice = "配置需要修复，原文件已备份至 " + backup;
                try
                {
                    var recovered = ConfigurationRecovery.Recover(File.ReadAllText(backup), out var defaults);
                    if (defaults.Length > 0) ConfigurationNotice += "。已重置无效设置：" + string.Join("、", defaults);
                    return recovered;
                }
                catch (Exception recovery) when (recovery is System.Text.Json.JsonException or InvalidDataException or InvalidOperationException or FormatException)
                { ConfigurationNotice += "。请重新选择原有环境或恢复配置备份。"; }
            }
            catch (Exception backupError)
            {
                WriteError = "配置损坏且无法备份，暂不覆盖原文件：" + configFile + "。" + backupError.Message;
                ConfigurationNotice = WriteError;
                hostRuntime.WriteLog(WriteError);
            }
            return new() { AppRoot = hostRuntime.AppRoot, DataDir = Path.Combine(hostRuntime.StateDir, "data") };
        }
    }

}
