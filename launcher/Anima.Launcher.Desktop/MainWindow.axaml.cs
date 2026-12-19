using Anima.Launcher.Infrastructure;
using CommunityToolkit.Mvvm.Input;
using System.Runtime.InteropServices;

namespace Anima.Launcher;

public sealed partial class MainWindow : Window
{
    internal DesktopSession State { get; }

    private readonly bool forceShow;
    private TrayIcon? tray;
    private volatile bool reallyClose;
    private bool exiting;
    private Task? downloadShutdown;
    private bool offerForceExit;
    private int selectedPage;
    private Button? selectedNav;
    private bool keyboardNavigation;
    internal bool AnimateNavigation => !keyboardNavigation && IsVisible && WindowState != WindowState.Minimized
        && MotionPreferences.AllowTransitions;
    private int downloadsOriginPage;
    private Pages.LauncherPage? downloadsOrigin;
    private Action? restoreScroll;
    private Pages.SetupPage? wizard;
    internal bool ReturningFromDownloads { get; private set; }
    internal string DownloadsReturnText => "返回" + (downloadsOriginPage switch
    {
        1 => "安装环境", 2 => "模型资源", 3 => "日志", 4 => "设置", 5 => "安装向导", _ => "概览",
    });
    private bool downloadCancelable;
    private bool taskInterruptRequested;
    private readonly DispatcherTimer updateTimer = new() { Interval = TimeSpan.FromHours(1) };

    public MainWindow() : this(App.ForceShow) { }

    internal MainWindow(bool forceShow, bool startDesktopIntegration = true)
    {
        App.Shell = this;
        this.forceShow = forceShow;
        InitializeComponent();
        Title = "Comfy Image Atelier · 安装与启动";
        Icon = new WindowIcon(Path.Combine(AppContext.BaseDirectory, "app.ico"));
        if (Screens.Primary is { } screen)
        {
            var area = screen.WorkingArea.Size.ToSize(screen.Scaling);
            MinWidth = Math.Min(MinWidth, area.Width - 16);
            MinHeight = Math.Min(MinHeight, area.Height - 48);
            Width = Math.Min(Width, area.Width - 32);
            Height = Math.Min(Height, area.Height - 64);
        }
        State = new DesktopSession(this)
        {
            ForceShow = forceShow,
            HideWindow = () => { if (tray is not null) Hide(); RefreshPresentationVisibility(); },
        };
        ConfigurationNotice.Message = State.ConfigurationNotice;
        ConfigurationNotice.IsOpen = State.ConfigurationNotice.Length > 0;
        WireState();
        State.SoftwareUpdateExitRequested += () => DispatcherQueue.TryEnqueue(() => Exit(false));
        Program.UpdateExitRequested += OnSoftwareUpdateExit;
        updateTimer.Tick += async (_, _) => await State.CheckSoftwareUpdatesAsync(false);

        AddHandler(KeyDownEvent, (_, _) => keyboardNavigation = true, RoutingStrategies.Tunnel, true);
        AddHandler(PointerPressedEvent, (_, _) => keyboardNavigation = false, RoutingStrategies.Tunnel, true);
        foreach (var button in new[] { HomeNav, EnvironmentNav, ModelsNav, LogsNav, SettingsNav })
            button.PropertyChanged += (_, change) =>
            {
                if (change.Property == BoundsProperty && button == selectedNav)
                    NavIndicator.Place(button.Bounds, NavIndicator.IsAnimating(NavigationIndicator.SegmentProperty));
            };
        GoToPage(State.SetupActive ? 5 : 0);
        ActualThemeVariantChanged += (_, _) => RefreshThemeChrome();
        RootGrid.SizeChanged += (_, e) => BrandCopy.IsVisible = e.NewSize.Width >= 720;
        if (startDesktopIntegration)
        {
            var minimumClientHeight = MinHeight;
            void UpdateFrame(object? sender, EventArgs args)
            {
                // Win32 still adds its caption and top resize frame to the minimum
                // track height when the client area already includes both.
                if (!ExtendClientAreaToDecorationsHint || !OperatingSystem.IsWindowsVersionAtLeast(10, 0, 14393)) return;
                const int caption = 4, sizeFrame = 33, paddedBorder = 92;
                var dpi = (uint)Math.Round(96 * RenderScaling);
                var top = GetSystemMetricsForDpi(caption, dpi) + GetSystemMetricsForDpi(sizeFrame, dpi)
                    + GetSystemMetricsForDpi(paddedBorder, dpi);
                MinHeight = minimumClientHeight - top / RenderScaling;
            }
            Opened += UpdateFrame;
            ScalingChanged += UpdateFrame;
            Activated += (_, _) => (Avalonia.Application.Current as App)?.RefreshMaterials();
            CreateTray();
            StartShowSignalListener();
            Closing += OnClosing;
            Opened += (_, _) => { Program.Log("原生窗口就绪"); OnActivated(); };
            State.ScheduleCacheMaintenance();
        }
        PropertyChanged += (_, e) =>
        {
            if (e.Property == WindowStateProperty || e.Property == IsVisibleProperty) RefreshPresentationVisibility();
        };
        ApplyTheme();
    }

