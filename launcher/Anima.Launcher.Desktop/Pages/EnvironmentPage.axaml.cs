using Anima.Launcher.ViewModels;
using Anima.Launcher.Core;
using System.Text.Json;

namespace Anima.Launcher.Pages;

public sealed partial class EnvironmentPage : LauncherPage
{
    private readonly EnvironmentAccessViewModel access;
    private bool loading = true;
    private bool active;
    private string? displayedInstallationOwner;
    private string? displayedConfiguration;

    public EnvironmentPage()
    {
        InitializeComponent();
        DataContext = access = new EnvironmentAccessViewModel(State);
        SourceBox.ItemsSource = Program.Sources.Profiles;
        SourceBox.DisplayMemberBinding = new Avalonia.Data.Binding(nameof(SourceProfile.Name));
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        var configuration = JsonSerializer.Serialize(State.Config, JsonFile.Options);
        if (!Shell.ReturningFromDownloads || displayedConfiguration != configuration)
        {
            LoadFields();
        }
        displayedConfiguration = configuration;
        _ = access.RefreshAsync();
        AccessPanel.IsEnabled = !State.Busy;
        State.FieldsReloaded += OnReloaded;
        State.BusyChanged += OnBusy;
        State.ComfyUpdateChanged += OnComfyUpdate;
        State.NodeUpdateChanged += OnNodeUpdate;
        State.DownloadsChanged += OnDownloadsChanged;
        State.DependencyProgressChanged += OnDependencyProgress;
        UpdateComfyMaintenance();
        _ = State.RefreshComfyVersionAsync();
        UpdateNodeMaintenance();
        UpdateInstallationProgress();
        UpdateDependencyProgress();
        ConfigurationPanel.IsEnabled = !State.Busy;
        OpenSetupButton.IsEnabled = !State.Busy;
    }

    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        if (!State.Busy && !State.SetupActive) SyncConfig();
        active = false;
        access.Deactivate();
        State.FieldsReloaded -= OnReloaded;
        State.BusyChanged -= OnBusy;
        State.ComfyUpdateChanged -= OnComfyUpdate;
        State.NodeUpdateChanged -= OnNodeUpdate;
        State.DownloadsChanged -= OnDownloadsChanged;
        State.DependencyProgressChanged -= OnDependencyProgress;
        base.OnNavigatedFrom(e);
    }

    private void OnReloaded() => DispatcherQueue.TryEnqueue(() => { if (active) { LoadFields(); UpdateInstallationProgress(); _ = access.RefreshAsync(); } });
    private void OnBusy(bool busy) => DispatcherQueue.TryEnqueue(() =>
    {
        AccessPanel.IsEnabled = !busy;
        ConfigurationPanel.IsEnabled = !busy;
        OpenSetupButton.IsEnabled = !busy;
        UpdateComfyMaintenance();
        UpdateNodeMaintenance();
        UpdateInstallationProgress();
        UpdateDependencyProgress();
    });
    private void OnDependencyProgress() { if (active) UpdateDependencyProgress(); }
    private void UpdateDependencyProgress()
    {
        var progress = State.DependencyProgressView;
        DependencyProgressPanel.IsVisible = progress is not null;
        var running = State.Busy && State.DependencyActivity?.Status == DependencyProgressStatus.Running;
        ProgressMotion.SetRunning(DependencyProgressBar, running && !dependencyPauseRequested);
        DependencyProgressBar.IsIndeterminate = running && !dependencyPauseRequested && progress?.Indeterminate == true;
        if (progress is null) return;
        DependencyHeading.Text = progress.Heading;
        DependencyDetails.Text = progress.Detail;
        DependencyQuietNotice.Text = progress.QuietNotice;
        DependencyQuietNotice.IsVisible = progress.QuietNotice.Length > 0;
        DependencyProgressBar.Value = progress.Percent;
        PauseDependencyButton.IsVisible = running;
        PauseDependencyButton.IsEnabled = running && !dependencyPauseRequested;
        if (!running) dependencyPauseRequested = false;
        ResumeDependencyButton.IsVisible = State.CanRetry;
        ResumeDependencyButton.IsEnabled = State.CanRetry;
        ResumeDependencyButton.Content = State.DependencyActivity?.Status == DependencyProgressStatus.Failed ? "重试" : "继续";
    }
    private bool dependencyPauseRequested;
    private void PauseDependency_Click(object? sender, RoutedEventArgs e)
    {
        dependencyPauseRequested = true;
        DependencyProgressBar.IsIndeterminate = false;
        ProgressMotion.SetRunning(DependencyProgressBar, false);
        PauseDependencyButton.IsEnabled = false;
        State.PauseTask();
    }
    private async void ResumeDependency_Click(object? sender, RoutedEventArgs e)
    {
        if (State.CanRetry) await State.ResumeTaskAsync();
    }
    private void DependencyLogs_Click(object? sender, RoutedEventArgs e) => Shell.GoToPage(3);
    private void OnDownloadsChanged() => DispatcherQueue.TryEnqueue(() => { if (active) UpdateInstallationProgress(); });
    private void UpdateInstallationProgress()
    {
        var progress = State.InstallationDownloadProgress;
        displayedInstallationOwner = progress?.OwnerId;
        InstallationProgressPanel.IsVisible = progress is not null;
        ProgressMotion.SetStatus(InstallationProgressBar, progress?.Status);
        InstallationProgressBar.IsIndeterminate = progress is { Status: DownloadTaskStatus.Running, Indeterminate: true };
        if (progress is null) return;
        var status = progress.Status switch
        {
            DownloadTaskStatus.Running => "正在安装", DownloadTaskStatus.Pausing => "正在暂停",
            DownloadTaskStatus.Completed => "安装已完成", DownloadTaskStatus.Canceled => "已取消，文件保留",
            DownloadTaskStatus.Failed => "安装未完成，可以重试", DownloadTaskStatus.NeedsReview => "需要处理后继续",
            _ => "安装待继续"
        };
        InstallationStatusText.Text = status + (progress.Detail.Length > 0 ? "\n" + progress.Detail : "");
        InstallationProgressBar.Value = progress.Percent;
        InstallationTransferText.Text = progress.Total > 0
            ? $"已下载 {progress.Received / 1048576d:N1} / {progress.Total / 1048576d:N1} MiB"
                + (progress.Speed > 0 ? $" · {progress.Speed / 1048576d:N1} MiB/s" : "")
                + (progress.Indeterminate ? "\n正在处理安装步骤。" : "")
            : progress.Status is DownloadTaskStatus.Running or DownloadTaskStatus.Pausing ? "正在处理安装步骤。" : "已完成的下载和安装步骤会在继续时复用。";
        InstallationErrorText.Text = progress.Error;
        InstallationErrorText.IsVisible = progress.Error.Length > 0;
        PauseInstallationButton.IsVisible = progress.Status is DownloadTaskStatus.Running or DownloadTaskStatus.Pausing;
        PauseInstallationButton.IsEnabled = progress.Status == DownloadTaskStatus.Running;
        ResumeInstallationButton.IsVisible = progress.Status is DownloadTaskStatus.Queued or DownloadTaskStatus.Paused or DownloadTaskStatus.Failed or DownloadTaskStatus.NeedsReview;
        ResumeInstallationButton.IsEnabled = !State.Busy;
        NewSourceInstallationButton.IsVisible = ResumeInstallationButton.IsVisible;
        NewSourceInstallationButton.IsEnabled = !State.Busy;
        ResumeInstallationButton.Content = progress.Status is DownloadTaskStatus.Failed or DownloadTaskStatus.NeedsReview ? "重试安装" : "继续安装";
    }
    private async void PauseInstallation_Click(object? sender, RoutedEventArgs e)
    {
        if (displayedInstallationOwner is not { } owner) return;
        try { await State.PauseInstallationDownloadAsync(owner); }
        catch (Exception error) { await ShowError(error); }
    }
    private async void ResumeInstallation_Click(object? sender, RoutedEventArgs e)
    {
        if (displayedInstallationOwner is not { } owner || State.Busy) return;
        await State.ResumeDownloadOwnerAsync(owner);
    }
    private void InstallationDetails_Click(object? sender, RoutedEventArgs e) => Shell.OpenDownloads(1, displayedInstallationOwner);
    private async void NewSourceInstallation_Click(object? sender, RoutedEventArgs e)
    {
        if (displayedInstallationOwner is { } owner && !State.Busy) await State.ResumeDownloadOwnerAsync(owner, newSources: true);
    }
    private void OnComfyUpdate() => DispatcherQueue.TryEnqueue(() => { if (active) UpdateComfyMaintenance(); });
    private void UpdateComfyMaintenance()
    {
        State.RestoreComfyUpdatePlan();
        var writable = !State.Config.ReadOnlyConnection;
        ComfyVersionStatus.Text = State.ComfyUpdateStatus;
        ComfyCurrentVersionText.Text = State.ComfyCurrentVersion;
        ComfyTargetVersionText.Text = State.ComfyTargetVersion;
        ComfyReleaseNotesButton.IsVisible = State.ComfyReleaseUrl.Length > 0;
        CurrentEnvironmentText.Text = "ComfyUI：" + State.Config.ComfyRoot + "\nPython：" + State.Config.Python;
        OptionalDependencyStatusText.Text = writable ? State.ComfyOptionalDependencyStatus : LauncherConfig.ReadOnlyMaintenanceNotice;
        ComfyMaintenancePanel.IsEnabled = !State.Config.InstallPending && State.Config.ComfyRoot.Length > 0;
        CheckComfyButton.IsEnabled = !State.Busy && (!writable || !State.ComfyRecoveryPending);
        UpdateComfyButton.IsEnabled = writable && !State.Busy && State.ComfyUpdateReady;
        RollbackComfyButton.IsEnabled = writable && !State.Busy && State.ComfyCanRollback;
        RepairUpdateDependenciesButton.IsVisible = State.ComfyNeedsDependencyRepair;
        RepairUpdateDependenciesButton.IsEnabled = writable && !State.Busy && State.ComfyNeedsDependencyRepair;
        AdvancedComfyMaintenanceButton.IsEnabled = writable && !State.Busy && !State.ComfyRecoveryPending;
        StartUpdatedWorkbenchButton.IsEnabled = !State.Busy && !State.ComfyRecoveryPending;
        StartUpdatedWorkbenchButton.IsVisible = State.ComfyCoreVerified && !State.ComfyRecoveryPending;
    }
    private async void CheckComfy_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.CheckComfyUpdateAsync(); }
    private async void UpdateComfy_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.ApplyComfyUpdateAsync(); }
    private async void RollbackComfy_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.RollbackComfyUpdateAsync(); }
    private async void RepairComfy_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.RepairComfyDependenciesAsync(); }
    private async void RepairUpdateDependencies_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.RepairComfyUpdateDependenciesAsync(); }
    private async void StartUpdatedWorkbench_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.Run(State.StartServicesAsync); }
    private void ComfyReleaseNotes_Click(object? sender, RoutedEventArgs e) { if (State.ComfyReleaseUrl.Length > 0) Program.Open(State.ComfyReleaseUrl); }
    private void OnNodeUpdate() => DispatcherQueue.TryEnqueue(() => { if (active) UpdateNodeMaintenance(); });
    private void UpdateNodeMaintenance()
    {
        State.RestoreNodeUpdatePlan();
        var writable = !State.Config.ReadOnlyConnection;
        NodeVersionStatus.Text = writable && State.ComfyRecoveryPending
            ? "ComfyUI 更新恢复尚未完成，请先恢复本体或修复更新依赖，再维护节点。"
            : State.NodeUpdateStatus;
        NodeUpdateList.ItemsSource = State.NodeUpdateRows;
        NodeMaintenancePanel.IsEnabled = !State.Busy && (!writable || !State.ComfyRecoveryPending) && !State.Config.InstallPending && State.Config.ComfyRoot.Length > 0;
        UpdateNodesButton.IsEnabled = writable && State.NodesHaveUpdatePlan;
        UpdateNodesButton.Content = State.NodesUpdateReady ? "备份并更新节点" : "固定节点依赖";
        RollbackNodesButton.IsEnabled = writable && State.NodesCanRollback;
    }
    private async void CheckNodes_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.CheckNodeUpdatesAsync(); }
    private async void UpdateNodes_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.ApplyNodeUpdatesAsync(); }
    private async void RollbackNodes_Click(object? sender, RoutedEventArgs e) { SyncConfig(); await State.RollbackNodeUpdatesAsync(); }
    private void OpenSetup_Click(object? sender, RoutedEventArgs e) => Shell.OpenSetup();
    private async void SaveSources_Click(object? sender, RoutedEventArgs e)
    {
        try
        {
            State.SaveDownloadSettings((SourceBox.SelectedItem as SourceProfile)?.Id ?? "official",
                GitMirrorBox.Text ?? "", HfMirrorBox.Text ?? "", PipBox.Text ?? "",
                (NetworkModeBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? "system", ProxyBox.Text ?? "", CustomRepoBox.Text ?? "");
        }
        catch (Exception ex) { await ShowError(ex); }
    }

    private void LoadFields()
    {
        loading = true;
        try
        {
            var c = State.Config;
            var draft = State.PendingEnvironmentFields;
            SourceBox.SelectedItem = Program.Sources.Profiles.FirstOrDefault(s => s.Id == (draft?.SourceId ?? c.SourceId)) ?? Program.Sources.Profiles[0];
            GitMirrorBox.Text = draft?.GitMirror ?? c.GitMirror;
            HfMirrorBox.Text = draft?.HfMirror ?? c.ModelMirror;
            PipBox.Text = draft?.PipIndex ?? c.PipIndex;
            NetworkModeBox.SelectedIndex = c.NetworkMode switch { "direct" => 1, "custom" => 2, _ => 0 };
            ProxyBox.Text = c.ProxyAddress;
            CustomRepoBox.Text = draft?.CustomRepository ?? c.CustomRepository;
            SystemInfo.Text = State.SystemInfoText;
            ProfileText.Text = Program.ModelProfiles.Get(c.SelectedProfile).Label;
            ConfigurationPanel.IsEnabled = !State.Busy;
            OpenSetupButton.IsEnabled = !State.Busy;
            UpdateComfyMaintenance();
            UpdateNodeMaintenance();
        }
        finally { loading = false; }
    }

    // This is a draft only. DesktopSession.Run atomically validates and applies it
    // after taking the task gate, so changing pages cannot mutate an active install.
    public void SyncConfig()
    {
        if (loading || State.Busy) return;
        var c = State.Config;
        var previous = State.PendingEnvironmentFields;
        var fresh = previous?.Fresh ?? State.FreshInstallRequested;
        var draft = new EnvironmentFields(
            previous?.ComfyRoot ?? (fresh ? c.InstallRoot : c.ComfyRoot), previous?.Python ?? c.Python,
            (SourceBox.SelectedItem as SourceProfile)?.Id ?? c.SourceId,
            GitMirrorBox.Text ?? "", HfMirrorBox.Text ?? "", PipBox.Text ?? "", CustomRepoBox.Text ?? "",
            fresh, previous?.PythonExplicit ?? c.PythonExplicit);
        // Visiting maintenance alone must not mark the environment as a pending change.
        State.PendingEnvironmentFields = previous is null && draft.SourceId == c.SourceId &&
            draft.GitMirror == c.GitMirror && draft.HfMirror == c.ModelMirror && draft.PipIndex == c.PipIndex &&
            draft.CustomRepository == c.CustomRepository ? null : draft;
    }

    private void Input_Changed(object? sender, TextChangedEventArgs e) => SyncConfig();

    private void Source_Changed(object? sender, SelectionChangedEventArgs e)
    {
        if (loading) return;
        if (SourceBox.SelectedItem is SourceProfile p && p.Id != "custom")
        {
            loading = true;
            GitMirrorBox.Text = p.GitTemplate;
            HfMirrorBox.Text = p.HuggingFaceBase;
            PipBox.Text = p.PipIndex;
            loading = false;
        }
        SyncConfig();
    }

    private async Task ShowError(Exception ex)
    {
        State.AppendLog(ex.Message);
        State.SetStatus(ex.Message, MessageTone.Error);
        if (State.Root is { } root) await Dialogs.Error(root, ex.Message);
    }
}
