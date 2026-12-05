using Anima.Launcher.Core;
using H.NotifyIcon;
using Microsoft.UI;
using Microsoft.UI.Windowing;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Navigation;
using System.Drawing;
using System.Runtime.InteropServices;
using Windows.Graphics;
using Brush = Microsoft.UI.Xaml.Media.Brush;

namespace Anima.Launcher;

public sealed partial class MainWindow : Window
{
    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr hWnd);
    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hWnd);

    internal LauncherState State { get; }

    private readonly bool forceShow;
    private TaskbarIcon? tray;
    private volatile bool reallyClose;
    private bool exiting;
    private Task? downloadShutdown;
    private bool offerForceExit;
    private bool diagnosisOpen;
    private bool minimizeNotified;
    private int selectedPage;
    private int downloadsOriginPage;
    private Page? downloadsOrigin;
    private NavigationCacheMode downloadsOriginCache;
    private Pages.DownloadsScrollPosition[] downloadsOriginScroll = [];
    internal bool ReturningFromDownloads { get; private set; }
    internal string DownloadsReturnText => "返回" + (downloadsOriginPage switch
    {
        1 => "安装环境", 2 => "模型资源", 3 => "日志", 4 => "设置", 5 => "安装向导", _ => "概览",
    });
    private bool downloadCancelable;
    private string statusBrushKey = "StudioSecondaryBrush";
    private readonly DispatcherTimer updateTimer = new() { Interval = TimeSpan.FromHours(1) };

    public MainWindow(App app, bool forceShow)
    {
        this.forceShow = forceShow;
        InitializeComponent();
        StudioTheme.ScopeResources(RootGrid);
        Title = "Comfy Image Atelier · 安装与启动";
        SystemBackdrop = new MicaBackdrop();
        ExtendsContentIntoTitleBar = true;
        SetTitleBar(AppTitleBar);

        var hwnd = Win32Interop.GetWindowFromWindowId(AppWindow.Id);
        var scale = GetDpiForWindow(hwnd) / 96.0;
        var area = DisplayArea.GetFromWindowId(AppWindow.Id, DisplayAreaFallback.Primary).WorkArea;
        var width = Math.Min((int)(1160 * scale), Math.Max(640, area.Width - (int)(32 * scale)));
        var height = Math.Min((int)(820 * scale), Math.Max(480, area.Height - (int)(32 * scale)));
        AppWindow.Resize(new SizeInt32(width, height));
        if (AppWindow.Presenter is OverlappedPresenter presenter)
        {
            presenter.PreferredMinimumWidth = Math.Min((int)(760 * scale), width);
            presenter.PreferredMinimumHeight = Math.Min((int)(600 * scale), height);
        }
        var size = AppWindow.Size;
        AppWindow.Move(new PointInt32(area.X + (area.Width - size.Width) / 2, area.Y + (area.Height - size.Height) / 2));
        try { AppWindow.SetIcon(Path.Combine(AppContext.BaseDirectory, "app.ico")); } catch { }

        State = new LauncherState(() => Content?.XamlRoot, ShowWindow)
        {
            ForceShow = forceShow,
            HideWindow = () => { try { if (tray is not null) AppWindow.Hide(); } catch { } RefreshPresentationVisibility(); },
        };
        app.State = State; // Pages resolve state via App.Shared during navigation.
        ConfigurationNotice.Message = State.ConfigurationNotice;
        ConfigurationNotice.IsOpen = State.ConfigurationNotice.Length > 0;
        WireState();
        State.SoftwareUpdateExitRequested += () => DispatcherQueue.TryEnqueue(() => Exit(false));
        Program.UpdateExitRequested += OnSoftwareUpdateExit;
        updateTimer.Tick += async (_, _) => await State.CheckSoftwareUpdatesAsync(false);

        GoToPage(State.SetupActive ? 5 : 0);
        RootGrid.ActualThemeChanged += (_, _) => RefreshThemeChrome();
        RootGrid.SizeChanged += (_, e) => BrandCopy.Visibility = e.NewSize.Width < 720 ? Visibility.Collapsed : Visibility.Visible;

        CreateTray();
        StartShowSignalListener();
        AppWindow.Closing += OnClosing;
        AppWindow.Changed += (_, _) => RefreshPresentationVisibility();
        Activated += OnActivated;
        ApplyTheme();
        Program.Log("原生窗口就绪");
        State.ScheduleCacheMaintenance();
    }

    private void WireState()
    {
        State.StatusChanged += text => DispatcherQueue.TryEnqueue(() =>
        {
            StatusText.Text = text;
            statusBrushKey = "StudioSecondaryBrush";
            StatusText.Foreground = ThemeBrush(statusBrushKey);
        });
        State.ProgressChanged += value => DispatcherQueue.TryEnqueue(() =>
        {
            TaskProgress.IsIndeterminate = value < 0;
            if (value >= 0) TaskProgress.Value = value;
        });
        State.BusyChanged += busy => DispatcherQueue.TryEnqueue(() =>
        {
            if (busy) { TaskProgress.Value = 0; TaskProgress.IsIndeterminate = true; }
            else { TaskProgress.IsIndeterminate = false; downloadCancelable = false; }
            UpdateTaskState();
        });
        State.DownloadCancelable += on => DispatcherQueue.TryEnqueue(() => { downloadCancelable = on; UpdateTaskState(); });
        State.TaskStateChanged += () => DispatcherQueue.TryEnqueue(UpdateTaskState);
        State.TaskProgressChanged += text => DispatcherQueue.TryEnqueue(() =>
        {
            ProgressDetail.Text = text;
            ProgressDetail.Visibility = string.IsNullOrWhiteSpace(text) ? Visibility.Collapsed : Visibility.Visible;
        });
        State.Scanned += scan => DispatcherQueue.TryEnqueue(() => State.RebuildRows(scan));
        State.NavigateRequested += index => DispatcherQueue.TryEnqueue(() => GoToPage(index));
        State.TaskFailed += ex => DispatcherQueue.TryEnqueue(async () =>
        {
            State.AppendLog(ex.Message);
            statusBrushKey = "StudioDangerBrush";
            StatusText.Foreground = ThemeBrush(statusBrushKey);
            StatusText.Text = ex.Message;
            ShowWindow();
            if (!State.SetupActive && Content?.XamlRoot is { } root && !diagnosisOpen
                && await Dialogs.ConfirmCancel(root, "操作未完成", DiagnosticRedaction.Text(ex.Message), "环境诊断"))
                await ShowEnvironmentDiagnosisAsync(lastFailure: ex.Message);
        });
        State.FieldsReloaded += () => DispatcherQueue.TryEnqueue(() => ApplyTheme());
        State.SetupChanged += () => DispatcherQueue.TryEnqueue(UpdateSetupChrome);
    }

    // --- Navigation ---

    internal async Task ShowEnvironmentDiagnosisAsync(bool useSetupDraft = false, string? lastFailure = null)
    {
        if (diagnosisOpen || Content?.XamlRoot is not { } root) return;
        diagnosisOpen = true;
        using var lifetime = new CancellationTokenSource(TimeSpan.FromMinutes(3));
        try
        {
            var config = (useSetupDraft ? State.SetupPlan?.CreateConfig() ?? State.Setup.Draft : State.Config).Clone();
            var download = State.DownloadTasks.RecoveryWarning;
            var text = new TextBlock { Text = "正在检查所选环境…", TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true,
                Style = (Style)Application.Current.Resources["StudioBodyStyle"] };
            var dialog = Dialogs.Create(root, "环境诊断", new ScrollViewer
            {
                Content = text, MaxHeight = Math.Clamp(root.Size.Height - 260, 120, 510), HorizontalScrollMode = ScrollMode.Disabled,
            }, "复制脱敏报告", "关闭", ContentDialogButton.Close);
            dialog.IsPrimaryButtonEnabled = false;
            dialog.Closed += (_, _) => lifetime.Cancel();
            async Task InspectAsync()
            {
                try
                {
                    var report = await Task.Run(() => EnvironmentDiagnosis.CheckAsync(config, Program.Runtime, Program.StateDir,
                        lifetime.Token, download, lastFailure), lifetime.Token);
                    text.Text = report.ToShareableText();
                    dialog.IsPrimaryButtonEnabled = true;
                }
                catch (OperationCanceledException) { text.Text = "诊断未完成。可重新运行检查。"; }
                catch (Exception error)
                {
                    text.Text = "诊断未完成。" + DiagnosticRedaction.Text(error.Message);
                    State.AppendLog(text.Text);
                }
            }
            var inspection = InspectAsync();
            var result = await dialog.ShowAsync();
            await inspection;
            if (result == ContentDialogResult.Primary && dialog.IsPrimaryButtonEnabled)
            {
                var data = new Windows.ApplicationModel.DataTransfer.DataPackage();
                data.SetText(text.Text);
                Windows.ApplicationModel.DataTransfer.Clipboard.SetContent(data);
                State.SetStatus("已复制脱敏诊断报告。");
            }
        }
        catch (Exception error) { State.SetStatus(DiagnosticRedaction.Text(error.Message)); }
        finally { diagnosisOpen = false; }
    }

    private void UpdateTaskState()
    {
        PauseButton.Visibility = State.Busy ? Visibility.Visible : Visibility.Collapsed;
        CancelButton.Visibility = State.Busy && downloadCancelable ? Visibility.Visible : Visibility.Collapsed;
        RetryButton.Visibility = !State.Busy && State.CanRetry ? Visibility.Visible : Visibility.Collapsed;
    }

    private void Nav_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { Tag: string tag } && int.TryParse(tag, out var index)) GoToPage(index);
    }

    internal void GoToPage(int index)
    {
        if (index == 6) { OpenDownloads(); return; }
        if (selectedPage == 6 && index == downloadsOriginPage) { ReturnFromDownloads(); return; }
        ReleaseDownloadsOrigin();
        if (index == 1 && Anima.Launcher.Core.SetupRouting.OpenWizardFromEnvironmentPage(State.Config, State.SetupActive))
        {
            OpenSetup();
            return;
        }
        // Tray and background service actions cannot abandon a running wizard.
        if (State.SetupActive && index != 3 && index != 6) index = 5;
        selectedPage = Math.Clamp(index, 0, 6);
        var page = selectedPage switch
        {
            1 => typeof(Pages.EnvironmentPage),
            2 => typeof(Pages.ModelsPage),
            3 => typeof(Pages.LogsPage),
            4 => typeof(Pages.SettingsPage),
            5 => typeof(Pages.SetupPage),
            6 => typeof(Pages.DownloadsPage),
            _ => typeof(Pages.ServicesPage),
        };
        if (ContentFrame.CurrentSourcePageType != page) ContentFrame.Navigate(page);
        ContentFrame.BackStack.Clear();
        ContentFrame.ForwardStack.Clear();
        UpdateNavigation();
        UpdateSetupChrome();
    }

    internal void OpenDownloads() => OpenDownloads(selectedPage == 6 ? downloadsOriginPage : selectedPage);

    internal void OpenDownloads(int originPage, string? ownerId = null, string? modelId = null)
    {
        if (selectedPage != 6)
        {
            downloadsOriginPage = State.SetupActive ? 5 : Math.Clamp(originPage, 0, 5);
            downloadsOrigin = ContentFrame.Content as Page;
            downloadsOriginScroll = (downloadsOrigin as Pages.LauncherPage)?.CaptureDownloadsScroll() ?? [];
            if (downloadsOrigin is not null)
            {
                downloadsOriginCache = downloadsOrigin.NavigationCacheMode;
                downloadsOrigin.NavigationCacheMode = NavigationCacheMode.Required;
            }
            selectedPage = 6;
            ContentFrame.Navigate(typeof(Pages.DownloadsPage), new Pages.DownloadsTarget(ownerId, modelId));
        }
        else if (ContentFrame.Content is Pages.DownloadsPage downloads)
            downloads.ShowTarget(new(ownerId, modelId));
        UpdateNavigation();
        UpdateSetupChrome();
    }

    internal void ReturnFromDownloads()
    {
        var origin = State.SetupActive ? 5 : downloadsOriginPage;
        var canReturn = downloadsOrigin is not null && ContentFrame.CanGoBack
            && ContentFrame.BackStack[^1].SourcePageType == downloadsOrigin.GetType()
            && origin == downloadsOriginPage;
        selectedPage = origin;
        ReturningFromDownloads = true;
        try
        {
            if (canReturn) ContentFrame.GoBack();
            else GoToPage(origin);
            if (canReturn && ContentFrame.Content is Pages.LauncherPage page) page.RestoreDownloadsScroll(downloadsOriginScroll);
        }
        finally
        {
            ReturningFromDownloads = false;
            ReleaseDownloadsOrigin();
        }
        ContentFrame.BackStack.Clear();
        ContentFrame.ForwardStack.Clear();
        UpdateNavigation();
        UpdateSetupChrome();
    }

    private void ReleaseDownloadsOrigin()
    {
        if (downloadsOrigin is not null) downloadsOrigin.NavigationCacheMode = downloadsOriginCache;
        downloadsOrigin = null;
        downloadsOriginScroll = [];
    }

    private void Downloads_Click(object sender, RoutedEventArgs e) => OpenDownloads();

    private void UpdateSetupChrome()
    {
        NormalNavigation.Visibility = State.SetupActive ? Visibility.Collapsed : Visibility.Visible;
        SetupReturnButton.Visibility = State.SetupActive && selectedPage != 5 ? Visibility.Visible : Visibility.Collapsed;
        TaskFooter.Visibility = State.SetupActive ? Visibility.Collapsed : Visibility.Visible;
    }

    internal void ShowSetupLogs() => GoToPage(3);
    internal void OpenSetup()
    {
        if (State.Busy && !State.SetupActive) { State.SetStatus("请等待当前任务完成，再打开安装向导。"); return; }
        try
        {
            if (!State.SetupActive)
            {
                ReadPagesIntoConfig();
                State.ApplyPendingFields();
                State.BeginSetup();
            }
            if (State.SetupActive) GoToPage(5);
        }
        catch (Exception ex) { State.AppendLog(ex.Message); State.SetStatus(ex.Message); }
    }
    private void SetupReturn_Click(object sender, RoutedEventArgs e)
    {
        if (selectedPage == 6) ReturnFromDownloads();
        else GoToPage(5);
    }

    internal void CancelSetup()
    {
        if (State.Busy) return;
        State.SuspendSetup();
        GoToPage(0);
    }

    internal Brush ThemeBrush(string key)
    {
        var theme = new Windows.UI.ViewManagement.AccessibilitySettings().HighContrast ? "HighContrast"
            : RootGrid.ActualTheme == ElementTheme.Light ? "Light" : "Default";
        var dictionary = (ResourceDictionary)Application.Current.Resources.ThemeDictionaries[theme];
        return (Brush)dictionary[key];
    }

    private void UpdateNavigation()
    {
        var buttons = new[] { HomeNav, EnvironmentNav, ModelsNav, LogsNav, SettingsNav };
        var activePage = selectedPage == 6 ? downloadsOriginPage : selectedPage;
        for (var i = 0; i < buttons.Length; i++)
        {
            var selected = int.Parse(buttons[i].Tag.ToString()!) == activePage;
            buttons[i].Background = selected ? ThemeBrush("StudioSurfaceBrush") : new SolidColorBrush(Colors.Transparent);
            buttons[i].Foreground = ThemeBrush(selected ? "StudioTextBrush" : "StudioSecondaryBrush");
            Microsoft.UI.Xaml.Automation.AutomationProperties.SetHelpText(buttons[i], selected ? "当前页面" : "");
        }
    }

    // --- Lifecycle ---

    private bool firstActivate = true;
    private async void OnActivated(object sender, WindowActivatedEventArgs args)
    {
        RefreshPresentationVisibility();
        if (!firstActivate) return;
        firstActivate = false;
        try
        {
            if (Program.UpdateContext is not null)
            {
                RootInteraction.IsEnabled = false;
                await State.CompleteSoftwareUpdateStartupAsync();
                RootInteraction.IsEnabled = true;
                // The coordinator controls service startup and preserves prior state.
                // Do not run normal auto-start again after either commit or recovery.
                if (reallyClose || State.SoftwareUpdateExitPending) return;
            }
            _ = State.InitializeSoftwareUpdatesAsync();
            updateTimer.Start();
            var offlineVolumes = await Task.Run(() => Anima.Launcher.Core.Inventory.UnavailableEnvironmentVolumes(State.Config.ComfyRoot, State.Config.RuntimeRoot));
            if (offlineVolumes.Length > 0)
            {
                var message = "环境所在磁盘 " + string.Join("、", offlineVolumes) + " 尚未就绪，请连接磁盘后重试，或在环境页重新选择位置。";
                ConfigurationNotice.Message = string.Join(Environment.NewLine, new[] { State.ConfigurationNotice, message }.Where(value => value.Length > 0));
                ConfigurationNotice.IsOpen = true;
            }
            var info = await State.DetectSystem();
            State.SystemInfoText = info;
            State.Reloaded();
            await State.RefreshSetupCompletionAsync();
            if (Program.UpdateContext is not null) return;
            if (!State.SetupActive) State.OfferUpgradeIfNeeded();
            // Opening the launcher is read-only by default. Starting services is an
            // explicit primary action unless the user opted in to auto-start.
            if (!State.SetupActive && State.ConfigurationNotice.Length == 0 && State.Config.SetupComplete
                && State.Config.StartOnLaunch && !State.Config.InstallPending && !State.FreshInstallRequested && !forceShow)
                await State.Run(async ct =>
                {
                    await State.StartServicesAsync(ct);
                });
        }
        catch (Exception ex)
        {
            State.AppendLog(ex.ToString());
            statusBrushKey = "StudioDangerBrush";
            StatusText.Foreground = ThemeBrush(statusBrushKey);
            StatusText.Text = ex.Message;
        }
    }

    private void OnSoftwareUpdateExit() => DispatcherQueue.TryEnqueue(State.RequestSoftwareUpdateExit);

    private void OnClosing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (reallyClose) return;
        if (tray is null)
        {
            args.Cancel = true;
            Exit(false);
            return;
        }
        args.Cancel = true;
        try { AppWindow.Hide(); } catch { }
        RefreshPresentationVisibility();
        if (minimizeNotified) return;
        minimizeNotified = true;
        try { tray?.ShowNotification("Comfy Image Atelier", "已最小化到托盘，任务继续运行。"); } catch { }
    }

    public void ShowWindow()
    {
        if (reallyClose) return;
        try { AppWindow.Show(); } catch { }
        try { AppWindow.MoveInZOrderAtTop(); } catch { }
        try { Activate(); } catch { }
        RefreshPresentationVisibility();
    }

    private void RefreshPresentationVisibility()
    {
        State.SetPresentationVisible(AppWindow.IsVisible && !IsIconic(Win32Interop.GetWindowFromWindowId(AppWindow.Id)));
    }

    private async void Exit(bool stop)
    {
        if (reallyClose || exiting) return;
        exiting = true;
        try { State.FlushSetupDraft(); } catch (Exception ex) { Program.Log("保存向导草稿失败：" + ex.Message); }
        StatusText.Text = "正在保存下载检查点并退出…";
        try
        {
            downloadShutdown ??= State.PauseDownloadsAndExitAsync();
            if (offerForceExit && !downloadShutdown.IsCompletedSuccessfully && Content?.XamlRoot is { } root
                && await Dialogs.Confirm(root, "退出检查点尚未保存", "立即退出将保留上次写入的检查点，重开后需重新核对未完成的任务。", "立即退出", "继续尝试"))
            {
                if (stop) State.Services.StopOwned();
                tray?.Dispose();
                Environment.Exit(0);
                return;
            }
            await downloadShutdown.WaitAsync(TimeSpan.FromSeconds(20));
        }
        catch (TimeoutException) when (downloadShutdown is { IsCompleted: false })
        {
            offerForceExit = true;
            exiting = false;
            StatusText.Text = "任务仍在停止。请再次选择托盘的退出操作，选择立即退出或继续等待。";
            ShowWindow();
            return;
        }
        catch (Exception ex)
        {
            if (downloadShutdown?.IsCompleted == true) downloadShutdown = null;
            offerForceExit = true;
            exiting = false;
            Program.Log("保存下载状态失败：" + ex.Message);
            StatusText.Text = "保存退出检查点失败。可从托盘重试退出。";
            ShowWindow();
            return;
        }
        reallyClose = true;
        try
        {
            updateTimer.Stop();
            Program.UpdateExitRequested -= OnSoftwareUpdateExit;
            if (stop) State.Services.StopOwned();
            try { tray?.Dispose(); } catch { }
            tray = null;
            State.Dispose();
            Close();
        }
        catch (Exception ex)
        {
            Program.Log("退出清理失败：" + ex);
            // The user asked to quit; never leave a silent process behind.
            try { Environment.Exit(0); } catch { }
        }
    }

    // --- Theme ---

    internal void ApplyTheme(string? overrideTheme = null)
    {
        if (Content is not FrameworkElement element) return;
        element.RequestedTheme = (overrideTheme ?? State.PendingSettingsFields?.Theme ?? State.Config.Theme) switch
        {
            "dark" => ElementTheme.Dark,
            "light" => ElementTheme.Light,
            _ => ElementTheme.Default,
        };
        RefreshThemeChrome();
    }

    private void RefreshThemeChrome()
    {
        AppWindow.TitleBar.ButtonBackgroundColor = Colors.Transparent;
        AppWindow.TitleBar.ButtonInactiveBackgroundColor = Colors.Transparent;
        AppWindow.TitleBar.ButtonForegroundColor = RootGrid.ActualTheme == ElementTheme.Dark ? Colors.White : Colors.Black;
        StatusText.Foreground = ThemeBrush(statusBrushKey);
        UpdateNavigation();
    }

    // --- Tray ---

    private void CreateTray()
    {
        try
        {
            var menu = new MenuFlyout();
            void Item(string text, Action action)
            {
                // ContextMenuMode defaults to PopupMenu: the items are cloned into a
                // native Win32 menu that only executes Command — the Click event is
                // never forwarded, so items must use Command rather than Click.
                var item = new MenuFlyoutItem { Text = text };
                item.Command = new RelayCommand(action);
                menu.Items.Add(item);
            }
            Item("打开工作台", () => Program.Open(State.Config.WebUrl));
            Item("打开 ComfyUI", () => Program.Open(State.Config.ComfyUrl));
            Item("启动服务", () => { if (!State.Busy) { ReadPagesIntoConfig(); _ = State.Run(State.StartServicesAsync); } });
            Item("停止本程序服务", () => _ = State.StopServicesAsync());
            Item("重新检查模型和节点", () => { if (!State.Busy) { ShowWindow(); ReadPagesIntoConfig(); GoToPage(2); _ = State.Run(ct => State.Scan(ct)); } });
            Item("打开环境 / 安装页面", () => { ShowWindow(); GoToPage(1); });
            Item("设置", () => { ShowWindow(); GoToPage(4); });
            Item("打开日志目录", State.OpenLogDirectories);
            menu.Items.Add(new MenuFlyoutSeparator());
            Item("退出（保留服务）", () => Exit(false));
            Item("停止服务并退出", () => Exit(true));

            tray = new TaskbarIcon
            {
                ToolTipText = "Comfy Image Atelier",
                ContextFlyout = menu,
                LeftClickCommand = new RelayCommand(ShowWindow),
            };
            // Environment.ProcessPath points to dotnet.exe under `dotnet run`; prefer the app file next to the exe.
            var iconPath = Environment.ProcessPath!;
            var sibling = Path.Combine(AppContext.BaseDirectory, Path.GetFileNameWithoutExtension(iconPath) + ".exe");
            if (Path.GetFileName(iconPath).Equals("dotnet.exe", StringComparison.OrdinalIgnoreCase))
                iconPath = Directory.GetFiles(AppContext.BaseDirectory, "*.exe").FirstOrDefault() ?? iconPath;
            else if (File.Exists(sibling)) iconPath = sibling;
            try { tray.Icon = Icon.ExtractAssociatedIcon(iconPath) ?? SystemIcons.Application; } catch { }
            // The default ForceCreate(true) puts the whole process into Windows
            // Efficiency Mode, which throttles the installs/downloads this app runs.
            tray.ForceCreate(enablesEfficiencyMode: false);
        }
        catch (Exception ex)
        {
            Program.Log("托盘图标创建失败：" + ex.Message);
            try { tray?.Dispose(); } catch { }
            tray = null;
        }
    }

    /// <summary>Surface the window when a second instance signals the named event.</summary>
    private void StartShowSignalListener()
    {
        var signal = Program.ShowSignal;
        if (signal is null) return;
        new Thread(() =>
        {
            try
            {
                while (signal.WaitOne())
                {
                    if (reallyClose) return;
                    DispatcherQueue.TryEnqueue(() => { if (!reallyClose) ShowWindow(); });
                }
            }
            catch (ObjectDisposedException) { }
            catch (AbandonedMutexException) { }
        })
        { IsBackground = true, Name = "ShowSignal" }.Start();
    }

    // --- Footer commands ---

    private async void Retry_Click(object sender, RoutedEventArgs e) => await State.ResumeTaskAsync();

    private async void Stop_Click(object sender, RoutedEventArgs e) => await State.StopServicesAsync();

    private void Pause_Click(object sender, RoutedEventArgs e) => State.PauseTask();

    private void Cancel_Click(object sender, RoutedEventArgs e) => State.CancelTaskAndDownloads();

    private void OpenWebUI_Click(object sender, RoutedEventArgs e) => Program.Open(State.Config.WebUrl);
    private void OpenComfy_Click(object sender, RoutedEventArgs e) => Program.Open(State.Config.ComfyUrl);

    private async void Rescan_Click(object sender, RoutedEventArgs e)
    {
        ShowWindow();
        if (State.Busy) return;
        ReadPagesIntoConfig();
        GoToPage(2);
        await State.Run(ct => State.Scan(ct));
    }

    private void GoEnvironment_Click(object sender, RoutedEventArgs e) => GoToPage(1);
    private void GoSettings_Click(object sender, RoutedEventArgs e) => GoToPage(4);
    private void OpenLogs_Click(object sender, RoutedEventArgs e) => State.OpenLogDirectories();
    private void ExitKeep_Click(object sender, RoutedEventArgs e) => Exit(false);
    private void ExitStop_Click(object sender, RoutedEventArgs e) => Exit(true);

    /// <summary>Push current page field values into config before running tasks.</summary>
    internal void SyncPagesIntoConfig() => ReadPagesIntoConfig();

    private void ReadPagesIntoConfig()
    {
        if (ContentFrame.Content is Pages.EnvironmentPage env) env.SyncConfig();
        if (ContentFrame.Content is Pages.SettingsPage settings) settings.SyncConfig();
    }
}