    [DllImport("user32.dll")]
    private static extern int GetSystemMetricsForDpi(int index, uint dpi);

    private void WireState()
    {
        State.StatusChanged += (text, tone) => DispatcherQueue.TryEnqueue(() => StatusText.SetStatusMessage(text, tone));
        State.ProgressChanged += value => DispatcherQueue.TryEnqueue(() =>
        {
            UpdateProgressMotion();
            TaskProgress.IsIndeterminate = value < 0 && State.Busy && !taskInterruptRequested;
            if (value >= 0) TaskProgress.Value = value;
        });
        State.DownloadsChanged += UpdateProgressMotion;
        State.BusyChanged += busy => DispatcherQueue.TryEnqueue(() =>
        {
            taskInterruptRequested = false;
            UpdateProgressMotion();
            if (busy) { TaskProgress.Value = 0; TaskProgress.IsIndeterminate = true; }
            else { TaskProgress.IsIndeterminate = false; downloadCancelable = false; }
            UpdateTaskState();
        });
        State.DownloadCancelable += on => DispatcherQueue.TryEnqueue(() => { downloadCancelable = on; UpdateTaskState(); });
        State.TaskStateChanged += () => DispatcherQueue.TryEnqueue(UpdateTaskState);
        State.TaskProgressChanged += text => DispatcherQueue.TryEnqueue(() =>
        {
            ProgressDetail.Text = text;
            ProgressDetail.IsVisible = string.IsNullOrWhiteSpace(text) ? false : true;
        });
        State.Scanned += scan => DispatcherQueue.TryEnqueue(() => State.RebuildRows(scan));
        State.NavigateRequested += index => DispatcherQueue.TryEnqueue(() => GoToPage(index));
        State.TaskFailed += ex => DispatcherQueue.TryEnqueue(async () =>
        {
            State.AppendLog(ex.Message);
            StatusText.SetStatusMessage(ex.Message, MessageTone.Error);
            ShowWindow();
            if (!State.SetupActive) await Dialogs.Error(this, ex.Message);
        });
        State.FieldsReloaded += () => DispatcherQueue.TryEnqueue(() => ApplyTheme());
        State.SetupChanged += () => DispatcherQueue.TryEnqueue(UpdateSetupChrome);
    }

    // --- Navigation ---

    private void UpdateProgressMotion()
    {
        // Standalone model transfers can publish progress outside a foreground task.
        var running = State.Busy ? !taskInterruptRequested :
            State.BatchProgress is not null && State.Rows.Any(r => r.Download?.Status == Core.DownloadTaskStatus.Running);
        ProgressMotion.SetRunning(TaskProgress, running);
    }

    private void UpdateTaskState()
    {
        PauseButton.IsVisible = State.Busy;
        CancelButton.IsVisible = State.Busy && downloadCancelable;
        RetryButton.IsVisible = !State.Busy && State.CanRetry;
    }

