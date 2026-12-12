using Anima.Launcher.Core;
using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Media;
using Avalonia.VisualTree;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public Task PointerPressScalesOnlyTheButtonFaceAndCanBeInterrupted() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var button = Find<Button>(shell, "HomeNav");
            var face = button.GetVisualChildren().OfType<Control>().First();
            var bounds = button.Bounds;
            var point = button.TranslatePoint(new Point(bounds.Width / 2, bounds.Height / 2), shell)!.Value;
            Assert.True(button.Focus());
            shell.KeyPressQwerty(PhysicalKey.Space, RawInputModifiers.None);
            Assert.Null(face.RenderTransform);
            shell.KeyReleaseQwerty(PhysicalKey.Space, RawInputModifiers.None);
            shell.MouseMove(point);
            shell.MouseDown(point, MouseButton.Left);
            var scale = Assert.IsType<ScaleTransform>(face.RenderTransform);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return scale.ScaleX == .97 && scale.ScaleY == .97;
            });
            Assert.Equal(bounds, button.Bounds);
            Assert.Null(button.RenderTransform);
            shell.MouseUp(point, MouseButton.Left);
            shell.MouseDown(point, MouseButton.Left);
            Assert.Same(scale, face.RenderTransform);
            shell.MouseUp(point, MouseButton.Left);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return scale.ScaleX == 1 && scale.ScaleY == 1;
            });
            MotionPreferences.TransitionsOverride = false;
            shell.MouseDown(point, MouseButton.Left);
            Assert.False(scale.IsAnimating(ScaleTransform.ScaleXProperty));
            Assert.Equal(1, scale.ScaleX);
            shell.MouseUp(point, MouseButton.Left);
        });

    [Fact]
    public Task IndeterminateProgressStopsOnPauseOrReducedMotionAndIdleRestoreStaysIdle() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var bar = Find<ProgressBar>(shell, "TaskProgress");
            shell.State.SetPresentationVisible(false);
            shell.State.SetPresentationVisible(true);
            await DesktopFixture.LayoutAsync(shell);
            Assert.False(bar.IsIndeterminate);
            ProgressMotion.SetRunning(bar, true);
            bar.IsIndeterminate = true;
            await DesktopFixture.LayoutAsync(shell);
            var animated = bar.Template;
            Assert.DoesNotContain("still", bar.Classes);
            ProgressMotion.SetRunning(bar, false);
            await DesktopFixture.LayoutAsync(shell);
            Assert.Contains("still", bar.Classes);
            Assert.NotSame(animated, bar.Template);
            ProgressMotion.SetRunning(bar, true);
            Assert.Same(animated, bar.Template);
            var app = Assert.IsType<App>(Avalonia.Application.Current);
            MotionPreferences.TransitionsOverride = false;
            app.RefreshMaterials();
            await DesktopFixture.LayoutAsync(shell);
            Assert.Contains("still", bar.Classes);
            Assert.True(bar.IsIndeterminate);
            MotionPreferences.TransitionsOverride = true;
            app.RefreshMaterials();
            Assert.Same(animated, bar.Template);
            bar.IsIndeterminate = false;
            Assert.DoesNotContain("still", bar.Classes);
        });

    [Fact]
    public Task ProgressAnimatesOnlyTheFillAndSnapsOnPauseFailureOrReset() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var bar = Find<ProgressBar>(shell, "TaskProgress");
            var fill = bar.GetVisualDescendants().OfType<Control>().Single(c => c.Name == "PART_Indicator");
            ProgressMotion.SetRunning(bar, true);
            bar.Value = 50;
            Assert.Equal(50, bar.Value);
            var scale = Assert.IsType<ScaleTransform>(fill.RenderTransform);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return scale.ScaleX is > 0 and < 1;
            });
            var shown = scale.ScaleX * bar.Value;
            bar.Value = 75;
            Assert.Equal(75, bar.Value);
            Assert.Equal(shown, scale.ScaleX * bar.Value, 5);
            ProgressMotion.SetStatus(bar, DownloadTaskStatus.Paused);
            Assert.Null(fill.RenderTransform);
            ProgressMotion.SetRunning(bar, true);
            bar.Value = 90;
            Assert.NotNull(fill.RenderTransform);
            ProgressMotion.SetStatus(bar, DownloadTaskStatus.Failed);
            Assert.Null(fill.RenderTransform);
            ProgressMotion.SetRunning(bar, true);
            bar.Value = 95;
            bar.Value = 0;
            Assert.Null(fill.RenderTransform);
            MotionPreferences.TransitionsOverride = false;
            bar.Value = 30;
            Assert.Null(fill.RenderTransform);
            Assert.Equal(30, bar.Value);
        });
}
