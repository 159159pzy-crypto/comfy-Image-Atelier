using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Animation;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    private static async Task CheckPopupFade(MainWindow shell, Control surface, bool animate)
    {
        Assert.True(surface.IsLoaded && surface.IsEffectivelyVisible);
        if (animate)
        {
            var fade = Assert.IsAssignableFrom<DoubleTransition>(Assert.Single(surface.Transitions!));
            Assert.Same(Visual.OpacityProperty, fade.Property);
            Assert.Equal(MotionPreferences.Hover, fade.Duration);
        }
        else
        {
            Assert.Null(surface.Transitions);
            Assert.Equal(1, surface.Opacity);
        }
        await WaitForUiAsync(shell, () =>
        {
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            return !surface.IsAnimating(Visual.OpacityProperty) && surface.Opacity == 1;
        });
    }

    private static void ClickPopupItem(Control item)
    {
        var root = TopLevel.GetTopLevel(item)!;
        var point = item.TranslatePoint(new Point(item.Bounds.Width / 2, item.Bounds.Height / 2), root)!.Value;
        Assert.True(root.InputHitTest(point) is Visual hit && (hit == item || hit.GetVisualAncestors().Contains(item)));
        root.MouseMove(point);
        root.MouseDown(point, MouseButton.Left);
        root.MouseUp(point, MouseButton.Left);
    }

    [Fact]
    public Task MenuMotionComboBoxReopensWithCurrentPreferenceAndCommitsSelection() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            ById<TextBox>(page, "SettingsSearch").Text = "主题";
            await RenderPage<SettingsPage>(shell, capture: false);
            var box = Find<ComboBox>(page, "ThemeBox");
            foreach (var animate in new[] { true, false, true })
            {
                MotionPreferences.TransitionsOverride = animate;
                var index = box.SelectedIndex == 2 ? 1 : 2;
                var item = Assert.IsType<ComboBoxItem>(box.Items[index]);
                box.IsDropDownOpen = true;
                await WaitForUiAsync(shell, () => item.IsLoaded && item.Bounds.Width > 0);
                var panel = item.GetVisualAncestors().OfType<Border>().Single(b => b.Name == "PopupBorder");
                await CheckPopupFade(shell, panel, animate);
                ClickPopupItem(item);
                await WaitForUiAsync(shell, () => !box.IsDropDownOpen);
                Assert.Equal(index, box.SelectedIndex);
            }
        });

    [Fact]
    public Task MenuMotionFlyoutReopensWithCurrentPreferenceAndInvokesRealAction() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var button = ById<Button>(shell, "MoreActions");
            var flyout = Assert.IsType<MenuFlyout>(button.Flyout);
            var downloads = Assert.IsType<MenuItem>(flyout.Items[0]);
            foreach (var animate in new[] { true, false, true })
            {
                MotionPreferences.TransitionsOverride = animate;
                flyout.ShowAt(button);
                await WaitForUiAsync(shell, () => downloads.IsLoaded && downloads.Bounds.Width > 0);
                var presenter = downloads.GetVisualAncestors().OfType<MenuFlyoutPresenter>().Single();
                await CheckPopupFade(shell, presenter, animate);
                ClickPopupItem(downloads);
                await WaitForUiAsync(shell, () => !flyout.IsOpen);
                await RenderPage<DownloadsPage>(shell, capture: false);
                shell.ReturnFromDownloads();
                await RenderPage<ServicesPage>(shell, capture: false);
            }
        });
}
