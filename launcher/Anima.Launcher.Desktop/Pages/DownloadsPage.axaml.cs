using Anima.Launcher.Core;
using Anima.Launcher.ViewModels;

namespace Anima.Launcher.Pages;

internal sealed record DownloadsTarget(string? OwnerId = null, string? ModelId = null);

public sealed partial class DownloadsPage : LauncherPage
{
    private readonly DownloadsViewModel viewModel = new();
    private readonly DispatcherTimer timer = new() { Interval = TimeSpan.FromSeconds(1) };
    private bool active;
    private bool refreshing;
    private bool applyTarget;
    private DownloadsTarget target = new();

    public DownloadsPage()
    {
        InitializeComponent();
        DataContext = viewModel;
        timer.Tick += (_, _) => RefreshCountdowns();
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        State.DownloadsChanged += Changed;
        ShowTarget(e.Parameter as DownloadsTarget ?? new());
        State.PresentationVisibilityChanged += VisibilityChanged;
    }
    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        active = false;
        timer.Stop();
        State.DownloadsChanged -= Changed;
        State.PresentationVisibilityChanged -= VisibilityChanged;
        base.OnNavigatedFrom(e);
    }
    internal void ShowTarget(DownloadsTarget value)
    {
        target = value;
        applyTarget = true;
        // The isolated wizard already has its own fixed return button in the title bar.
        ReturnButton.IsVisible = !State.SetupActive;
        ReturnButton.Content = Shell.DownloadsReturnText;
        Refresh();
    }
    private void Return_Click(object? sender, RoutedEventArgs e) => Shell.ReturnFromDownloads();
    private void Changed() { if (active && State.PresentationVisible) Refresh(); }
    private void VisibilityChanged(bool visible) { timer.Stop(); if (active && visible) Refresh(); }
    private void RefreshCountdowns()
    {
        if (!active || !State.PresentationVisible) { timer.Stop(); return; }
        foreach (var row in viewModel.Rows) row.RefreshCountdown();
        if (!viewModel.Rows.Any(row => row.Record.RetryAt > DateTimeOffset.UtcNow)) timer.Stop();
    }
    private void Refresh()
    {
        if (!active || !State.PresentationVisible || refreshing) return;
        refreshing = true;
        try
        {
            if (State.DownloadTasks.RecoveryWarning is { } warning) Notice.SetStatusMessage(warning, MessageTone.Warning);
            var snapshot = State.DownloadView;
            var owners = new[] { new DownloadOwnerRecord { Id = "", Title = "全部任务" } }
                .Concat(snapshot.Owners.OrderByDescending(o => o.CreatedAt)).ToArray();
            var selectedOwner = applyTarget ? target.OwnerId : (OwnerBox.SelectedItem as DownloadOwnerRecord)?.Id;
            if (applyTarget && string.IsNullOrEmpty(selectedOwner) && target.ModelId is { } modelId)
                selectedOwner = owners.FirstOrDefault(o => o.Kind == "models"
                    && SamePath(o.EnvironmentRoot, State.Config.ComfyRoot) && o.Models.Any(m => m.Model.Id == modelId))?.Id;
            // Keep selection stable while transport progress changes.
            if (applyTarget || OwnerBox.ItemsSource is not DownloadOwnerRecord[] old || !old.Select(o => o.Id).SequenceEqual(owners.Select(o => o.Id)))
            {
                OwnerBox.ItemsSource = owners;
                OwnerBox.SelectedItem = owners.FirstOrDefault(o => o.Id == selectedOwner) ?? owners.FirstOrDefault();
            }
            applyTarget = false;
            selectedOwner = (OwnerBox.SelectedItem as DownloadOwnerRecord)?.Id;
            var owner = owners.FirstOrDefault(o => o.Id == selectedOwner);
            var tasks = snapshot.Tasks.Where(t => owner is null || owner.Id.Length == 0 || BelongsTo(t, owner, target.ModelId))
                .OrderBy(t => t.CreatedAt).ToArray();
            viewModel.Refresh(tasks, snapshot.Tasks.Count != 0 || snapshot.Owners.Count != 0);
            ShowSelection();
            if (viewModel.Rows.Any(row => row.Record.RetryAt > DateTimeOffset.UtcNow)) timer.Start(); else timer.Stop();
        }
        finally { refreshing = false; }
    }
    private void Owner_Changed(object? sender, SelectionChangedEventArgs e)
    {
        if (refreshing) return;
        target = new((OwnerBox.SelectedItem as DownloadOwnerRecord)?.Id);
        Refresh();
    }
    private void Task_Changed(object? sender, SelectionChangedEventArgs e) => ShowSelection();
    private TransferRow? Selected => TaskList.SelectedItem as TransferRow;
    private void ShowSelection()
    {
        FileActions.IsVisible = Selected is not null;
        SelectionText.Classes.Set("StudioErrorTextStyle", !string.IsNullOrEmpty(Selected?.Record.Error));
        SelectionText.Text = Selected is { } row
            ? row.Record.Destination + "\n" + (string.IsNullOrEmpty(row.Record.Error) ? row.Detail : row.Record.Error)
            : "此批次还没有文件记录。请查看上方的批次进度。";
        var owner = SelectedOwner();
        ContinueOwnerButton.IsEnabled = owner?.SupersededBy is null;
        ContinueOwnerButton.Content = target.ModelId is not null && owner?.Kind == "models" ? "继续此模型" : "继续此批次";
        OwnerStatusText.Text = owner is null ? "文件校验与批次完成分别记录；包发布和安装步骤成功后批次才完成。"
            : owner.Title + " · " + (owner.Status switch { DownloadTaskStatus.Completed => "已完成", DownloadTaskStatus.Failed => "失败，需要重试",
                DownloadTaskStatus.Running => "处理中", DownloadTaskStatus.Pausing => "正在保存断点", DownloadTaskStatus.Queued => "排队",
                DownloadTaskStatus.Canceled => "已取消", DownloadTaskStatus.NeedsReview => "需要处理", _ => "待继续" })
                + (string.IsNullOrEmpty(owner.Detail) ? "" : " · " + owner.Detail)
                + (string.IsNullOrEmpty(owner.Error) ? "" : "\n" + owner.Error);
    }
    private DownloadOwnerRecord? SelectedOwner(bool live = false)
    {
        IReadOnlyList<DownloadOwnerRecord> all = live ? State.DownloadTasks.Owners : State.DownloadView.Owners;
        if (OwnerBox.SelectedItem is DownloadOwnerRecord { Id.Length: > 0 } chosen)
        {
            var current = all.FirstOrDefault(o => o.Id == chosen.Id);
            if (current is not null && target.ModelId is { } modelId && current.ResourceOwnerIds.TryGetValue(modelId, out var resourceId))
                return all.FirstOrDefault(o => o.Id == resourceId) ?? current;
            return current;
        }
        if (Selected is not { } row) return null;
        return all.Where(o => o.Kind != "file" && BelongsTo(row.Record, o, null))
            .OrderBy(o => o.ResourceOwnerIds.Count > 0)
            .ThenBy(o => o.Status is DownloadTaskStatus.Canceled or DownloadTaskStatus.Completed)
            .ThenByDescending(o => o.CreatedAt).FirstOrDefault();
    }

    private static bool BelongsTo(DownloadTaskRecord task, DownloadOwnerRecord owner, string? modelId)
    {
        var intents = modelId is null ? owner.Models : owner.Models.Where(m => m.Model.Id == modelId);
        var identities = intents.ToArray();
        var related = task.OwnerIds.Contains(owner.Id) || task.OwnerIds.Any(owner.ResourceOwnerIds.ContainsValue);
        // A derived single-model task may not yet have fetched a file. Match its frozen
        // content to retained parent records, so detail views remain useful before resume.
        if (owner.Kind == "models" && identities.Any(m => Matches(task, m))) return true;
        return related && (modelId is null || identities.Any(m => Matches(task, m)));
    }

    private static bool Matches(DownloadTaskRecord task, ModelDownloadIntent intent)
    {
        if (!intent.Model.IsPackage)
            return SamePath(task.Destination, intent.Destination) && task.Size == intent.Model.Size
                && task.Sha256.Equals(intent.Model.Sha256, StringComparison.OrdinalIgnoreCase);
        var staging = ModelPackages.Staging(intent.Model, intent.Destination);
        return intent.Model.Files.Any(file => SamePath(task.Destination, Safety.Under(staging, file.Path))
            && task.Size == file.Size && task.Sha256.Equals(file.Sha256, StringComparison.OrdinalIgnoreCase));
    }

    private static bool SamePath(string left, string right) => !string.IsNullOrWhiteSpace(left) && !string.IsNullOrWhiteSpace(right)
        && Path.TrimEndingDirectorySeparator(Path.GetFullPath(left)).Equals(Path.TrimEndingDirectorySeparator(Path.GetFullPath(right)), StringComparison.OrdinalIgnoreCase);
    private async Task Act(Func<Task> action)
    {
        try { Notice.SetStatusMessage(""); await action(); }
        catch (OperationCanceledException) { Notice.SetStatusMessage("已停止，文件保留。"); }
        catch (Exception ex) { Notice.SetStatusMessage(ex.Message, MessageTone.Error); }
        Refresh();
    }
    private async void ContinueAll_Click(object? sender, RoutedEventArgs e) => await Act(State.ContinueAllDownloadsAsync);
    private async void PauseAll_Click(object? sender, RoutedEventArgs e) => await Act(() => State.DownloadTasks.PauseAllAsync());
    private async void Network_Click(object? sender, RoutedEventArgs e)
    {
        var config = State.Config;
        var mode = new ComboBox { HorizontalAlignment = HorizontalAlignment.Stretch };
        mode.Items.Add("系统代理"); mode.Items.Add("直接连接"); mode.Items.Add("自定义 HTTP 代理");
        mode.SelectedIndex = config.NetworkMode switch { "direct" => 1, "custom" => 2, _ => 0 };
        var proxy = new TextBox { Text = config.ProxyAddress, PlaceholderText = "http://127.0.0.1:7890" };
        var source = new ComboBox { ItemsSource = Program.Sources.Profiles, DisplayMemberBinding = new Avalonia.Data.Binding(nameof(SourceProfile.Name)), HorizontalAlignment = HorizontalAlignment.Stretch };
        source.SelectedItem = Program.Sources.Profiles.FirstOrDefault(p => p.Id == config.SourceId);
        var git = new TextBox { Text = config.GitMirror };
        var hf = new TextBox { Text = config.ModelMirror };
        var pip = new TextBox { Text = config.PipIndex };
        source.SelectionChanged += (_, _) =>
        {
            if (source.SelectedItem is SourceProfile profile && profile.Id != "custom")
            { git.Text = profile.GitTemplate; hf.Text = profile.HuggingFaceBase; pip.Text = profile.PipIndex; }
        };
        var panel = new StackPanel { Spacing = 10 };
        panel.Children.Add(EditorFields.Label("网络连接", mode));
        panel.Children.Add(EditorFields.Label("HTTP 代理地址", proxy));
        panel.Children.Add(EditorFields.Label("下载来源", source));
        panel.Children.Add(EditorFields.Label("Git HTTPS 镜像模板", git));
        panel.Children.Add(EditorFields.Label("Hugging Face 镜像", hf));
        panel.Children.Add(EditorFields.Label("Python 包索引", pip));
        panel.Children.Add(new TextBlock { Text = "保存仅影响新任务。暂停任务可选择使用新来源继续，固定版本与目标保持不变。", Classes = { "StudioBodyStyle" } });
        var dialog = Dialogs.Create(Shell, "网络与下载来源", new ScrollViewer { Content = panel, MaxHeight = 420 }, "保存", kind: DialogKind.Editor);
        dialog.PrimaryButtonClick += (_, args) =>
        {
            try
            {
                State.SaveDownloadSettings((source.SelectedItem as SourceProfile)?.Id ?? config.SourceId,
                    git.Text ?? "", hf.Text ?? "", pip.Text ?? "",
                    mode.SelectedIndex switch { 1 => "direct", 2 => "custom", _ => "system" }, proxy.Text ?? "");
            }
            catch (Exception ex) { args.Reject(ex.Message); }
        };
        if (await dialog.ShowAsync() == ContentDialogResult.Primary)
        {
            Notice.SetStatusMessage("");
            Refresh();
        }
    }
    private async void ContinueOwner_Click(object? sender, RoutedEventArgs e)
    {
        if (OwnerBox.SelectedItem is DownloadOwnerRecord { Id.Length: > 0 } owner)
            await Act(async () =>
            {
                if (owner.Kind == "models" && target.ModelId is { } modelId)
                {
                    var resources = State.DownloadTasks.EnsureResourceOwners(owner.Id);
                    var resource = resources.FirstOrDefault(o => o.Models.Any(m => m.Model.Id == modelId));
                    if (resource is null) throw new InvalidOperationException("原任务中已找不到此模型，请返回模型资源重新确认。");
                    await State.ResumeDownloadOwnerAsync(resource.Id);
                }
                else await State.ResumeDownloadOwnerAsync(owner.Id);
            });
        else await Act(State.ContinueAllDownloadsAsync);
    }
    private async Task ContinueSelected(bool newSources)
    {
        if (Selected is not { } row) return;
        var owner = SelectedOwner(live: true);
        if (owner is not null) await State.ResumeDownloadResourceAsync(row.Id, owner.Id, newSources);
        else
        {
            if (newSources) throw new InvalidOperationException("请从原资源入口创建新的来源策略。");
            await State.ResumeStandaloneFileAsync(row.Id);
        }
    }
    private async void Continue_Click(object? sender, RoutedEventArgs e) => await Act(() => ContinueSelected(false));
    private async void NewSource_Click(object? sender, RoutedEventArgs e) => await Act(() => ContinueSelected(true));
    private async void Pause_Click(object? sender, RoutedEventArgs e)
    {
        if (Selected is { } row) await Act(() => State.DownloadTasks.PauseTaskAsync(row.Id));
    }
    private async void Cancel_Click(object? sender, RoutedEventArgs e)
    {
        if (Selected is { } row) await Act(() => State.DownloadTasks.CancelTaskAsync(row.Id));
    }
    private async void Delete_Click(object? sender, RoutedEventArgs e)
    {
        if (Selected is not { } row) return;
        await Act(async () =>
        {
            State.CheckDownloadFileWrite(row.Id);
            var preview = State.DownloadTasks.CleanupPreview(row.Id);
            if (preview.Paths.Length == 0) { Notice.SetStatusMessage("没有可以删除的独占临时文件。"); return; }
            if (State.Root is not { } root) return;
            if (await Dialogs.Confirm(root, "删除未完成文件", $"将删除此任务独占的 {preview.Bytes / 1048576d:N1} MiB 临时数据：\n" + string.Join("\n", preview.Paths), "删除文件", "保留", DialogKind.Destructive))
                await State.DownloadTasks.DeletePartialAsync(row.Id);
        });
    }
    private async void Compatibility_Click(object? sender, RoutedEventArgs e)
    {
        if (Selected is not { } row || State.Root is not { } root) return;
        await Act(async () =>
        {
            if (await Dialogs.Confirm(root, "兼容模式重新下载", $"将保留现有 aria2 断点，使用独立的兼容暂存重新下载此文件，可能额外需要 {row.Record.Size / 1073741824d:N2} GiB。开始前会重新检查磁盘空间，完成后仍须通过原 SHA-256 校验。\n请先暂停任务。", "使用兼容模式", "保留原引擎"))
            {
                State.DownloadTasks.SetTaskCompatibilityMode(row.Id);
                await ContinueSelected(false);
            }
        });
    }
    private async void Open_Click(object? sender, RoutedEventArgs e)
    {
        if (Selected is not { } row) return;
        await Act(() =>
        {
            var folder = Path.GetDirectoryName(row.Record.Destination)!;
            if (!Directory.Exists(folder)) { State.CheckDownloadFileWrite(row.Id); Directory.CreateDirectory(folder); }
            Program.Open(folder);
            return Task.CompletedTask;
        });
    }
}
