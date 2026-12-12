using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Anima.Launcher.ViewModels;

/// <summary>Displays the permission for the exact external environment and command currently selected.</summary>
internal sealed partial class EnvironmentAccessViewModel(DesktopSession state) : ObservableObject
{
    private int revision;
    [ObservableProperty] public partial bool IsReadOnly { get; private set; }
    [ObservableProperty] public partial bool CanLaunch { get; private set; }
    [ObservableProperty] public partial string Summary { get; private set; } = "";

    public void Deactivate() => revision++;

    public async Task RefreshAsync()
    {
        var version = ++revision;
        var config = state.Config;
        IsReadOnly = config.ReadOnlyConnection;
        CanLaunch = false;
        if (!IsReadOnly) return;
        Summary = "正在检查这个环境的启动授权…";
        try
        {
            var granted = await state.Services.IsLaunchGrantedAsync(config, CancellationToken.None);
            if (version != revision) return;
            CanLaunch = granted;
            Summary = granted
                ? "仅启动 · 可单独启动这个 ComfyUI，也可从概览打开工作台。环境维护保持只读。"
                : "仅连接 · 请先用原整合包启动 ComfyUI。要允许工坊启动它，请在导入向导中核对并授权。";
        }
        catch (Exception ex)
        {
            if (version == revision) Summary = "无法检查启动授权，请稍后重试。" + ex.Message;
        }
    }

    [RelayCommand]
    private async Task RevokeAsync()
    {
        if (!CanLaunch || !state.Config.ReadOnlyConnection || state.Busy) return;
        var version = ++revision;
        CanLaunch = false;
        try
        {
            await state.Services.RevokeLaunchAsync(state.Config, CancellationToken.None);
            state.SetStatus("已撤销启动授权，正在运行的服务保持原状。");
            if (version == revision) await RefreshAsync();
        }
        catch (Exception error)
        {
            state.AppendLog(error.Message);
            if (version != revision) return;
            Summary = "撤销启动授权失败。" + error.Message;
            CanLaunch = true;
        }
    }

    [RelayCommand]
    private async Task StartAsync()
    {
        if (!CanLaunch || !state.Config.ReadOnlyConnection || state.Busy) return;
        await state.Run(state.StartComfyAsync);
        await RefreshAsync();
    }
}
