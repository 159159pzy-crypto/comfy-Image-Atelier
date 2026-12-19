using CommunityToolkit.Mvvm.ComponentModel;

namespace Anima.Launcher.ViewModels;

internal sealed partial class ServicesViewModel : ObservableObject
{
    [ObservableProperty] public partial string EnvironmentLabel { get; private set; } = "";
    [ObservableProperty] public partial string Title { get; private set; } = "";
    [ObservableProperty] public partial string Description { get; private set; } = "";
    [ObservableProperty] public partial string PathText { get; private set; } = "";
    [ObservableProperty] public partial string PrimaryAction { get; private set; } = "";
    [ObservableProperty] public partial string SecondaryAction { get; private set; } = "";
    [ObservableProperty] public partial bool Available { get; private set; }

    internal void Refresh(DesktopSession state, ServiceInfo comfy, ServiceInfo studio, bool canLaunch = true)
    {
        var draft = state.PendingEnvironmentFields;
        var path = draft?.ComfyRoot ?? state.Config.ComfyRoot;
        var fresh = draft?.Fresh ?? (state.FreshInstallRequested || state.Config.InstallPending);
        var configured = !string.IsNullOrWhiteSpace(path) && !fresh;
        var local = studio is { Running: true, Access.Online: false };
        var ready = configured && draft is null && state.PendingSettingsFields is null
            && comfy.ArgumentsMatch && studio.Running && !local && (studio.Ours || studio.Managed);
        var connectOnly = configured && state.Config.ReadOnlyConnection && !canLaunch;
        var conflict = comfy.Status == "conflict" || studio.Status == "conflict";
        var starting = comfy.Status == "starting" || studio.Status == "starting";
        var needsRestart = comfy.Status == "needs_restart" || studio.Status == "needs_restart";
        var failed = comfy.Status == "error" || studio.Status == "error";
        var checkedEnvironment = ready && state.Setup.RuntimeVerified &&
            string.Equals(state.Setup.Draft.ComfyRoot, state.Config.ComfyRoot, StringComparison.OrdinalIgnoreCase);
        var missingResources = checkedEnvironment && state.Setup.ConfigurationIssues.Length != 0
            || studio.Access is { Online: true, CanGenerate: false };
        EnvironmentLabel = configured && state.Config.ReadOnlyConnection
            ? canLaunch ? "已有环境  ·  仅允许启动" : "已有环境  ·  仅连接"
            : "";
        Available = !state.Busy;
        Title = local ? "本机工作台可用" : conflict ? "端口已被占用" : needsRestart ? "启动配置已更改" : starting ? "正在启动服务" :
            failed ? "服务需要检查" : missingResources ? "工作台已连接，资源待配置" :
            ready ? "工作台已就绪" : configured ? "准备开始创作" : "准备创作环境";
        Description = local ? studio.Detail : conflict ? "当前端口对应其他服务。请核对环境目录，或在设置中更换端口。" :
            needsRestart ? "请在服务卡中核对启动参数。外部服务需用原启动器重启。" :
            starting ? "正在核对服务身份和 HTTP 响应，请稍候。" :
            failed ? "在下方查看服务详情。可从安装环境页检查依赖和启动配置。" :
            missingResources ? (studio.Access?.CanGenerate == false ? studio.Detail : "上次检查发现缺少生成资源。打开工作台选择可用模型，或在模型资源页核对。") :
            ready ? "服务运行正常，打开工作台继续创作。"
            : connectOnly && !comfy.Running ? "可在下一步授权工坊启动 ComfyUI，也可以先用原启动器运行，再连接工作台。"
            : connectOnly ? "已连接现有 ComfyUI。打开工作台即可开始创作，原环境保持只读。"
            : configured ? "一键启动 ComfyUI 和 Studio，模型与创作记录会继续保留。"
            : "无需手动安装 Python 或 Git。选择安装位置，自动准备环境与 Anima 基础模型。";
        PathText = string.IsNullOrWhiteSpace(path) ? "已有 ComfyUI？在安装环境中直接导入。" : path;
        PrimaryAction = ready ? "打开创作工作台" : connectOnly && !comfy.Running ? "检查启动授权" :
            connectOnly ? "连接并打开工作台" : configured ? "启动并打开工作台" : "开始安装";
        SecondaryAction = configured ? "管理安装环境" : "导入已有 ComfyUI";
    }
}
