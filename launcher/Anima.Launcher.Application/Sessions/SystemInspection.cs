using Anima.Launcher.Core;

namespace Anima.Launcher;

internal static class SystemInspection
{
    public static async Task<(string Gpu, string Summary)> DetectAsync(string directory, Action<string> log, CancellationToken ct)
    {
        var gpu = "未检测到 NVIDIA；可导入其他显卡环境";
        var smi = Commands.Find("nvidia-smi.exe");
        if (smi is not null)
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(10));
            try { gpu = (await Commands.Run(smi, ["--query-gpu=name,compute_cap,driver_version", "--format=csv,noheader"], directory, null, timeout.Token)).Trim(); }
            catch (Exception ex) when (!ct.IsCancellationRequested)
            {
                log("NVIDIA 检测失败：" + ex.Message);
                gpu = ex is OperationCanceledException or TimeoutException ? "NVIDIA 驱动检测超时，请重试。"
                    : "NVIDIA 驱动检测失败，请查看日志中的 nvidia-smi 诊断，再重新检测。";
            }
        }
        var text = $"Windows {Environment.OSVersion.Version} · {(Environment.Is64BitOperatingSystem ? "x64" : "x86")}\n{gpu}\nGit：{(Commands.Find("git.exe") is null ? "新建时自动准备" : "已检测到")} · .NET：已内置\n";
        foreach (var drive in DriveInfo.GetDrives().Where(d => d.DriveType == DriveType.Fixed && d.IsReady))
            text += $"{drive.Name} 可用 {drive.AvailableFreeSpace / 1073741824d:N1} GiB  ";
        return (gpu, text);
    }

}
