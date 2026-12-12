using Anima.Launcher.Pages;
using Anima.Launcher.Core;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    private static void AssertPillAt(MainWindow shell, string name)
    {
        var pill = Find<NavigationIndicator>(shell, "NavIndicator");
        var button = Find<Button>(shell, name);
        Assert.Contains("selected", button.Classes);
        Assert.False(pill.IsHitTestVisible);
        Assert.Equal(new Vector(button.Bounds.X, button.Bounds.Width), pill.Segment);
        Assert.Equal(button.Bounds.Height, pill.Bounds.Height);
    }

    [Fact]
    public Task NavigationRetargetsInFlightAndKeepsDownloadOrigin() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var pill = Find<NavigationIndicator>(shell, "NavIndicator");
            AssertPillAt(shell, "HomeNav");
            var end = Find<Button>(shell, "SettingsNav").Bounds;
            shell.GoToPage(4);
            var settings = Page<SettingsPage>(shell);
            Assert.NotNull(settings.Transitions);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return pill.Segment.X > 0 && pill.Segment.X < end.X && settings.Opacity is > .78 and < 1
                    && settings.RenderTransform?.Value.M32 is > 0 and < 8;
            });
            var interrupted = pill.Segment;
            shell.GoToPage(3);
            Assert.Equal(interrupted, pill.Segment);
            Assert.Null(settings.Transitions);
            Assert.Null(settings.RenderTransform);
            shell.GoToPage(0);
            shell.GoToPage(2);
            await RenderPage<ModelsPage>(shell, capture: false);
            AssertPillAt(shell, "ModelsNav");
            var origin = Page<ModelsPage>(shell);
            shell.OpenDownloads();
            AssertPillAt(shell, "ModelsNav");
            shell.ReturnFromDownloads();
            await RenderPage<ModelsPage>(shell, capture: false);
            Assert.Same(origin, Page<ModelsPage>(shell));
            shell.Width = 640;
            await LayoutAsync(shell);
            AssertPillAt(shell, "ModelsNav");
            Assert.False(pill.IsAnimating(NavigationIndicator.SegmentProperty));
        });

    [Fact]
    public Task WizardMovesInStepOrderAndClearsMotionWhenOpeningLogs() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            var wizard = Page<SetupPage>(shell);
            var body = Find<StackPanel>(wizard, "StepBody");
            Assert.Null(body.Transitions);
            // A cold first layout can finish the transition before PointerClickAsync returns.
            var direction = 0;
            body.PropertyChanged += (_, change) =>
            {
                if (change.Property == Visual.RenderTransformProperty && body.Transitions is not null
                    && body.RenderTransform?.Value.M31 is double x && x != 0)
                    direction = Math.Sign(x);
            };
            shell.State.UpdateSetupSystem("NVIDIA test device, " + InstallationPlanner.MinimumNvidiaDriver);
            await WaitForUiAsync(shell, () => wizard.IsLoaded && ById<Button>(wizard, "InstallChoice").IsEffectivelyEnabled);
            await PointerClickAsync(shell, ById<Button>(wizard, "InstallChoice"));
            await WaitForUiAsync(shell, () => direction > 0 && shell.State.Setup.Step == SetupStep.Location);
            await PointerClickAsync(shell, ById<Button>(wizard, "SetupBack"));
            await WaitForUiAsync(shell, () => direction < 0 && shell.State.Setup.Step == SetupStep.Welcome);
            shell.ShowSetupLogs();
            Assert.Null(body.RenderTransform);
            Assert.Equal(1, body.Opacity);
            Assert.False(Find<Border>(shell, "NormalNavigation").IsVisible);
        });

    [Fact]
    public Task ReducedMotionAndKeyboardNavigationSettleImmediately() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = false;
            shell.CancelSetup();
            await LayoutAsync(shell);
            shell.GoToPage(3);
            await LayoutAsync(shell);
            AssertPillAt(shell, "LogsNav");
            Assert.Null(Page<LogsPage>(shell).Transitions);
            MotionPreferences.TransitionsOverride = true;
            Assert.True(Find<Button>(shell, "HomeNav").Focus());
            shell.KeyPressQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            shell.KeyReleaseQwerty(PhysicalKey.Enter, RawInputModifiers.None);
            await LayoutAsync(shell);
            AssertPillAt(shell, "HomeNav");
            Assert.Null(Page<ServicesPage>(shell).Transitions);
        });
}
