using System.Collections.ObjectModel;
using Anima.Launcher.Core;
using CommunityToolkit.Mvvm.ComponentModel;

namespace Anima.Launcher.ViewModels;

/// <summary>Refresh in place so a progress update does not reset selection, focus or scroll.</summary>
internal sealed partial class DownloadsViewModel : ObservableObject
{
    private readonly Dictionary<string, TransferRow> index = new();
    public ObservableCollection<TransferRow> Rows { get; } = [];
    [ObservableProperty] public partial bool HasHistory { get; private set; }
    [ObservableProperty] public partial bool HasFiles { get; private set; }
    [ObservableProperty] public partial TransferRow? Selected { get; set; }
    [ObservableProperty] public partial string Summary { get; private set; } = "";

    public void Refresh(DownloadTaskRecord[] files, bool hasHistory)
    {
        HasHistory = hasHistory;
        HasFiles = files.Length > 0;
        var ids = files.Select(t => t.Id).ToHashSet();
        for (var i = Rows.Count - 1; i >= 0; i--)
        {
            if (ids.Contains(Rows[i].Id)) continue;
            index.Remove(Rows[i].Id);
            Rows.RemoveAt(i);
        }
        foreach (var task in files)
        {
            if (index.TryGetValue(task.Id, out var row)) row.Update(task);
            else
            {
                row = new(task);
                index.Add(task.Id, row);
                Rows.Add(row);
            }
        }
        if (Selected is null || !ids.Contains(Selected.Id)) Selected = Rows.FirstOrDefault();
        var verified = files.Count(t => t.Status == DownloadTaskStatus.Completed);
        var pending = files.Count(t => t.Status is DownloadTaskStatus.Failed or DownloadTaskStatus.NeedsReview);
        Summary = $"已校验 {verified} / {files.Length} 个文件" + (pending > 0 ? $" · {pending} 个需要处理" : "");
    }
}

internal sealed class TransferRow(DownloadTaskRecord record) : ObservableObject
{
    public DownloadTaskRecord Record { get; private set; } = record;
    public string Id => Record.Id;
    public string Name => Record.Name;
    public double Percent => Record.Status == DownloadTaskStatus.Completed ? 100 : Math.Min(99.9, 100d * Record.Received / Math.Max(1, Record.Size));
    public string Summary => Label(Record) + $" · {Record.Received / 1048576d:N1} / {Record.Size / 1048576d:N1} MiB"
        + (Record.Speed is > 0 && Record.Status == DownloadTaskStatus.Running ? $" · {Record.Speed / 1048576d:N1} MiB/s · 剩余 {TimeSpan.FromSeconds(Math.Min(359999, Math.Max(0, Record.Size - Record.Received) / Record.Speed.Value)):hh\\:mm\\:ss}" : "")
        + (Record.Connections is > 0 ? $" · {Record.Connections} 连接" : "");
    public string Detail => (Record.Source is { Length: > 0 } source ? "来源：" + source : "等待选择来源")
        + (Record.Engine is { } engine ? " · " + engine : "")
        + (Record.RetryAt > DateTimeOffset.UtcNow ? $" · {Math.Ceiling((Record.RetryAt.Value - DateTimeOffset.UtcNow).TotalSeconds):N0} 秒后重试" : "")
        + (Record.Error.Length > 0 ? "\n" + Record.Error : "");
    private static string Label(DownloadTaskRecord t) => t.Status switch
    {
        DownloadTaskStatus.Completed => "文件已校验 · 批次状态见上方", DownloadTaskStatus.Paused => "待继续", DownloadTaskStatus.Pausing => "正在保存断点",
        DownloadTaskStatus.Canceled => "已取消 · 文件保留", DownloadTaskStatus.Failed => "失败", DownloadTaskStatus.NeedsReview => "需要处理",
        DownloadTaskStatus.Queued => "排队", _ => t.Phase switch { "Verifying" => "校验中", "Publishing" => "发布中", "RetryWaiting" or "WaitingRetry" => "等待重试", "Connecting" => "连接来源", _ => "下载中" },
    };
    public override string ToString() => Name + " · " + Label(Record);
    public void Update(DownloadTaskRecord value)
    {
        var before = (Name, Summary, Percent, Detail);
        Record = value;
        if (before != (Name, Summary, Percent, Detail)) OnPropertyChanged(string.Empty);
    }
    public void RefreshCountdown() { if (Record.RetryAt is not null) OnPropertyChanged(nameof(Detail)); }
}
