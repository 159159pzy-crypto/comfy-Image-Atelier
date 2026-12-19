using Anima.Launcher.ViewModels;

namespace Anima.Launcher.Pages;

public sealed partial class ServicesPage : LauncherPage
{
    private readonly ServicesViewModel viewModel = new();
    private readonly DispatcherTimer timer;
    private EnvironmentAccessViewModel? access;
    private ServiceInfo comfy = new();
    private ServiceInfo studio = new();
    private bool probing;
    private bool active;
    private bool hasSnapshot;
    private CancellationTokenSource? probe;
    private int visibilityRevision;

    public ServicesPage()
    {
        InitializeComponent();
        DataContext = viewModel;
        timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(3) };
        timer.Tick += async (_, _) => await Refresh();
    }

    protected override async void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        hasSnapshot = false;
        State.BusyChanged += OnBusy;
        State.FieldsReloaded += OnReloaded;
        State.SoftwareUpdateChanged += OnReloaded;
        State.PresentationVisibilityChanged += VisibilityChanged;
        _ = RefreshLaunchPermissionAsync();
        await Refresh();
        if (active && State.PresentationVisible) timer.Start();
    }

    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        active = false;
        access?.Deactivate();
        timer.Stop();
        probe?.Cancel();
        State.BusyChanged -= OnBusy;
        State.FieldsReloaded -= OnReloaded;
        State.SoftwareUpdateChanged -= OnReloaded;
        State.PresentationVisibilityChanged -= VisibilityChanged;
        base.OnNavigatedFrom(e);
    }

    private void OnBusy(bool busy) => DispatcherQueue.TryEnqueue(() => { if (active) Apply(); });
    private void OnReloaded() => DispatcherQueue.TryEnqueue(() => { if (active) _ = RefreshLaunchPermissionAsync(); });

    private async Task RefreshLaunchPermissionAsync()
    {
        access ??= new EnvironmentAccessViewModel(State);
        Apply();
        await access.RefreshAsync();
        if (active) Apply();
    }

    private void VisibilityChanged(bool visible)
    {
        visibilityRevision++;
        hasSnapshot = false;
        timer.Stop();
        probe?.Cancel();
        if (active && visible) { _ = Refresh(); timer.Start(); }
    }

    private async Task Refresh()
    {
        if (probing || !active || !State.PresentationVisible) return;
        probing = true;
        var revision = visibilityRevision;
        using var lifetime = new CancellationTokenSource();
        probe = lifetime;
        try
        {
            // These probes are independent; a slow backend should not delay the other.
            var comfyTask = State.ProbeComfyAsync(lifetime.Token);
            var studioTask = State.ProbeWebUIAsync(lifetime.Token);
            await Task.WhenAll(comfyTask, studioTask);
            comfy = await comfyTask;
            studio = await studioTask;
            if (studio.Running && studio.Access?.Online != false && comfy.Status == "needs_restart")
            {
                studio.Status = "needs_restart";
                studio.Detail = comfy.Detail;
            }
            if (active && State.PresentationVisible && !lifetime.IsCancellationRequested)
            {
                // The initial result replaces placeholders and is not a service state change.
                Apply(animate: hasSnapshot);
                hasSnapshot = true;
            }
        }
        catch (OperationCanceledException) when (lifetime.IsCancellationRequested) { }
        catch (Exception ex) { State.AppendLog("服务状态检测：" + ex.Message); }
        finally
        {
            probe = null;
            probing = false;
            if (active && State.PresentationVisible && revision != visibilityRevision) _ = Refresh();
        }
    }

    private void Apply(bool animate = false)
    {
        SoftwareUpdateNotice.IsVisible = State.SoftwareUpdateNotice.Length > 0;
        SoftwareUpdateNotice.Description = State.SoftwareUpdateNotice;
        var busy = State.Busy;
        var draft = State.PendingEnvironmentFields;
        var fresh = draft?.Fresh ?? (State.FreshInstallRequested || State.Config.InstallPending);
        var canLaunch = !State.Config.ReadOnlyConnection || access?.CanLaunch == true;
        ComfyCard.Update(comfy, busy || fresh || State.Config.InstallPending, canLaunch, animate);
        StudioCard.Update(studio, busy || fresh || State.Config.InstallPending, animate: animate);
        viewModel.Refresh(State, comfy, studio, canLaunch);
    }

    private void Welcome_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 760;
        Grid.SetRow(WelcomeActions, narrow ? 1 : 0);
        Grid.SetColumn(WelcomeActions, narrow ? 0 : 1);
        WelcomeActions.HorizontalAlignment = narrow ? HorizontalAlignment.Left : HorizontalAlignment.Stretch;
        WelcomeActions.Orientation = narrow && e.NewSize.Width >= 610 ? Orientation.Horizontal : Orientation.Vertical;
        WelcomeGrid.RowSpacing = narrow ? 16 : 0;
    }

    private void Folders_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 820;
        if (sender is Grid folders) folders.RowSpacing = narrow ? 12 : 0;
        Grid.SetRow(FolderActions, narrow ? 1 : 0);
        Grid.SetColumn(FolderActions, narrow ? 0 : 1);
    }

    private void Services_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 880;
        Grid.SetColumnSpan(ComfyCard, narrow ? 2 : 1);
        Grid.SetColumnSpan(StudioCard, narrow ? 2 : 1);
        Grid.SetRow(StudioCard, narrow ? 1 : 0);
        Grid.SetColumn(StudioCard, narrow ? 0 : 1);
        ServicesGrid.RowSpacing = narrow ? 12 : 0;
        ServicesGrid.ColumnSpacing = narrow ? 0 : 14;
    }

    private async Task RunService(Func<CancellationToken, Task> action)
    {
        if (State.Busy) return;
        Shell.SyncPagesIntoConfig();
        await State.RunInteractiveStartAsync(action);
        await Refresh();
    }

    private async void ComfyStart_Click(object? sender, RoutedEventArgs e) => await RunService(State.StartComfyAsync);
    private async void StudioStart_Click(object? sender, RoutedEventArgs e) => await RunService(State.StartWebUIAsync);

    private async void ComfyStop_Click(object? sender, RoutedEventArgs e)
    {
        await State.StopServiceAsync("ComfyUI", comfy, studio.Running);
        await Refresh();
    }
    private async void StudioStop_Click(object? sender, RoutedEventArgs e)
    {
        await State.StopServiceAsync("WebUI", studio, studio.Running);
        await Refresh();
    }
    private void ComfyOpen_Click(object? sender, RoutedEventArgs e) => Program.Open(comfy.Url);
    private async void StudioOpen_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        await State.OpenLocalWorkbenchAsync();
        await Refresh();
    }

    private async void StartAll_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        var draft = State.PendingEnvironmentFields;
        if (string.IsNullOrWhiteSpace(draft?.ComfyRoot ?? State.Config.ComfyRoot) || (draft?.Fresh ?? (State.FreshInstallRequested || State.Config.InstallPending))) { Shell.GoToPage(1); return; }
        // Always recheck live parameters on an explicit start: the periodic snapshot may be stale.
        await RunService(State.StartServicesAsync);
    }
    private void Configure_Click(object? sender, RoutedEventArgs e)
    {
        Shell.GoToPage(1);
        if (string.IsNullOrWhiteSpace(State.Config.ComfyRoot)) State.SetSetupMode(false);
    }

    private void SoftwareUpdate_Click(object? sender, RoutedEventArgs e) => Shell.GoToPage(4);

    private async void Folder_Click(object? sender, RoutedEventArgs e)
    {
        if (sender is Control { Tag: string category } anchor)
            await State.OpenModelFolderAsync(category, anchor is MenuItem ? MoreFoldersButton : anchor);
    }
}
