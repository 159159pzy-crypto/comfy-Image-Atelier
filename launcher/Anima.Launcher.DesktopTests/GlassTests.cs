using System.Runtime.InteropServices;
using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Media;
using Avalonia.Platform;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    private static GlassHighlight Highlight(Button button) =>
        Assert.Single(button.GetVisualDescendants().OfType<GlassHighlight>());

    private static Task WaitForLightingAsync(MainWindow shell, GlassHighlight light, double intensity, double compression) =>
        WaitForUiAsync(shell, () =>
        {
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            return !light.IsAnimating(GlassHighlight.LightingProperty) && !light.IsAnimating(GlassHighlight.SpotProperty)
                && light.Intensity == intensity && light.Compression == compression;
        });

    private static (double Left, double Right) PrimaryLightSamples(MainWindow shell, Button button)
    {
        using var frame = shell.CaptureRenderedFrame();
        Assert.NotNull(frame);
        using var pixels = frame.Lock();
        Assert.True(pixels.Format == PixelFormat.Bgra8888 || pixels.Format == PixelFormat.Rgba8888);
        double Sample(double fraction)
        {
            // Two 9×5 patches above the label, inside the flat part of the rounded button.
            var point = button.TranslatePoint(new Point(button.Bounds.Width * fraction, 7), shell)!.Value;
            var center = PixelPoint.FromPoint(point, shell.RenderScaling);
            var green = 0;
            for (var y = center.Y - 2; y <= center.Y + 2; y++)
                for (var x = center.X - 4; x <= center.X + 4; x++)
                    green += Marshal.ReadByte(pixels.Address, y * pixels.RowBytes + x * 4 + 1);
            return green / 45.0;
        }
        return (Sample(.3), Sample(.7));
    }

    [Fact]
    public Task PrimarySurfacesKeepWhiteLabelsLegibleAsTheHighlightFades() =>
        desktop.RunAsync(shell =>
        {
            const double glint = 0x16 / 255d;
            static double Channel(byte channel)
            {
                var value = glint + (1 - glint) * channel / 255;
                return Math.Pow((value + .055) / 1.055, 2.4);
            }
            foreach (var theme in new[] { Avalonia.Styling.ThemeVariant.Light, Avalonia.Styling.ThemeVariant.Dark })
            foreach (var name in new[] { "GlassPrimaryBrush", "GlassPrimaryHoverBrush", "GlassPrimaryPressedBrush" })
            {
                Assert.True(shell.TryFindResource(name, theme, out var brush));
                var c = Assert.IsAssignableFrom<ISolidColorBrush>(brush).Color;
                var luminance = .2126 * Channel(c.R) + .7152 * Channel(c.G) + .0722 * Channel(c.B);
                Assert.True(1.05 / (luminance + .05) >= 4.5, $"{theme} {name} {c}");
            }
            return Task.CompletedTask;
        });

    [Fact]
    public Task GlassTracksPointerWithoutInterceptingButtons() =>
        desktop.RunAsync(async shell =>
        {
            shell.CancelSetup();
            // Headless hit testing uses the last rendered scene, not just the latest layout pass.
            await RenderPage<ServicesPage>(shell, capture: false);
            var home = Page<ServicesPage>(shell);
            var primary = ById<Button>(home, "StartAll");
            var navigation = Find<Button>(shell, "ModelsNav");
            Assert.Empty(Find<Button>(home, "ConfigureButton").GetVisualDescendants().OfType<GlassHighlight>());
            var outside = new Point(2, 2);
            foreach (var button in new[] { primary, navigation })
            {
                var light = Highlight(button);
                Assert.True(light.IsEffectivelyVisible);
                Assert.False(light.IsHitTestVisible);
                Assert.True(button.IsEffectivelyEnabled);
                var bounds = button.Bounds;
                (double Left, double Right)? firstFrame = null;
                foreach (var fraction in new[] { .3, .7 })
                {
                    var local = new Point(Math.Round(light.Bounds.Width * fraction), Math.Round(light.Bounds.Height / 2));
                    var target = light.TranslatePoint(local, shell)!.Value;
                    var hit = shell.InputHitTest(target) as Visual;
                    Assert.True(hit == button || hit?.GetVisualAncestors().Contains(button) == true,
                        $"{button.Name} at {target} hit {hit?.GetType().Name ?? "nothing"}.");
                    shell.MouseMove(target);
                    await WaitForLightingAsync(shell, light, 1, 0);
                    if (MotionPreferences.AllowTransitions) Assert.Equal(local, light.PointerPosition);
                    else Assert.Null(light.Transitions);
                    if (button == primary && MotionPreferences.AllowTransitions)
                    {
                        var sample = PrimaryLightSamples(shell, button);
                        TestContext.Current.TestOutputHelper?.WriteLine(
                            $"Pointer {fraction:P0}, green averages left {sample.Left:F1}, right {sample.Right:F1}");
                        if (firstFrame is { } before)
                        {
                            Assert.True(before.Left - sample.Left > 2 && sample.Right - before.Right > 2,
                                $"The primary highlight should move right. Samples changed from {before} to {sample}.");
                        }
                        firstFrame = sample;
                    }
                }

                var center = button.TranslatePoint(new Point(bounds.Width / 2, bounds.Height / 2), shell)!.Value;
                shell.MouseDown(center, MouseButton.Left);
                await WaitForLightingAsync(shell, light, 1, 1);
                Assert.True(button.IsPressed);
                Assert.Equal(bounds, button.Bounds);
                // Release outside so the primary action never starts a service or opens the wizard.
                shell.MouseMove(outside, RawInputModifiers.LeftMouseButton);
                shell.MouseUp(outside, MouseButton.Left);
                await WaitForLightingAsync(shell, light, 0, 0);
                Assert.False(button.IsPressed);
                Assert.Same(home, Page<ServicesPage>(shell));
            }

            var navLight = Highlight(navigation);
            var point = navigation.TranslatePoint(new Point(15, 15), shell)!.Value;
            shell.MouseMove(point);
            await WaitForLightingAsync(shell, navLight, 1, 0);
            navigation.IsEnabled = false;
            shell.MouseDown(point, MouseButton.Left);
            shell.MouseUp(point, MouseButton.Left);
            await WaitForLightingAsync(shell, navLight, 0, 0);
            Assert.Same(home, Page<ServicesPage>(shell));
            navigation.IsEnabled = true;
            await PointerClickAsync(shell, navigation);
            _ = Page<ModelsPage>(shell);
        });

    [Theory]
    [InlineData("light")]
    [InlineData("dark")]
    public Task OpaqueFallbackPreservesThemeAndLayout(string theme) =>
        desktop.RunAsync(async shell =>
        {
            var app = (App)Avalonia.Application.Current!;
            shell.CancelSetup();
            await RenderPage<ServicesPage>(shell, capture: false);
            var home = Page<ServicesPage>(shell);
            var chrome = new[] { Find<Border>(shell, "TopChrome"), Find<Border>(shell, "TaskFooter") };
            var primary = ById<Button>(home, "StartAll");
            var nav = Find<Button>(shell, "ModelsNav");
            Control[] controls = [.. chrome, home, primary, nav, Find<Grid>(home, "ServicesGrid")];
            Rect[] Geometry() => controls.Select(c => new Rect(c.TranslatePoint(default, shell)!.Value, c.Bounds.Size)).ToArray();
            var original = Geometry();
            var variant = shell.ActualThemeVariant;
            Assert.All(chrome, surface => Assert.True(Assert.IsAssignableFrom<IBlurEffect>(surface.BackdropEffect).Radius > 0));
            try
            {
                app.SetGlassEnabled(false);
                await LayoutAsync(shell);
                Assert.Equal(variant, shell.ActualThemeVariant);
                Assert.Equal(original, Geometry());
                foreach (var surface in chrome)
                {
                    Assert.Null(surface.BackdropEffect);
                    var fill = Assert.IsAssignableFrom<ISolidColorBrush>(surface.Background);
                    Assert.Equal(byte.MaxValue, fill.Color.A);
                    Assert.Equal(1, fill.Opacity);
                }
                Assert.DoesNotContain(shell.GetVisualDescendants().OfType<GlassHighlight>(), light => light.IsEffectivelyVisible);
            }
            finally
            {
                app.SetGlassEnabled(true);
                await LayoutAsync(shell);
            }
            Assert.Equal(variant, shell.ActualThemeVariant);
            Assert.Equal(original, Geometry());
            Assert.True(Highlight(primary).IsEffectivelyVisible);
            Assert.True(Highlight(nav).IsEffectivelyVisible);
            Assert.All(chrome, surface => Assert.True(Assert.IsAssignableFrom<IBlurEffect>(surface.BackdropEffect).Radius > 0));
        }, theme: theme);
}
