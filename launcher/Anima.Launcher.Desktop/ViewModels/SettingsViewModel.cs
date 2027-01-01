using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Anima.Launcher.ViewModels;

internal sealed partial class SettingsViewModel : ObservableObject
{
    [ObservableProperty] public partial string? Query { get; set; }
    [ObservableProperty] public partial bool HasChanges { get; set; }
    public bool Updates => Matches("软件更新 版本 下载 检查更新 重启");
    public bool Startup => Matches("自动启动服务 启动器 打开工作台");
    public bool Assistant => Matches("提示词助手 AI 提示词扩写 文本重写 图像反推 视觉 AI LLM VLM 供应商 服务 模型 模板 API Key Ollama OpenAI");
    public bool Editor => Matches("提示词编辑增强 标签 补全 字典 翻译 中文 释义 别名 快捷键 权重 步长 CSV");
    public bool Arguments => Matches("ComfyUI 启动参数 显存 模式 自动 预留 智能 低显存 CPU GPU VRAM 全局精度 FP16 FP32 注意力 Sage Flash 插件 Manager 高级 命令预览");
    public bool Ports => Matches("ComfyUI 工作台 服务端口 地址 8188 8190");
    public bool Theme => Matches("主题 外观 浅色 深色 跟随系统");
    public bool Credentials => Matches("官方来源凭据 令牌 下载 Token civitai.com huggingface.co animadex.net 画师库 角色池");
    public bool Logs => Matches("日志 文件夹 目录");
    public bool Shortcut => Matches("桌面快捷方式 创建 图标");
    public bool Versions => Matches("工作台版本 更新 回退 应用内置新版");
    public bool CanShowSave => HasChanges || Startup || Arguments || Ports || Theme;
    public bool NoResults => !(Updates || Startup || Assistant || Editor || Arguments || Ports ||
        Theme || Credentials || Logs || Shortcut || Versions);

    partial void OnQueryChanged(string? value)
    {
        foreach (var name in new[] { nameof(Updates), nameof(Startup), nameof(Assistant), nameof(Editor),
            nameof(Arguments), nameof(Ports), nameof(Theme), nameof(Credentials), nameof(Logs), nameof(Shortcut),
            nameof(Versions), nameof(CanShowSave), nameof(NoResults) }) OnPropertyChanged(name);
    }
    partial void OnHasChangesChanged(bool value) => OnPropertyChanged(nameof(CanShowSave));
    private bool Matches(string text) => text.Contains(Query?.Trim() ?? "", StringComparison.OrdinalIgnoreCase);
    [RelayCommand] private void Reset() => Query = "";
}
