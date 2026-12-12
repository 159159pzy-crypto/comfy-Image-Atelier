using Anima.Launcher.Core;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Anima.Launcher.ViewModels;

internal sealed partial class LogsViewModel : ObservableObject
{
    [ObservableProperty, NotifyPropertyChangedFor(nameof(EmptyHint))] public partial string? Query { get; set; }
    [ObservableProperty, NotifyPropertyChangedFor(nameof(EmptyHint))] public partial bool ErrorsOnly { get; set; }
    [ObservableProperty] public partial string ResultText { get; private set; } = "";
    [ObservableProperty] public partial bool Follow { get; set; } = true;
    public string EmptyHint => ErrorsOnly || !string.IsNullOrWhiteSpace(Query)
        ? "没有匹配的日志，试试清除筛选。" : "暂无日志。安装、下载或启动服务后，输出会显示在这里。";

    [RelayCommand]
    private void Reset()
    {
        Query = "";
        ErrorsOnly = false;
    }

    public BoundedLogSnapshot Filter(BoundedLogSnapshot tail)
    {
        var term = Query?.Trim() ?? "";
        if (!ErrorsOnly && term.Length == 0) { ResultText = ""; return tail; }
        var selected = tail.Text.Split("\r\n").Where(line => line.Length != 0 &&
            (!ErrorsOnly || IsError(line)) && line.Contains(term, StringComparison.OrdinalIgnoreCase)).ToArray();
        ResultText = selected.Length == 0 ? "未找到匹配行" : $"匹配 {selected.Length} 行";
        return new BoundedLogSnapshot(string.Join("\r\n", selected), tail.Offset);
    }

    private static bool IsError(string line) =>
        line.Contains("错误") || line.Contains("失败") || line.Contains("异常") || line.Contains("超时")
        || line.Contains("error", StringComparison.OrdinalIgnoreCase)
        || line.Contains("exception", StringComparison.OrdinalIgnoreCase)
        || line.Contains("failed", StringComparison.OrdinalIgnoreCase)
        || line.Contains("traceback", StringComparison.OrdinalIgnoreCase);
}
