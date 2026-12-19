using Anima.Launcher.Core;
using Anima.Launcher.Pages;
using Anima.Launcher.ViewModels;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Automation.Peers;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Interactivity;
using Avalonia.Input;
using Avalonia.Media;
using Avalonia.Styling;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests(DesktopFixture desktop) : IClassFixture<DesktopFixture>
{
    private static T Find<T>(Control root, string name) where T : Control =>
        root.FindControl<T>(name) ?? throw new InvalidOperationException($"Missing control: {name}");

    private static T ById<T>(Control page, string id) where T : Control => page.GetVisualDescendants()
        .OfType<T>().Single(c => AutomationProperties.GetAutomationId(c) == id);

    private static T Page<T>(MainWindow shell) where T : LauncherPage =>
        Assert.IsType<T>(Find<ContentControl>(shell, "ContentFrame").Content);

    private static void Click(Button button) => button.RaiseEvent(new RoutedEventArgs(Button.ClickEvent));

    private static void InViewport(Control element, Window shell)
    {
        Assert.True(element.IsEffectivelyVisible, element.Name);
        var p = element.TranslatePoint(default, shell)!.Value;
        Assert.True(element.Bounds.Width > 0 && element.Bounds.Height > 0, element.Name);
        Assert.InRange(p.X, -1, shell.Bounds.Width - element.Bounds.Width + 1);
        Assert.InRange(p.Y, -1, shell.Bounds.Height - element.Bounds.Height + 1);
    }

    private static async Task RenderPage<T>(MainWindow shell, bool capture = true) where T : LauncherPage
    {
        await LayoutAsync(shell);
        var page = Page<T>(shell);
        var output = capture ? LayoutSnapshot.OutputDirectory : null;
        var indicator = Find<NavigationIndicator>(shell, "NavIndicator");
        // An interrupted navigation can skip the page transition while the selected tab is still moving.
        if (output is not null || page.Transitions is not null || indicator.IsAnimating(NavigationIndicator.SegmentProperty))
        {
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return page.Opacity == 1 && page.RenderTransform?.Value.IsIdentity != false
                    && !indicator.IsAnimating(NavigationIndicator.SegmentProperty);
            });
            await LayoutAsync(shell);
        }
        InViewport(page, shell);
        using var frame = shell.CaptureRenderedFrame();
        Assert.NotNull(frame);
        if (output is not null) LayoutSnapshot.Save(output, shell, page, frame);
        Assert.InRange(frame.PixelSize.Width, shell.Bounds.Width * shell.RenderScaling - 1, shell.Bounds.Width * shell.RenderScaling + 1);
        foreach (var control in page.GetVisualDescendants().OfType<Button>().Where(b => b.IsEffectivelyVisible && b.Bounds.Width > 0))
        {
            var x = control.TranslatePoint(default, shell)!.Value.X;
            Assert.True(x >= -1 && x + control.Bounds.Width <= shell.Bounds.Width + 1,
                $"{typeof(T).Name} {control.Name} {control.Content} was clipped at {x}, width {control.Bounds.Width} in {shell.Bounds.Width}.");
        }
    }

    private static async Task PointerClickAsync(Window shell, Button button)
    {
        await LayoutAsync(shell);
        using var frame = shell.CaptureRenderedFrame();
        InViewport(button, shell);
        Assert.True(button.IsEffectivelyEnabled, button.Name);
        var center = button.TranslatePoint(new Point(button.Bounds.Width / 2, button.Bounds.Height / 2), shell)!.Value;
        Assert.True(shell.InputHitTest(center) is Visual hit && (hit == button || hit.GetVisualAncestors().Contains(button)), button.Name);
        shell.MouseMove(center);
        shell.MouseDown(center, MouseButton.Left);
        shell.MouseUp(center, MouseButton.Left);
        await LayoutAsync(shell);
    }

    private static async Task WaitForUiAsync(Window window, Func<bool> ready)
    {
        var start = Environment.TickCount64;
        while (!ready() && Environment.TickCount64 - start < 4_000)
        {
            await Task.Delay(25, TestContext.Current.CancellationToken);
            await LayoutAsync(window);
        }
        Assert.True(ready(), "UI did not reflect the latest state within four seconds.");
    }

    private static void AssertPeer(Control element, string id, string name)
    {
        var peer = ControlAutomationPeer.CreatePeerForElement(element);
        Assert.NotNull(peer);
        Assert.Equal(id, peer.GetAutomationId());
        Assert.Equal(name, peer.GetName());
    }

    [Fact]
    public Task WelcomeAllowsLegacyInstallReviewWithoutPromisingCuda13() =>
        desktop.RunAsync(async shell =>
        {
            var choice = ById<Button>(Page<SetupPage>(shell), "InstallChoice");
            shell.State.UpdateSetupSystem("NVIDIA test, 8.9, 570.64");
            await WaitForUiAsync(shell, () => !choice.IsEffectivelyEnabled);
            shell.State.UpdateSetupSystem("NVIDIA test, 7.0, 580.10");
            Assert.Contains("仅可续装", shell.State.SetupSystemSummary);
            shell.State.UpdateSetupSystem("NVIDIA test, 8.9, 580.00");
            Assert.DoesNotContain("仅可续装", shell.State.SetupSystemSummary);
            shell.State.UpdateSetupSystem("NVIDIA test, 8.9, 570.65");
            Assert.Contains("仅可续装", shell.State.SetupSystemSummary);
            await WaitForUiAsync(shell, () => choice.IsEffectivelyEnabled);
            await PointerClickAsync(shell, choice);
            Assert.Equal(SetupStep.Location, shell.State.Setup.Step);
            Assert.True(shell.State.Setup.Fresh);
        });

    [Theory]
    [InlineData("InstallChoice", true)]
    [InlineData("ImportChoice", false)]
    public Task WelcomeCardKeepsLocationDraftThroughBackAndLogNavigation(string id, bool fresh) =>
        desktop.RunAsync(async shell =>
        {
            var wizard = Page<SetupPage>(shell);
            var choice = ById<Button>(wizard, id);
            AssertPeer(choice, id, fresh ? "第一次使用" : "已有 ComfyUI 或秋叶整合包");
            shell.State.UpdateSetupSystem("NVIDIA test device, " + InstallationPlanner.MinimumNvidiaDriver);
            await WaitForUiAsync(shell, () => ById<Button>(wizard, "InstallChoice").IsEffectivelyEnabled);
            await PointerClickAsync(shell, choice);
            Assert.Equal(SetupStep.Location, shell.State.Setup.Step);
            var location = Find<StackPanel>(wizard, "LocationPanel");
            await WaitForUiAsync(shell, () => location.IsEffectivelyVisible && location.IsLoaded);
            Assert.Equal(SetupStep.Location, shell.State.Setup.Step);
            Assert.Equal(fresh, shell.State.Setup.Fresh);
            Assert.False(choice.IsLoaded);
            var input = ById<TextBox>(wizard, "SetupRoot");
            var path = Path.Combine(Program.StateDir, fresh ? "新环境 测试" : "现有环境 测试");
            Assert.True(input.Focus());
            input.SelectAll();
            shell.KeyTextInput(path);
            await WaitForUiAsync(shell, () => (fresh ? shell.State.Setup.Draft.InstallRoot : shell.State.Setup.Draft.ComfyRoot) == path);
            if (!fresh)
            {
                Assert.True(ById<RadioButton>(wizard, "SetupConnectOnly").IsChecked);
                Assert.False(ById<RadioButton>(wizard, "SetupAllowLaunch").IsChecked);
                Assert.False(ById<RadioButton>(wizard, "SetupAllowRepair").IsChecked);
            }
            await PointerClickAsync(shell, ById<Button>(wizard, "SetupBack"));
            Assert.Equal(SetupStep.Welcome, shell.State.Setup.Step);
            await WaitForUiAsync(shell, () => choice.IsLoaded && choice.IsEffectivelyVisible);
            Assert.Equal(SetupStep.Welcome, shell.State.Setup.Step);
            await PointerClickAsync(shell, choice);
            Assert.Equal(SetupStep.Location, shell.State.Setup.Step);
            await WaitForUiAsync(shell, () => location.IsLoaded && location.IsEffectivelyVisible);
            Assert.Equal(path, ById<TextBox>(wizard, "SetupRoot").Text);
            await PointerClickAsync(shell, ById<Button>(wizard, "SetupLogs"));
            _ = Page<LogsPage>(shell);
            await PointerClickAsync(shell, Find<Button>(shell, "SetupReturnButton"));
            Assert.Same(wizard, Page<SetupPage>(shell));
            Assert.Equal(SetupStep.Location, shell.State.Setup.Step);
            Assert.Equal(path, ById<TextBox>(wizard, "SetupRoot").Text);
            var persisted = JsonFile.Read<SetupRecord>(Path.Combine(Program.StateDir, "onboarding.json"));
            Assert.Equal(path, fresh ? persisted.Draft.InstallRoot : persisted.Draft.ComfyRoot);
        });

    [Fact]
    public Task AutomationIdentifiesEachServiceAndSensitiveConfirmationDefaultsToCancel() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            await LayoutAsync(shell);
            var page = Page<ServicesPage>(shell);
            foreach (var (prefix, label) in new[] { ("Comfy", "ComfyUI"), ("Studio", "Studio 工作台") })
            {
                foreach (var (action, text) in new[] { ("Open", "打开"), ("Start", "启动"), ("Stop", "停止") })
                {
                    var id = prefix + action;
                    var button = ById<Button>(page, id);
                    AssertPeer(button, id, $"{text} {label}");
                    Assert.False(button.IsEffectivelyEnabled);
                }
            }
            var settings = Find<Button>(shell, "SettingsNav");
            AssertPeer(settings, "SettingsNav", "设置");
            await PointerClickAsync(shell, settings);
            AssertPeer(ById<TextBox>(Page<SettingsPage>(shell), "SettingsSearch"), "SettingsSearch", "搜索设置");
            var operation = Dialogs.ConfirmCancel(shell, "启动授权", "核对启动命令", "仅授权启动");
            await LayoutAsync(shell);
            var dialog = Assert.Single(shell.OwnedWindows);
            var buttons = dialog.GetVisualDescendants().OfType<Button>().Where(b => b.IsEffectivelyVisible).ToArray();
            var cancel = Assert.Single(buttons, b => b.IsDefault);
            Assert.True(cancel.IsCancel);
            Assert.Equal("取消", cancel.Content);
            Assert.False(Assert.Single(buttons, b => b.Content as string == "仅授权启动").IsDefault);
            dialog.KeyPressQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            await WaitForUiAsync(shell, () => operation.IsCompleted);
            Assert.False(await operation);
        });

    [Theory]
    [InlineData(1160, 820, 1.00, "light")]
    [InlineData(1160, 820, 1.00, "dark")]
    [InlineData(860, 660, 1.25, "dark")]
    [InlineData(640, 480, 1.50, "light")]
    [InlineData(640, 480, 2.00, "dark")]
    public Task AllPagesFitAndNavigationKeepsWizard(int width, int height, double scale, string theme) =>
        desktop.RunAsync(async shell =>
        {
            Assert.Equal(width, shell.Bounds.Width);
            Assert.Equal(height, shell.Bounds.Height);
            Assert.Equal(scale, shell.RenderScaling);
            Assert.Equal(theme == "light" ? ThemeVariant.Light : ThemeVariant.Dark, shell.ActualThemeVariant);
            var accent = Assert.IsAssignableFrom<ISolidColorBrush>(shell.ThemeBrush("StudioAccentBrush"));
            Assert.True(shell.TryFindResource("SystemAccentColor", shell.ActualThemeVariant, out var color));
            Assert.Equal(accent.Color, Assert.IsType<Color>(color));
            var wizard = Page<SetupPage>(shell);
            Assert.False(Find<Border>(shell, "NormalNavigation").IsVisible);
            Assert.False(Find<Border>(shell, "TaskFooter").IsVisible);
            await RenderPage<SetupPage>(shell);
            foreach (var step in new[] { "Welcome", "Location", "Review", "Installing", "Assistant", "Complete" })
                InViewport(Find<TextBlock>(wizard, "Step" + step), shell);
            InViewport(Find<Button>(wizard, "PrimaryButton"), shell);
            shell.ShowSetupLogs();
            await RenderPage<LogsPage>(shell, capture: false);
            Click(Find<Button>(shell, "SetupReturnButton"));
            Assert.Same(wizard, Page<SetupPage>(shell));
            shell.OpenDownloads();
            await RenderPage<DownloadsPage>(shell);
            Assert.False(ById<Button>(Page<DownloadsPage>(shell), "DownloadsReturn").IsEffectivelyVisible);
            Click(Find<Button>(shell, "SetupReturnButton"));
            Assert.Same(wizard, Page<SetupPage>(shell));
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell);
            InViewport(Find<Border>(shell, "NormalNavigation"), shell);
            InViewport(Find<Border>(shell, "TaskFooter"), shell);
            var home = Page<ServicesPage>(shell);
            var grid = Find<Grid>(home, "ServicesGrid");
            Assert.Equal(grid.Bounds.Width < 880 ? 1 : 0, Grid.GetRow(Find<ServiceCard>(home, "StudioCard")));
            foreach (var name in new[] { "HomeNav", "EnvironmentNav", "ModelsNav", "LogsNav", "SettingsNav" })
                InViewport(Find<Button>(shell, name), shell);
            Click(Find<Button>(shell, "ModelsNav"));
            await RenderPage<ModelsPage>(shell);
            Click(Find<Button>(shell, "LogsNav"));
            await RenderPage<LogsPage>(shell);
            Assert.True(Find<TextBox>(Page<LogsPage>(shell), "LogBox").Bounds.Height >= 96);
            Click(Find<Button>(shell, "SettingsNav"));
            await RenderPage<SettingsPage>(shell);
            var search = ById<TextBox>(Page<SettingsPage>(shell), "SettingsSearch");
            Assert.True(search.Focus());
            await LayoutAsync(shell);
            var border = search.GetVisualDescendants().OfType<Border>().Single(b => b.Name == "PART_BorderElement");
            Assert.Equal(accent.Color, Assert.IsAssignableFrom<ISolidColorBrush>(border.BorderBrush).Color);
            var placeholder = search.GetVisualDescendants().OfType<TextBlock>().Single(t => t.Name == "PART_Placeholder");
            Assert.Equal(1, placeholder.Opacity);
            ExternalEnvironment(shell.State.Config);
            Click(Find<Button>(shell, "EnvironmentNav"));
            await RenderPage<EnvironmentPage>(shell);
        }, width, height, scale, theme);

    [Fact]
    public Task DownloadUpdatesKeepSelectionAndHideUnavailableFileActions() =>
        desktop.RunAsync(async shell =>
        {
            shell.OpenDownloads();
            await LayoutAsync(shell);
            var page = Page<DownloadsPage>(shell);
            var vm = Assert.IsType<DownloadsViewModel>(page.DataContext);
            var list = Find<ListBox>(page, "TaskList");
            var empty = Find<Border>(page, "EmptyDownloads");
            var actions = Find<Grid>(page, "FileActions");
            Assert.True(empty.IsEffectivelyVisible);
            Assert.False(list.IsEffectivelyVisible);
            Assert.False(actions.IsEffectivelyVisible);
            var completed = new DownloadTaskRecord { Id = "done", Name = "模型", Status = DownloadTaskStatus.Completed };
            DownloadTaskRecord Active(int bytes) => new() { Id = "file", Name = "测试文件", Size = 100, Received = bytes, Status = DownloadTaskStatus.Running };
            vm.Refresh([completed, Active(10)], true);
            await LayoutAsync(shell);
            Assert.False(empty.IsEffectivelyVisible);
            Assert.True(actions.IsEffectivelyVisible);
            Assert.Equal("已校验 1 / 2 个文件", vm.Summary);
            list.SelectedIndex = 1;
            var selected = Assert.IsType<TransferRow>(list.SelectedItem);
            vm.Refresh([completed, Active(70)], true);
            await LayoutAsync(shell);
            Assert.Same(selected, list.SelectedItem);
            Assert.Equal(70, selected.Percent);
            vm.Refresh([], true);
            await LayoutAsync(shell);
            Assert.False(list.IsEffectivelyVisible);
            Assert.False(actions.IsEffectivelyVisible);
            Assert.False(empty.IsEffectivelyVisible);
        }, width: 640, height: 480);

    [Fact]
    public Task ModelSearchFiltersLiveRowsAndKeepsChecksAndScrollOnReturn() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            ModelRow Fixture(string name, string group, bool missing)
            {
                var item = new ModelItem(name, name, group, "diffusion_models", name + ".safetensors", [],
                    100, new string('a', 64), ["https://example.invalid/model"], "", "");
                var path = Path.Combine(Program.StateDir, item.RelativePath);
                return new ModelRow(new ModelStatus(item, missing ? "缺失" : "已就绪", missing ? null : path, path));
            }
            var first = Fixture("Anima-01", "基础", true);
            var second = Fixture("Anima-02", "基础", false);
            var extra = Fixture("PixAI", "可选", true);
            shell.State.Rows.Add(first);
            shell.State.Rows.Add(second);
            shell.State.Rows.Add(extra);
            shell.GoToPage(2);
            await RenderPage<ModelsPage>(shell, capture: false);
            var page = Page<ModelsPage>(shell);
            var vm = Assert.IsType<ModelsViewModel>(page.DataContext);
            var list = Find<ListBox>(page, "ModelList");
            var query = ById<TextBox>(page, "ModelSearch");
            Assert.Equal(3, list.ItemCount);
            Assert.Equal(["基础", "", "可选"], vm.VisibleModels.Select(row => row.Heading));
            first.Selected = true;
            query.Text = "PIX";
            await LayoutAsync(shell);
            Assert.Same(extra, Assert.Single(vm.VisibleModels).Model);
            Assert.Same(extra, vm.SelectedModel);
            vm.Filter = 2;
            Assert.True(vm.Empty);
            query.Text = "";
            Assert.Same(second, Assert.Single(vm.VisibleModels).Model);
            vm.Filter = 1;
            Assert.Equal(2, list.ItemCount);
            vm.Filter = 3;
            Assert.True(vm.Empty);
            vm.ResetCommand.Execute(null);
            Assert.Equal(3, list.ItemCount);
            Assert.True(first.Selected);
            query.Text = "ani";
            list.SelectedIndex = 1;
            await LayoutAsync(shell);
            var scroll = page.GetVisualDescendants().OfType<ScrollViewer>().First();
            scroll.ScrollToEnd();
            await LayoutAsync(shell);
            var offset = scroll.Offset.Y;
            Assert.True(offset > 0);
            Click(ById<Button>(page, "ModelsAllDownloads"));
            await LayoutAsync(shell);
            Click(ById<Button>(Page<DownloadsPage>(shell), "DownloadsReturn"));
            await LayoutAsync(shell);
            Assert.Same(page, Page<ModelsPage>(shell));
            Assert.Equal("ani", query.Text);
            Assert.Same(second, vm.SelectedModel);
            Assert.True(first.Selected);
            Assert.Equal(offset, scroll.Offset.Y, 1);
        }, width: 640, height: 480);

    [Fact]
    public Task LogFilterCombinesTextAndSeverityAndKeepsOriginalBuffer() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.State.AppendLog("API ready");
            shell.State.AppendLog("API Error");
            shell.State.AppendLog("下载失败");
            shell.GoToPage(3);
            await LayoutAsync(shell);
            var page = Page<LogsPage>(shell);
            var vm = Assert.IsType<LogsViewModel>(page.DataContext);
            var text = Find<TextBox>(page, "LogBox");
            ById<TextBox>(page, "LogSearch").Text = "api";
            vm.ErrorsOnly = true;
            await LayoutAsync(shell);
            Assert.Contains("API Error", text.Text);
            Assert.DoesNotContain("API ready", text.Text);
            Assert.DoesNotContain("下载失败", text.Text);
            Assert.Equal("匹配 1 行", vm.ResultText);
            vm.ResetCommand.Execute(null);
            Assert.Contains("下载失败", text.Text);
            Assert.Contains("API ready", text.Text);
            Click(page.GetVisualDescendants().OfType<Button>().Single(b => b.Content as string == "清空视图"));
            Assert.Empty(text.Text!);
            Assert.Contains("API ready", shell.State.LogLines.Capture(0).Text);
        });

    [Fact]
    public Task SettingsSearchKeepsDraftAndThemeAcrossPages() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            var vm = Assert.IsType<SettingsViewModel>(page.DataContext);
            var query = ById<TextBox>(page, "SettingsSearch");
            query.Text = "显存";
            await LayoutAsync(shell);
            Assert.True(vm.Arguments);
            Assert.False(vm.Ports);
            Assert.False(vm.Theme);
            Assert.False(Find<ComboBox>(page, "ThemeBox").IsEffectivelyVisible);
            Assert.True(Find<ComboBox>(page, "VramModeBox").IsEffectivelyVisible);
            query.Text = "此项没有结果";
            Assert.True(vm.NoResults);
            vm.ResetCommand.Execute(null);
            Assert.False(vm.NoResults);
            Find<ComboBox>(page, "ThemeBox").SelectedIndex = 2;
            await LayoutAsync(shell);
            Assert.Equal(ThemeVariant.Dark, shell.ActualThemeVariant);
            Assert.True(vm.HasChanges);
            shell.GoToPage(3);
            Assert.Equal("dark", shell.State.PendingSettingsFields?.Theme);
            shell.GoToPage(4);
            await LayoutAsync(shell);
            Assert.Equal(2, Find<ComboBox>(Page<SettingsPage>(shell), "ThemeBox").SelectedIndex);
        });

    [Fact]
    public Task LegacyMigrationUsesTheStatusLineUntilSettingsAreSaved() =>
        desktop.RunAsync(async shell =>
        {
            var warning = Find<InfoBar>(shell, "ConfigurationNotice");
            var status = Find<TextBlock>(shell, "StatusText");
            Assert.False(warning.IsOpen);
            await WaitForUiAsync(shell, () => status.Text?.Contains("只读") == true);
            Assert.DoesNotContain("launcher.json", status.Text);
            var path = Path.Combine(Program.StateDir, "launcher.json");
            Assert.Null(JsonFile.Read<LauncherConfig>(path).ExternalEnvironmentMode);
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var settings = Page<SettingsPage>(shell);
            Assert.False(Find<ToggleSwitch>(settings, "StartOnLaunchBox").IsChecked);
            Click(settings.GetVisualDescendants().OfType<Button>().Single(b => b.Content as string == "保存设置"));
            await WaitForUiAsync(shell, () => !shell.State.Busy && status.Text == "设置已保存。");
            Assert.Contains("StudioSuccessTextStyle", status.Classes);
            Assert.Equal(shell.ThemeBrush("StudioSuccessBrush"), status.Foreground);
            Assert.False(warning.IsOpen);
            var saved = JsonFile.Read<LauncherConfig>(path);
            Assert.True(saved.ReadOnlyConnection);
            Assert.False(saved.StartOnLaunch);
            Assert.Contains("--enable-manager", saved.ComfyArguments);
        }, beforeOpen: () =>
        {
            var config = new LauncherConfig { SetupComplete = true, StartOnLaunch = true };
            OfflineEnvironment(config);
            config.ExternalEnvironmentMode = null;
            JsonFile.Write(Path.Combine(Program.StateDir, "launcher.json"), config);
        });

    private static void OfflineEnvironment(LauncherConfig config)
    {
        ExternalEnvironment(config);
        config.ComfyArguments = ["--enable-manager", "--cpu"];
        using var port = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
        port.Start();
        config.ComfyPort = ((System.Net.IPEndPoint)port.LocalEndpoint).Port;
    }

    [Fact]
    public Task OverviewReviewsManagerFreeLaunchAndCancellationKeepsConnectionOnly() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            var state = shell.State;
            OfflineEnvironment(state.Config);
            state.Reloaded();
            await LayoutAsync(shell);
            var page = Page<ServicesPage>(shell);
            var start = ById<Button>(page, "StartAll");
            await WaitForUiAsync(shell, () => start.Content as string == "检查启动授权");
            await PointerClickAsync(shell, start);
            await WaitForUiAsync(shell, () => shell.OwnedWindows.Count > 0);
            var dialog = Assert.Single(shell.OwnedWindows);
            Assert.Equal("允许工坊启动这套 ComfyUI？", dialog.Title);
            var preview = Assert.Single(dialog.GetVisualDescendants().OfType<SelectableTextBlock>()).Text;
            Assert.Contains("--disable-all-custom-nodes", preview);
            Assert.Contains("--cpu", preview);
            Assert.DoesNotContain("--enable-manager", preview);
            dialog.KeyPressQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            await WaitForUiAsync(shell, () => !state.Busy);
            Assert.False(await state.Services.IsLaunchGrantedAsync(state.Config, TestContext.Current.CancellationToken));
            Assert.Empty(state.Services.RunningOwned());
            Assert.Empty(shell.OwnedWindows);
            Assert.Contains("--enable-manager", state.Config.ComfyArguments);
            shell.GoToPage(4);
            var settings = Page<SettingsPage>(shell);
            var command = Find<TextBox>(settings, "ArgumentsPreviewBox");
            await WaitForUiAsync(shell, () => command.Text?.Contains("--disable-all-custom-nodes") == true);
            Assert.DoesNotContain("--enable-manager", command.Text);
            Assert.Equal(1, Find<ComboBox>(settings, "ManagerBox").SelectedIndex);
        });

    [Fact]
    public Task InteractiveStartWaitsForConsentAndReusesTheReviewedGrant() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            var state = shell.State;
            OfflineEnvironment(state.Config);
            int starts = 0;
            async Task Start(CancellationToken token)
            {
                if (await state.Services.IsLaunchGrantedAsync(state.Config, token)) starts++;
            }
            var operation = state.RunInteractiveStartAsync(Start);
            await WaitForUiAsync(shell, () => shell.OwnedWindows.Count > 0);
            Assert.Equal(0, starts);
            var dialog = Assert.Single(shell.OwnedWindows);
            Click(dialog.GetVisualDescendants().OfType<Button>().Single(b => b.Content as string == "仅授权启动"));
            await operation;
            Assert.Equal(1, starts);
            await state.RunInteractiveStartAsync(Start).WaitAsync(TimeSpan.FromSeconds(4), TestContext.Current.CancellationToken);
            Assert.Equal(2, starts);
            Assert.Empty(shell.OwnedWindows);
            Assert.Empty(state.Services.RunningOwned());
            await state.Services.RevokeLaunchAsync(state.Config, TestContext.Current.CancellationToken);
        });

    [Fact]
    public Task ExternalLaunchButtonsReflectGrantAndRevokeWithoutStartingAProcess() =>
        desktop.RunAsync(async shell =>
        {
            var token = TestContext.Current.CancellationToken;
            shell.CancelSetup();
            shell.GoToPage(3);
            var config = shell.State.Config;
            ExternalEnvironment(config);
            shell.GoToPage(1);
            await LayoutAsync(shell);
            var page = Page<EnvironmentPage>(shell);
            var vm = Assert.IsType<EnvironmentAccessViewModel>(page.DataContext);
            var start = ById<Button>(page, "StartExternalComfy");
            var revoke = ById<Button>(page, "RevokeLaunchPermission");
            var status = ById<TextBlock>(page, "LaunchPermissionStatus");
            await vm.RefreshAsync();
            Assert.Contains("仅连接", status.Text);
            Assert.False(start.IsEffectivelyVisible);
            Assert.False(revoke.IsEffectivelyVisible);
            var service = shell.State.Services;
            await service.GrantLaunchAsync(config, ServiceManager.CreateLaunchRequest(config), token);
            await vm.RefreshAsync();
            await LayoutAsync(shell);
            Assert.Contains("仅启动", status.Text);
            Assert.True(start.IsEffectivelyVisible);
            Assert.True(revoke.IsEffectivelyVisible);
            AssertPeer(start, "StartExternalComfy", "仅启动 ComfyUI");
            AssertPeer(revoke, "RevokeLaunchPermission", "撤销启动授权");
            await PointerClickAsync(shell, revoke);
            Assert.NotNull(vm.RevokeCommand.ExecutionTask);
            await vm.RevokeCommand.ExecutionTask;
            Assert.False(await service.IsLaunchGrantedAsync(config, token));
            Assert.Contains("仅连接", status.Text);
            Assert.False(start.IsEffectivelyVisible);
            config.ExternalEnvironmentMode = "repair";
            await vm.RefreshAsync();
            Assert.False(Find<Border>(page, "AccessPanel").IsVisible);
        });

    private static void ExternalEnvironment(LauncherConfig config)
    {
        var root = Directory.CreateDirectory(Path.Combine(Program.StateDir, "现有 ComfyUI")).FullName;
        foreach (var file in new[] { "main.py", "folder_paths.py", "python.exe" })
            File.WriteAllText(Path.Combine(root, file), "test fixture - do not execute");
        Directory.CreateDirectory(Path.Combine(root, "comfy"));
        var flags = new[] { "--listen", "--port", "--disable-auto-launch", "--disable-all-custom-nodes",
            "--input-directory", "--output-directory", "--user-directory", "--temp-directory", "--database-url",
            "--whitelist-custom-nodes", "--cpu", "--enable-manager", "--enable-manager-legacy-ui" };
        File.WriteAllLines(Path.Combine(root, "comfy", "cli_args.py"), flags.Select(f => $"parser.add_argument('{f}')"));
        config.ComfyRoot = root;
        config.Python = Path.Combine(root, "python.exe");
        config.RuntimeRoot = ExternalWorkbench.RuntimeRoot(Program.StateDir, root);
        config.ExternalEnvironmentMode = "readOnly";
        config.ComfyArguments = ["--cpu"];
    }
}
