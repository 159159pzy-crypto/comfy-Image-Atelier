using Anima.Launcher.Core;

namespace Anima.Launcher;

internal partial class LauncherSession
{
    // Fields and setup drafts may already point at the next ComfyUI. They have
    // no authority to identify, stop or resume work on the previous one.
    private LauncherConfig workbenchBinding;

    private async Task StartSelectedWorkbenchAsync(LauncherConfig candidate, CancellationToken ct)
    {
        var change = new WorkbenchSwitch(workbenchBinding.Clone(), ChooseSwitchAsync, SetStatus);
        await Services.StartWebUI(candidate, hostRuntime.Runtime, ct, change);
        workbenchBinding = candidate.Clone();
    }

    private async Task<SwitchDecision> ChooseSwitchAsync(string message, bool canStop)
    {
        showWindow();
        const string retained = "\n原环境的等待批次将保留，切回后需要手动继续。";
        if (!canStop)
            return await interaction.ConfirmAsync("原任务仍待核对", message + retained, "等待核对", "取消切换")
                ? SwitchDecision.Wait : SwitchDecision.Cancel;
        if (await interaction.ConfirmAsync("正在切换生成环境", message + retained, "等待当前完成", "其他选项"))
            return SwitchDecision.Wait;
        return await interaction.ConfirmAsync("只停止当前任务？", "确认停止后才会切换。不会清空队列。" + retained,
            "停止当前并切换", "取消切换") ? SwitchDecision.StopCurrent : SwitchDecision.Cancel;
    }
}
