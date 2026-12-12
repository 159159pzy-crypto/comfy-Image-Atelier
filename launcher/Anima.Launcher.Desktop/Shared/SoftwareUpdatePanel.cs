namespace Anima.Launcher;

/// <summary>The same update workflow is used by portable and installed launchers.</summary>
public sealed class SoftwareUpdatePanel : UserControl
{
    private readonly TextBlock version = new() { TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock status = new SelectableTextBlock { TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock notes = new SelectableTextBlock { TextWrapping = TextWrapping.Wrap };
    private readonly ToggleSwitch automatic = new() { OnContent = "自动检查已开启", OffContent = "仅手动检查" };
    private readonly Button check = new() { Content = "检查更新" };
    private readonly Button download = new() { Content = "下载更新" };
    private readonly Button install = new() { Content = "重启并更新" };
    private readonly Button pause = new() { Content = "暂停下载" };
    private readonly HyperlinkButton details = new() { Content = "查看下载详情", HorizontalAlignment = HorizontalAlignment.Left };
    private readonly ProgressBar progress = new() { Minimum = 0, Maximum = 100, Height = 5 };
    private readonly Expander releaseNotes;
    private bool loading;
    private bool subscribed;
    private bool refreshQueued;
    private DesktopSession State => App.Shared;

    public SoftwareUpdatePanel()
    {
        version.Classes.Set("BodyStrongTextBlockStyle", true);
        status.Classes.Set("StudioBodyStyle", true);
        notes.Classes.Set("StudioBodyStyle", true);
        install.Classes.Set("StudioPrimaryButtonStyle", true);
        var body = new StackPanel { Spacing = 12 };
        body.Children.Add(new TextBlock { Text = "软件更新", FontSize = 18, FontWeight = FontWeight.SemiBold });
        body.Children.Add(version);
        body.Children.Add(status);
        body.Children.Add(new Card
        {
            Header = "自动检查新版本",
            Description = "每 24 小时检查一次；下载和重启由你决定。",
            ActionContent = automatic,
        });
        var buttons = new WrapPanel { Orientation = Orientation.Horizontal, ItemWidth = 145, ItemHeight = 48 };
        foreach (var button in new[] { check, download, pause, install })
        {
            button.Margin = new Thickness(0, 0, 8, 8);
            AutomationProperties.SetName(button, button.Content?.ToString() ?? "");
            buttons.Children.Add(button);
        }
        body.Children.Add(buttons);
        body.Children.Add(progress);
        body.Children.Add(details);
        releaseNotes = new Expander
        {
            Header = "更新说明",
            HorizontalAlignment = HorizontalAlignment.Stretch,
            HorizontalContentAlignment = HorizontalAlignment.Stretch,
            Content = new ScrollViewer { MaxHeight = 240, Content = notes, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled },
        };
        body.Children.Add(releaseNotes);
        Content = new Border { Classes = { "StudioPanelStyle" }, Padding = new Thickness(22), Child = body };
        automatic.IsCheckedChanged += AutomaticChanged;
        check.Click += async (_, _) => await State.CheckSoftwareUpdatesAsync(true);
        download.Click += async (_, _) => await State.DownloadSoftwareUpdateAsync();
        pause.Click += async (_, _) => await State.PauseSoftwareDownloadAsync();
        details.Click += (_, _) => App.Shell.OpenDownloads(4, State.SoftwareDownloadOwnerId);
        install.Click += async (_, _) =>
        {
            App.Shell.SyncPagesIntoConfig();
            await State.RestartForSoftwareUpdateAsync();
        };
        Loaded += (_, _) =>
        {
            if (subscribed) return;
            subscribed = true;
            State.SoftwareUpdateChanged += RefreshRequested;
            State.DownloadsChanged += RefreshRequested;
            State.BusyChanged += BusyChanged;
            State.PresentationVisibilityChanged += BusyChanged;
            Refresh();
        };
        Unloaded += (_, _) =>
        {
            if (!subscribed) return;
            subscribed = false;
            State.SoftwareUpdateChanged -= RefreshRequested;
            State.DownloadsChanged -= RefreshRequested;
            State.BusyChanged -= BusyChanged;
            State.PresentationVisibilityChanged -= BusyChanged;
        };
        AutomationProperties.SetName(this, "软件更新");
    }

    private void BusyChanged(bool _) => RefreshRequested();
    private void RefreshRequested()
    {
        if (refreshQueued) return;
        refreshQueued = true;
        Dispatcher.UIThread.Post(() => { refreshQueued = false; if (subscribed && State.PresentationVisible) Refresh(); });
    }

    private void Refresh()
    {
        loading = true;
        try
        {
            version.Text = State.SoftwareVersionText;
            status.Text = State.SoftwareUpdateStatus;
            automatic.IsChecked = State.Config.AutoCheckUpdates;
            automatic.IsEnabled = !State.Busy;
            check.IsEnabled = !State.CheckingSoftwareUpdate && !State.Busy;
            check.Content = State.CheckingSoftwareUpdate ? "正在检查…" : "检查更新";
            download.IsVisible = State.HasSoftwareRelease && !State.SoftwareUpdateReady;
            download.IsEnabled = !State.Busy && !State.CheckingSoftwareUpdate && !State.DownloadingSoftwareUpdate;
            download.Content = State.SoftwareDownloadNeedsRetry ? "重试下载" : State.SoftwareDownloadPaused ? "继续下载" : "下载更新";
            AutomationProperties.SetName(download, download.Content?.ToString() ?? "");
            pause.IsVisible = State.DownloadingSoftwareUpdate;
            pause.IsEnabled = State.DownloadingSoftwareUpdate;
            install.IsVisible = State.SoftwareUpdateReady;
            install.IsEnabled = State.SoftwareUpdateReady && !State.Busy && !State.CheckingSoftwareUpdate;
            progress.IsVisible = State.DownloadingSoftwareUpdate || State.SoftwareDownloadPaused;
            ProgressMotion.SetRunning(progress, State.DownloadingSoftwareUpdate);
            progress.IsIndeterminate = State.DownloadingSoftwareUpdate && State.SoftwareUpdatePercent < 0;
            progress.Value = Math.Clamp(State.SoftwareUpdatePercent, 0, 100);
            details.IsVisible = State.SoftwareDownloadOwnerId is not null;
            notes.Text = State.SoftwareReleaseNotes;
            releaseNotes.IsVisible = !string.IsNullOrEmpty(notes.Text);
        }
        finally { loading = false; }
    }

    private void AutomaticChanged(object? sender, RoutedEventArgs e)
    {
        if (loading) return;
        State.SetAutomaticSoftwareUpdates((automatic.IsChecked == true));
        Refresh();
    }
}