    private void Nav_Click(object? sender, RoutedEventArgs e)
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
        if (ContentFrame.Content?.GetType() != page)
        {
            var target = selectedPage switch
            {
                1 => new Pages.EnvironmentPage(),
                2 => new Pages.ModelsPage(),
                3 => new Pages.LogsPage(),
                4 => new Pages.SettingsPage(),
                5 => wizard ??= new Pages.SetupPage(),
                _ => (Pages.LauncherPage)new Pages.ServicesPage(),
            };
            Navigate(target);
        }
        if (!State.SetupActive) wizard = null;
        UpdateNavigation();
        UpdateSetupChrome();
    }

    private void Navigate(Pages.LauncherPage next, object? argument = null)
    {
        var previous = ContentFrame.Content as Pages.LauncherPage;
        var interrupted = previous?.IsAnimating(OpacityProperty) == true ||
            NavIndicator.IsAnimating(NavigationIndicator.SegmentProperty);
        if (previous is not null)
        {
            MotionPreferences.Finish(previous);
            previous.Leave(next.GetType());
        }
        ContentFrame.Content = next;
        next.Enter(argument);
        if (previous is not null && AnimateNavigation && !interrupted) MotionPreferences.Enter(next);
    }

    internal void OpenDownloads() => OpenDownloads(selectedPage == 6 ? downloadsOriginPage : selectedPage);
    internal void OpenDownloads(int originPage, string? ownerId = null, string? modelId = null)
    {
        if (ContentFrame.Content is Pages.DownloadsPage downloads)
        {
            downloads.ShowTarget(new(ownerId, modelId));
            return;
        }
        downloadsOriginPage = State.SetupActive ? 5 : Math.Clamp(originPage, 0, 5);
        downloadsOrigin = ContentFrame.Content as Pages.LauncherPage;
        restoreScroll = downloadsOrigin?.CaptureDownloadsScroll();
        selectedPage = 6;
        Navigate(new Pages.DownloadsPage(), new Pages.DownloadsTarget(ownerId, modelId));
        UpdateNavigation();
        UpdateSetupChrome();
    }

    internal void ReturnFromDownloads()
    {
        selectedPage = State.SetupActive ? 5 : downloadsOriginPage;
        ReturningFromDownloads = true;
        try
        {
            if (downloadsOrigin is not null && selectedPage == downloadsOriginPage)
            {
                Navigate(downloadsOrigin);
                restoreScroll?.Invoke();
            }
            else GoToPage(selectedPage);
        }
        finally
        {
            ReturningFromDownloads = false;
            ReleaseDownloadsOrigin();
        }
        UpdateNavigation();
        UpdateSetupChrome();
    }

    private void ReleaseDownloadsOrigin()
    {
        downloadsOrigin = null;
        restoreScroll = null;
    }

    private void Downloads_Click(object? sender, RoutedEventArgs e) => OpenDownloads();

    private void UpdateSetupChrome()
    {
        NormalNavigation.IsVisible = !State.SetupActive;
        SetupReturnButton.IsVisible = State.SetupActive && selectedPage != 5;
        TaskFooter.IsVisible = !State.SetupActive;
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
    private void SetupReturn_Click(object? sender, RoutedEventArgs e)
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

    internal IBrush ThemeBrush(string key) =>
        this.TryFindResource(key, ActualThemeVariant, out var resource) && resource is IBrush brush
            ? brush : Brushes.Gray;

    private void UpdateNavigation()
    {
        var buttons = new[] { HomeNav, EnvironmentNav, ModelsNav, LogsNav, SettingsNav };
        var activePage = selectedPage == 6 ? downloadsOriginPage : selectedPage;
        var previous = selectedNav;
        selectedNav = State.SetupActive || activePage >= buttons.Length ? null : buttons[activePage];
        for (var i = 0; i < buttons.Length; i++)
        {
            var selected = i == activePage;
            buttons[i].Classes.Set("selected", selected);
            AutomationProperties.SetHelpText(buttons[i], selected ? "当前页面" : "");
        }
        if (previous != selectedNav || !AnimateNavigation)
            NavIndicator.Place(selectedNav?.Bounds ?? default, previous is not null && AnimateNavigation);
    }

    // --- Lifecycle ---

    private bool firstActivate = true;
    private async void OnActivated()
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
            var catalog = App.Services.GetRequiredService<LauncherCatalog>();
            try
            {
                var last = (await catalog.GetRecentTasksAsync(1)).FirstOrDefault();
                if (last?.State == "interrupted")
                {
                    const string message = "上次退出时有操作未完成。可在下载或安装环境页核对后继续。";
                    State.AppendLog(message);
                    State.SetStatus(message);
                }
            }
            catch (Exception ex) { Program.Log("无法读取任务记录：" + ex.Message); }
            _ = State.InitializeSoftwareUpdatesAsync();
            updateTimer.Start();
            var offlineVolumes = await Task.Run(() => Anima.Launcher.Core.Inventory.UnavailableEnvironmentVolumes(State.Config.ComfyRoot, State.Config.RuntimeRoot));
            if (offlineVolumes.Length > 0)
            {
                var message = "环境所在磁盘 " + string.Join("、", offlineVolumes) + " 尚未就绪，请连接磁盘后重试，或在环境页重新选择位置。";
                ConfigurationNotice.Message = string.Join(Environment.NewLine, new[] { State.ConfigurationNotice, message }.Where(value => value.Length > 0));
                ConfigurationNotice.IsOpen = true;
            }
            const string key = "system.summary.v2";
            try
            {
                var previous = await catalog.GetCheckAsync<string>(key, TimeSpan.FromHours(6));
                if (previous is not null) { State.SystemInfoText = "上次检查 · 正在刷新\n" + previous; State.Reloaded(); }
            }
            catch (Exception ex) { Program.Log("读取检测缓存失败：" + ex.Message); }
            var info = await State.DetectSystem();
            try { await catalog.SaveCheckAsync(key, info); }
            catch (Exception ex) { Program.Log("保存检测缓存失败：" + ex.Message); }
            State.SystemInfoText = info;
            State.Reloaded();
            await State.RefreshSetupCompletionAsync();
            if (Program.UpdateContext is not null) return;
            if (!State.SetupActive) State.OfferUpgradeIfNeeded();
            // Opening the launcher is read-only by default. Starting services is an
            // explicit primary action unless the user opted in to auto-start.
            if (!State.SetupActive && State.Config.SetupComplete && State.Config.StartOnLaunch && !State.Config.InstallPending && !State.FreshInstallRequested && !forceShow)
                await State.Run(async ct =>
                {
                    await State.StartServicesAsync(ct);
                });
        }
        catch (Exception ex)
        {
            State.AppendLog(ex.ToString());
            StatusText.SetStatusMessage(ex.Message, MessageTone.Error);
        }
    }

    private void OnSoftwareUpdateExit() => DispatcherQueue.TryEnqueue(State.RequestSoftwareUpdateExit);

    private void OnClosing(object? sender, WindowClosingEventArgs args)
    {
        if (reallyClose) return;
        args.Cancel = true;
        if (tray is null) { Dispatcher.UIThread.Post(() => Exit(false)); return; }
        Hide();
        RefreshPresentationVisibility();
    }

    public void ShowWindow()
    {
        if (reallyClose) return;
        if (!IsVisible) Show();
        if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
        Activate();
        RefreshPresentationVisibility();
    }

    private void RefreshPresentationVisibility()
    {
        var visible = IsVisible && WindowState != WindowState.Minimized;
        State.SetPresentationVisible(visible);
        if (!visible)
        {
            if (ContentFrame.Content is Pages.LauncherPage page) MotionPreferences.Finish(page);
            NavIndicator.Place(selectedNav?.Bounds ?? default, false);
        }
        foreach (var bar in this.GetVisualDescendants().OfType<ProgressBar>().ToArray())
            ProgressMotion.Synchronize(bar);
    }

    private async void Exit(bool stop)
    {
        if (reallyClose || exiting) return;
        exiting = true;
        if (stop)
        {
            try
            {
                if (State.Busy) throw new InvalidOperationException("启动器仍在处理任务。请等待任务结束后重试，或选择保留服务退出。");
                await State.Services.StopOwnedServicesWhenIdleAsync(State.Config.Clone(), CancellationToken.None);
            }
            catch (Exception ex)
            {
                exiting = false;
                Program.Log("服务尚未安全停止：" + ex.Message);
                StatusText.SetStatusMessage(ex.Message, MessageTone.Warning);
                ShowWindow();
                return;
            }
        }
        try { State.FlushSetupDraft(); } catch (Exception ex) { Program.Log("保存向导草稿失败：" + ex.Message); }
        StatusText.SetStatusMessage("正在保存下载检查点并退出…");
        try
        {
            downloadShutdown ??= State.PauseDownloadsAndExitAsync();
            if (offerForceExit && !downloadShutdown.IsCompleted
                && await Dialogs.Confirm(this, "仍有任务正在停止", "立即退出将保留上次写入的检查点，重开后需重新核对未完成的任务。", "立即退出", "继续等待", kind: DialogKind.Destructive))
            {
                tray?.Dispose();
                Environment.Exit(0);
                return;
            }
            await downloadShutdown.WaitAsync(TimeSpan.FromSeconds(20));
        }
        catch (TimeoutException)
        {
            offerForceExit = true;
            exiting = false;
            StatusText.SetStatusMessage("任务仍在停止。请再次选择托盘的退出操作，选择立即退出或继续等待。", MessageTone.Warning);
            ShowWindow();
            return;
        }
        catch (Exception ex) { exiting = false; Program.Log("保存下载状态失败：" + ex.Message); StatusText.SetStatusMessage(ex.Message, MessageTone.Error); return; }
        reallyClose = true;
        try
        {
            updateTimer.Stop();
            Program.UpdateExitRequested -= OnSoftwareUpdateExit;
            try { tray?.Dispose(); } catch { }
            tray = null;
            (ContentFrame.Content as Pages.LauncherPage)?.Leave(typeof(MainWindow));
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
        Avalonia.Application.Current!.RequestedThemeVariant = (overrideTheme ?? State.PendingSettingsFields?.Theme ?? State.Config.Theme) switch
        {
            "dark" => ThemeVariant.Dark, "light" => ThemeVariant.Light, _ => ThemeVariant.Default,
        };
        RefreshThemeChrome();
    }

    private void RefreshThemeChrome()
    {
        UpdateNavigation();
    }

    // --- Tray ---

    private void CreateTray()
    {
        try
        {
            var menu = new NativeMenu();
            void Item(string text, Action action)
            {
                var item = new NativeMenuItem(text) { Command = new RelayCommand(action) };
                menu.Items.Add(item);
            }
            Item("打开本机工作台", () => { if (!State.Busy) _ = State.OpenLocalWorkbenchAsync(); });
            Item("打开 ComfyUI", () => Program.Open(State.Config.ComfyUrl));
            Item("启动服务", () => { if (!State.Busy) { ReadPagesIntoConfig(); _ = State.RunInteractiveStartAsync(State.StartServicesAsync); } });
            Item("停止本程序服务", () => _ = State.StopServicesAsync());
            Item("重新检查模型和节点", () => { if (!State.Busy) { ShowWindow(); ReadPagesIntoConfig(); GoToPage(2); _ = State.Run(ct => State.Scan(ct)); } });
            Item("打开环境 / 安装页面", () => { ShowWindow(); GoToPage(1); });
            Item("设置", () => { ShowWindow(); GoToPage(4); });
            Item("打开日志目录", State.OpenLogDirectories);
            menu.Items.Add(new NativeMenuItemSeparator());
            Item("退出（保留服务）", () => Exit(false));
            Item("停止服务并退出", () => Exit(true));

            tray = new TrayIcon { Icon = Icon, ToolTipText = "Comfy Image Atelier", Menu = menu, IsVisible = true };
            tray.Clicked += (_, _) => ShowWindow();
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

    private async void Retry_Click(object? sender, RoutedEventArgs e) => await State.ResumeTaskAsync();

    private async void Stop_Click(object? sender, RoutedEventArgs e) => await State.StopServicesAsync();

    private void Pause_Click(object? sender, RoutedEventArgs e)
    {
        taskInterruptRequested = true;
        TaskProgress.IsIndeterminate = false;
        ProgressMotion.SetRunning(TaskProgress, false);
        State.PauseTask();
    }

    private void Cancel_Click(object? sender, RoutedEventArgs e)
    {
        taskInterruptRequested = true;
        TaskProgress.IsIndeterminate = false;
        ProgressMotion.SetRunning(TaskProgress, false);
        State.CancelTaskAndDownloads();
    }

    private async void OpenWebUI_Click(object? sender, RoutedEventArgs e)
    {
        if (!State.Busy) await State.OpenLocalWorkbenchAsync();
    }
    private void OpenComfy_Click(object? sender, RoutedEventArgs e) => Program.Open(State.Config.ComfyUrl);

    private async void Rescan_Click(object? sender, RoutedEventArgs e)
    {
        ShowWindow();
        if (State.Busy) return;
        ReadPagesIntoConfig();
        GoToPage(2);
        await State.Run(ct => State.Scan(ct));
    }

    private void GoEnvironment_Click(object? sender, RoutedEventArgs e) => GoToPage(1);
    private void GoSettings_Click(object? sender, RoutedEventArgs e) => GoToPage(4);
    private void OpenLogs_Click(object? sender, RoutedEventArgs e) => State.OpenLogDirectories();
    private void ExitKeep_Click(object? sender, RoutedEventArgs e) => Exit(false);
    private void ExitStop_Click(object? sender, RoutedEventArgs e) => Exit(true);

    /// <summary>Push current page field values into config before running tasks.</summary>
    internal void SyncPagesIntoConfig() => ReadPagesIntoConfig();

    private void ReadPagesIntoConfig()
    {
        if (ContentFrame.Content is Pages.EnvironmentPage env) env.SyncConfig();
        if (ContentFrame.Content is Pages.SettingsPage settings) settings.SyncConfig();
    }
}
