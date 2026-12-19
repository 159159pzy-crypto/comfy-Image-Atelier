using Anima.Launcher.Pages;
using Anima.Launcher.ViewModels;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Media;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public Task FailedVersionRecoveryDoesNotPublishAnUnverifiedCandidateOnRetry() =>
        VerifyVersionFailure(invalidRoot: false);

    [Fact]
    public Task VersionSwitchRejectsAnInvalidRootBeforeChangingThePreviousSelection() =>
        VerifyVersionFailure(invalidRoot: true);

    private Task VerifyVersionFailure(bool invalidRoot) =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.State.SetPresentationVisible(false);
            using var comfy = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
            using var web = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0);
            comfy.Start();
            web.Start();
            var settings = shell.State.Config;
            settings.ComfyPort = ((System.Net.IPEndPoint)comfy.LocalEndpoint).Port;
            settings.WebPort = ((System.Net.IPEndPoint)web.LocalEndpoint).Port;
            comfy.Stop();
            web.Stop();
            string previous = Directory.CreateDirectory(Path.Combine(Program.StateDir, "versions", "previous")).FullName;
            settings.AppRoot = previous;
            settings.ComfyRoot = Directory.CreateDirectory(Path.Combine(Program.StateDir, "offline")).FullName;
            File.WriteAllText(Path.Combine(settings.ComfyRoot, "main.py"), "");
            File.WriteAllText(Path.Combine(settings.ComfyRoot, "folder_paths.py"), "");
            settings.Python = Path.Combine(settings.ComfyRoot, "python.exe");
            File.WriteAllText(settings.Python, "");
            settings.PythonExplicit = true;
            var root = Path.Combine(Program.StateDir, "damaged-" + Guid.NewGuid().ToString("N"));
            var pairs = Directory.CreateDirectory(Path.Combine(root, ".atelier-pairs"));
            var pointer = Path.Combine(pairs.FullName, "pair.json");
            // An invalid root fails before any version change. A valid root
            // with an unreadable pointer fails both selection and restoration.
            settings.DataDir = invalidRoot ? Path.Combine(pairs.FullName, "current") : root;
            if (!invalidRoot) File.WriteAllText(pointer, "{}");
            var entry = Path.Combine(Program.AppRoot, "run.py");
            File.WriteAllText(entry, "");
            try
            {
                var expected = invalidRoot ? "完整资料根目录" : "资料配对记录损坏";
                for (var attempt = 0; attempt < 2; attempt++)
                {
                    if (invalidRoot)
                    {
                        var error = await Assert.ThrowsAsync<InvalidDataException>(
                            () => shell.State.ApplyBundledVersionAsync(TestContext.Current.CancellationToken));
                        Assert.Contains(expected, error.Message);
                    }
                    else
                    {
                        var error = await Assert.ThrowsAsync<Core.WorkbenchRecoveryException>(
                            () => shell.State.ApplyBundledVersionAsync(TestContext.Current.CancellationToken));
                        Assert.Contains(expected, error.Message);
                        Assert.True(shell.State.UpgradePending);
                        Assert.Equal("{}", File.ReadAllText(pointer));
                    }
                    Assert.Equal(previous, shell.State.Config.AppRoot);
                    Assert.False(File.Exists(Path.Combine(Program.StateDir, "launcher.previous.json")));
                }
                // Route the same action through the task queue and real error dialog.
                await shell.State.Run(shell.State.ApplyBundledVersionAsync, applyDrafts: false);
                await WaitForUiAsync(shell, () => shell.OwnedWindows.Any());
                var dialog = Assert.IsType<DialogWindow>(Assert.Single(shell.OwnedWindows));
                await LayoutAsync(dialog);
                Assert.Contains(dialog.GetVisualDescendants().OfType<SelectableTextBlock>(),
                    text => text.IsEffectivelyVisible && text.Text?.Contains(expected) == true);
                dialog.Close();
                await WaitForUiAsync(shell, () => !shell.OwnedWindows.Any());
                Assert.Equal(previous, shell.State.Config.AppRoot);
                Assert.False(File.Exists(Path.Combine(Program.StateDir, "launcher.previous.json")));
            }
            finally { File.Delete(entry); }
        });

    [Fact]
    public Task LocalWorkbenchIsUsableWithoutGenerationOrInheritedShutdownRights() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            shell.State.SetPresentationVisible(false);
            var page = Page<ServicesPage>(shell);
            var studio = new ServiceInfo
            {
                Configured = true, Running = true, Ours = true, Status = "local", Detail = "可本地编辑",
                Access = new("test", true, true, true, false, false, false)
            };
            var model = Assert.IsType<ServicesViewModel>(page.DataContext);
            model.Refresh(shell.State, new ServiceInfo { Status = "stopped" }, studio, canLaunch: false);
            var card = Find<ServiceCard>(page, "StudioCard");
            card.Update(studio, busy: false, animate: false);
            Assert.Equal("本机工作台可用", model.Title);
            Assert.Equal(studio.Detail, model.Description);
            Assert.True(ById<Button>(page, "OpenLocalWorkbench").IsEnabled);
            Assert.True(Find<Button>(card, "OpenButton").IsEnabled);
            Assert.False(Find<Button>(card, "StopButton").IsEnabled);
            Assert.Equal("本机可用", Find<TextBlock>(card, "StatusText").Text);
        });

    [Fact]
    public Task StopButtonFollowsOnlyTheCurrentVerifiedBackend() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            shell.State.SetPresentationVisible(false);
            var card = Find<ServiceCard>(Page<ServicesPage>(shell), "ComfyCard");
            var stop = Find<Button>(card, "StopButton");
            var selected = new ServiceInfo { Configured = true, Status = "needs_restart",
                Running = true, Ours = true, Managed = true };
            card.Update(selected, busy: false, animate: false);
            Assert.True(stop.IsEnabled);
            card.Update(new ServiceInfo { Configured = true, Status = "external", Running = true, Ours = true },
                busy: false, animate: false);
            Assert.False(stop.IsEnabled);
            foreach (var status in new[] { "conflict", "stopped", "error" })
            {
                card.Update(new ServiceInfo { Configured = true, Status = status, Managed = true },
                    busy: false, animate: false);
                Assert.False(stop.IsEnabled);
            }
        });

    [Fact]
    public Task BusyWorkbenchRemainsOpenableWithoutOfferingStop() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            shell.State.SetPresentationVisible(false);
            var card = Find<ServiceCard>(Page<ServicesPage>(shell), "StudioCard");
            var studio = new ServiceInfo
            {
                Configured = true, Running = true, Ours = true, Managed = true, Status = "ready",
                Access = new("owned", true, true, false, true, true, false) { HasShutdownControl = true }
            };
            card.Update(studio, busy: false, animate: false);
            Assert.True(Find<Button>(card, "OpenButton").IsEnabled);
            Assert.False(Find<Button>(card, "StopButton").IsEnabled);
            Assert.Contains("空闲", Find<TextBlock>(card, "HintText").Text);
            studio.Access = studio.Access with { CanShutdown = true };
            card.Update(studio, busy: false, animate: false);
            Assert.True(Find<Button>(card, "StopButton").IsEnabled);
            Assert.False(Find<TextBlock>(card, "HintText").IsVisible);
        });

    [Theory]
    [InlineData("dark")]
    [InlineData("light")]
    public Task ConnectedOverviewKeepsExternalServicesReadOnly(string theme) =>
        desktop.RunAsync(async shell =>
        {
            // Deterministic documentation fixture. Neither start nor stop real services.
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            shell.State.SetPresentationVisible(false);
            var page = Page<ServicesPage>(shell);
            var config = shell.State.Config;
            config.ComfyRoot = @"E:\Atelier\ComfyUI";
            config.ExternalEnvironmentMode = "readOnly";
            var comfy = new ServiceInfo { Status = "external", Ours = true, Configured = true,
                ArgumentsMatch = true, Running = true, Url = config.ComfyUrl };
            var studio = new ServiceInfo { Status = "external", Ours = true, Configured = true,
                ArgumentsMatch = true, Running = true, Url = config.WebUrl };
            var vm = Assert.IsType<ServicesViewModel>(page.DataContext);
            vm.Refresh(shell.State, comfy, studio, canLaunch: false);
            foreach (var (name, info) in new[] { ("ComfyCard", comfy), ("StudioCard", studio) })
            {
                var card = Find<ServiceCard>(page, name);
                card.Update(info, busy: false, canStart: false, animate: false);
                Assert.True(Find<Button>(card, "OpenButton").IsEnabled);
                Assert.False(Find<Button>(card, "StartButton").IsEnabled);
                Assert.False(Find<Button>(card, "StopButton").IsEnabled);
            }
            Assert.Contains("仅连接", vm.EnvironmentLabel);
            Assert.Equal("打开创作工作台", vm.PrimaryAction);
            await LayoutAsync(shell);
            using var frame = shell.CaptureRenderedFrame();
            Assert.NotNull(frame);
            if (LayoutSnapshot.OutputDirectory is { } directory)
                LayoutSnapshot.Save(Path.Combine(directory, "connected"), shell, page, frame);
        }, theme: theme);

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public Task OnlyChangesToServiceStatusAnimate(bool motion) =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = motion;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var card = Find<ServiceCard>(Page<ServicesPage>(shell), "ComfyCard");
            var badge = Find<Border>(card, "StatusBadge");
            var label = Find<TextBlock>(card, "StatusText");
            var actions = Find<StackPanel>(card, "Actions");
            Assert.Equal(1, Grid.GetRow(actions));
            Assert.Equal(0, Grid.GetColumn(actions));
            Assert.True(badge.Bounds.Top >= Find<TextBlock>(card, "NameText").Bounds.Bottom);

            var info = new ServiceInfo { Configured = true, Status = "stopped" };
            card.Update(info, busy: false, animate: false);
            Assert.Null(badge.Transitions);
            info.Status = "starting";
            card.Update(info, busy: true);
            Assert.Equal(motion, badge.Transitions is not null);
            Assert.Equal(motion, label.Transitions is not null);
            info.Status = "ready";
            info.Managed = true;
            card.Update(info, busy: false);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return badge.Opacity == 1 && !badge.IsAnimating(Visual.OpacityProperty)
                    && !label.IsAnimating(TextBlock.ForegroundProperty);
            });
            Assert.Equal("已就绪", label.Text);
            Assert.Equal(Assert.IsAssignableFrom<ISolidColorBrush>(shell.ThemeBrush("StudioSuccessBrush")).Color,
                Assert.IsAssignableFrom<ISolidColorBrush>(label.Foreground).Color);

            var transitions = badge.Transitions;
            info.Detail = "另一次探测";
            card.Update(info, busy: true);
            Assert.Same(transitions, badge.Transitions);
            Assert.False(badge.IsAnimating(Visual.OpacityProperty));
            Assert.False(Find<Button>(card, "StopButton").IsEnabled);
            info.Status = "external";
            info.Managed = false;
            card.Update(info, busy: false);
            Assert.Equal("已就绪 · 外部服务", label.Text);
            Assert.False(Find<Button>(card, "StopButton").IsEnabled);
            shell.ApplyTheme("dark");
            await LayoutAsync(shell);
            Assert.Null(badge.Transitions);
            Assert.Equal(1, badge.Opacity);
        });

    [Fact]
    public Task SettingsPreviewValidatesLatestDraftAndCancelsOnLeave() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.GoToPage(4);
            var page = Page<SettingsPage>(shell);
            var input = Find<TextBox>(page, "AdvancedArgumentsBox");
            var preview = Find<TextBox>(page, "ArgumentsPreviewBox");
            var error = Find<TextBlock>(page, "ArgumentsErrorText");
            input.Text = "--port 12345";
            page.SyncConfig();
            await WaitForUiAsync(shell, () => error.IsVisible && error.Text?.Contains("--port") == true);
            input.Text = "--preview-method auto";
            page.SyncConfig();
            input.Text = "--preview-method latent2rgb";
            page.SyncConfig();
            await WaitForUiAsync(shell, () => preview.Text?.Contains("--preview-method latent2rgb") == true);
            Assert.False(error.IsVisible);
            var previous = preview.Text;
            input.Text = "--preview-method auto";
            page.SyncConfig();
            shell.GoToPage(3);
            Assert.Equal(input.Text, shell.State.PendingSettingsFields?.ComfyArgumentsText);
            shell.GoToPage(4);
            var resumed = Find<TextBox>(Page<SettingsPage>(shell), "ArgumentsPreviewBox");
            await WaitForUiAsync(shell, () => resumed.Text?.Contains("--preview-method auto") == true);
            Assert.Equal(previous, preview.Text);
        });
}
