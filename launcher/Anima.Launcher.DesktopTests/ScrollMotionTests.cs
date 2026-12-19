using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Presenters;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public void WindowsPrefersAcceleratedCompositionAndRetainsSoftwareRecovery()
    {
        var normal = Program.WindowOptions(null);
        Assert.Equal([Win32RenderingMode.AngleEgl, Win32RenderingMode.Software], normal.RenderingMode);
        Assert.True(normal.UseCompositionSwapChain);
        var recovery = Program.WindowOptions("1");
        Assert.Equal([Win32RenderingMode.Software], recovery.RenderingMode);
        Assert.False(recovery.UseCompositionSwapChain);
    }

    private static void Wheel(MainWindow shell, ScrollViewer viewer, double delta)
    {
        var presenter = viewer.GetVisualDescendants().OfType<ScrollContentPresenter>().First();
        var pointer = new Pointer(1, PointerType.Mouse, true);
        presenter.RaiseEvent(new PointerWheelEventArgs(presenter, pointer, shell, new Point(220, 320), 0,
            new PointerPointProperties(RawInputModifiers.None, PointerUpdateKind.Other),
            KeyModifiers.None, new Vector(0, delta)));
    }

    private static Task WaitForScroll(MainWindow shell, Func<bool> condition)
    {
        var observed = false;
        return WaitForUiAsync(shell, () =>
        {
            if (observed) return true;
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            return observed = condition();
        });
    }

    [Fact]
    public Task WheelMovesThroughIntermediateOffsetsAndKeepsEveryNotch() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = false;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var viewer = Find<ScrollViewer>(Page<SettingsPage>(shell), "SettingsPanel");
            Wheel(shell, viewer, -1);
            var step = viewer.Offset.Y;
            Assert.True(step > 0);
            viewer.Offset = default;
            MotionPreferences.TransitionsOverride = true;
            Wheel(shell, viewer, -1);
            Assert.True(viewer.Offset.Y < step, "A wheel notch jumped straight to the final position.");
            await WaitForScroll(shell, () => viewer.Offset.Y > 0 && viewer.Offset.Y < step);
            Wheel(shell, viewer, -1);
            Wheel(shell, viewer, -1);
            await WaitForScroll(shell, () => viewer.Offset.Y == 3 * step);
            Wheel(shell, viewer, -1);
            Wheel(shell, viewer, 1);
            await WaitForScroll(shell, () => viewer.Offset.Y == 2 * step);

            Wheel(shell, viewer, -3);
            viewer.Offset = new Vector(0, step);
            Wheel(shell, viewer, -1);
            await WaitForScroll(shell, () => viewer.Offset.Y == 2 * step);
        });

    [Fact]
    public Task PreciseScrollingAndProgrammaticPositionTakePriorityOverWheelMotion() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var viewer = Find<ScrollViewer>(Page<SettingsPage>(shell), "SettingsPanel");
            Wheel(shell, viewer, -.25);
            var precise = viewer.Offset.Y;
            Assert.True(precise > 0);
            Wheel(shell, viewer, -1);
            Wheel(shell, viewer, -.25);
            Assert.Equal(6 * precise, viewer.Offset.Y);
            await Task.Delay(180, TestContext.Current.CancellationToken);
            Wheel(shell, viewer, -2);
            Assert.Equal(6 * precise, viewer.Offset.Y);
            viewer.ScrollToEnd();
            await Task.Delay(180, TestContext.Current.CancellationToken);
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            await LayoutAsync(shell);
            Assert.Equal(viewer.ScrollBarMaximum.Y, viewer.Offset.Y);
        });

    [Fact]
    public Task NestedEditorScrollStopsPendingPageMotion() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            shell.GoToPage(4);
            var page = Page<SettingsPage>(shell);
            var editor = Find<TextBox>(page, "AdvancedArgumentsBox");
            editor.MaxHeight = 80;
            ScrollViewer.SetVerticalScrollBarVisibility(editor, Avalonia.Controls.Primitives.ScrollBarVisibility.Auto);
            editor.Text = string.Join('\n', Enumerable.Range(1, 40));
            await LayoutAsync(shell);
            var outer = Find<ScrollViewer>(page, "SettingsPanel");
            var inner = editor.GetVisualDescendants().OfType<ScrollViewer>().First();
            Assert.True(inner.ScrollBarMaximum.Y > 0, $"Editor size {inner.Viewport} / {inner.Extent}");
            inner.ScrollToHome();
            Wheel(shell, outer, -1);
            Wheel(shell, inner, -1);
            Assert.True(inner.Offset.Y > 0);
            await Task.Delay(180, TestContext.Current.CancellationToken);
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            Assert.Equal(0, outer.Offset.Y);
        });
}
