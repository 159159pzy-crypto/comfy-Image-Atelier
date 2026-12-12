using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;

namespace Anima.Launcher.ViewModels;

/// <summary>Filter without cloning model rows or losing checks and transfer state.</summary>
internal sealed partial class ModelsViewModel : ObservableObject
{
    private IReadOnlyList<ModelRow> rows = [];
    private string? preferredId;
    [ObservableProperty] public partial string? Query { get; set; }
    [ObservableProperty] public partial int Filter { get; set; }
    [ObservableProperty] public partial ModelEntry? Selected { get; set; }
    [ObservableProperty] public partial IReadOnlyList<ModelEntry> VisibleModels { get; private set; } = [];
    [ObservableProperty] public partial string ResultText { get; private set; } = "";
    [ObservableProperty, NotifyPropertyChangedFor(nameof(Empty))] public partial string EmptyMessage { get; private set; } = "";

    public bool Empty => EmptyMessage.Length > 0;
    public ModelRow? SelectedModel => Selected?.Model;
    partial void OnSelectedChanged(ModelEntry? value)
    {
        if (value is not null) preferredId = value.Model.Status.Model.Id;
    }
    partial void OnQueryChanged(string? value) => Refresh();
    partial void OnFilterChanged(int value) => Refresh();
    [RelayCommand]
    private void Reset()
    {
        Query = "";
        Filter = 0;
    }

    public void Refresh(IReadOnlyList<ModelRow>? snapshot = null)
    {
        if (snapshot is not null) rows = snapshot;
        var term = Query?.Trim() ?? "";
        bool Matches(ModelRow row)
        {
            if (Filter == 1 && !row.Status.Missing || Filter == 2 && row.Status.Missing ||
                Filter == 3 && !row.HasDownload) return false;
            return term.Length == 0 || row.Name.Contains(term, StringComparison.OrdinalIgnoreCase)
                || row.Group.Contains(term, StringComparison.OrdinalIgnoreCase)
                || row.PathText.Contains(term, StringComparison.OrdinalIgnoreCase)
                || row.Status.Model.Id.Contains(term, StringComparison.OrdinalIgnoreCase);
        }

        var visible = rows.Where(Matches).GroupBy(row => row.Group)
            .SelectMany(group => group.Select((row, i) => new ModelEntry(row, i == 0 ? group.Key : ""))).ToArray();
        ResultText = $"显示 {visible.Length} / {rows.Count} 项";
        EmptyMessage = rows.Count == 0 ? "还没有扫描模型。先导入或安装 ComfyUI，再点击「重新扫描」。"
            : visible.Length == 0 ? "没有符合条件的模型，试试清除筛选。" : "";
        if (VisibleModels.SequenceEqual(visible)) return;
        var priorId = preferredId;
        VisibleModels = visible;
        Selected = visible.FirstOrDefault(item => item.Model.Status.Model.Id == priorId) ?? visible.FirstOrDefault();
    }
}

internal sealed record ModelEntry(ModelRow Model, string Heading)
{
    public bool HasHeading => Heading.Length > 0;
}
