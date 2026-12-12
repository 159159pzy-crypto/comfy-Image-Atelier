using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.Primitives;
using Avalonia.Headless;
using Avalonia.Input;
using Avalonia.Media;
using Avalonia.Media.Imaging;
using Avalonia.VisualTree;
using static Anima.Launcher.DesktopTests.DesktopFixture;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    private static ToggleButton RevealHeader(Expander expander) =>
        expander.GetVisualDescendants().OfType<ToggleButton>().Single(c => c.TemplatedParent == expander);
    private static ExpanderReveal Reveal(Expander expander) =>
        expander.GetVisualDescendants().OfType<ExpanderReveal>().Single(c => c.TemplatedParent == expander);

    // Headless MouseUp drains the dispatcher until idle. Route the same
    // pointer events directly to inspect and reverse an in-flight reveal.
    private static void ToggleHeader(MainWindow shell, ToggleButton header, Point point)
    {
        var pointer = new Pointer(1, PointerType.Mouse, true);
        header.RaiseEvent(new PointerPressedEventArgs(header, pointer, shell, point, 0,
            new PointerPointProperties(RawInputModifiers.LeftMouseButton, PointerUpdateKind.LeftButtonPressed), KeyModifiers.None, 1));
        header.RaiseEvent(new PointerReleasedEventArgs(header, pointer, shell, point, 1,
            new PointerPointProperties(RawInputModifiers.None, PointerUpdateKind.LeftButtonReleased), KeyModifiers.None, MouseButton.Left));
    }

    private static async Task AwaitReveal(MainWindow shell, ExpanderReveal reveal)
    {
        await WaitForUiAsync(shell, () =>
        {
            AvaloniaHeadlessPlatform.ForceRenderTimerTick();
            return !reveal.InMotion;
        });
        await LayoutAsync(shell);
    }

    [Theory]
    [InlineData("dark", 1.0)]
    [InlineData("light", 2.0)]
    public Task ExpanderChevronTracksTheHeaderAndRemainsClickable(string theme, double scale) =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = false;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            ById<TextBox>(page, "SettingsSearch").Text = "显存";
            await LayoutAsync(shell);
            var section = Find<TextBox>(page, "AdvancedArgumentsBox").GetVisualAncestors().OfType<Expander>().Single();
            var header = RevealHeader(section);
            var arrow = header.GetVisualDescendants().OfType<Avalonia.Controls.Shapes.Path>()
                .Single(p => p.Name == "ExpandCollapseChevron");
            var disc = Assert.IsType<Border>(arrow.GetVisualParent());
            Assert.Equal(new Size(32, 32), disc.Bounds.Size);
            Assert.Equal(new CornerRadius(16), disc.CornerRadius);
            Assert.Equal(PenLineCap.Round, arrow.StrokeLineCap);
            Assert.Equal(PenLineJoin.Round, arrow.StrokeJoin);
            Assert.True(section.IsExpanded);
            var expanded = disc.Background;
            var center = arrow.TranslatePoint(new Point(arrow.Bounds.Width / 2, arrow.Bounds.Height / 2), shell)!.Value;
            shell.MouseMove(center);
            await LayoutAsync(shell);
            Assert.True(header.IsPointerOver);
            Assert.NotEqual(expanded, disc.Background);
            if (LayoutSnapshot.OutputDirectory is { } output)
            {
                var directory = Directory.CreateDirectory(Path.Combine(output, "expanders"));
                using var frame = shell.CaptureRenderedFrame();
                Assert.NotNull(frame);
                frame.Save(Path.Combine(directory.FullName, $"expanded-{theme}.png"), PngBitmapEncoderOptions.Default);
            }
            var hovered = disc.Background;
            shell.MouseDown(center, MouseButton.Left);
            Assert.NotEqual(hovered, disc.Background);
            shell.MouseUp(center, MouseButton.Left);
            shell.MouseMove(default);
            await LayoutAsync(shell);
            Assert.False(section.IsExpanded);
            Assert.NotEqual(expanded, disc.Background);
            Assert.Equal(new CornerRadius(16), disc.CornerRadius);
        }, width: 860, height: 660, scaling: scale, theme: theme);

    [Fact]
    public Task ExpanderKeepsArgumentsDraftAndReversesWithoutJumping() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            ById<TextBox>(page, "SettingsSearch").Text = "显存";
            await RenderPage<SettingsPage>(shell, capture: false);
            var field = Find<TextBox>(page, "AdvancedArgumentsBox");
            var section = field.GetVisualAncestors().OfType<Expander>().Single();
            var header = RevealHeader(section);
            var reveal = Reveal(section);
            var arrow = header.GetVisualDescendants().OfType<Avalonia.Controls.Shapes.Path>()
                .Single(p => p.Name == "ExpandCollapseChevron");
            var angle = Assert.IsType<RotateTransform>(arrow.RenderTransform);
            Assert.True(section.IsExpanded);
            Assert.False(reveal.InMotion);
            Assert.Equal(180, angle.Angle);
            var cards = Assert.IsType<StackPanel>(section.Content).Children.OfType<Card>().ToArray();
            var naturalCard = cards[0].Bounds.Size;
            var expanded = reveal.Bounds.Height;
            var point = header.TranslatePoint(new Point(24, header.Bounds.Height / 2), shell)!.Value;
            void Toggle(Point p) => ToggleHeader(shell, header, p);

            Toggle(point);
            Assert.False(section.IsExpanded);
            Assert.True(reveal.InMotion);
            Assert.False(reveal.IsHitTestVisible);
            await AwaitReveal(shell, reveal);
            Assert.False(reveal.IsVisible);
            Assert.Equal(0, angle.Angle);
            using var frame = shell.CaptureRenderedFrame();
            Toggle(arrow.TranslatePoint(new Point(7, 3), shell)!.Value);
            Assert.True(section.IsExpanded);
            Assert.True(reveal.InMotion);
            Assert.All(cards.Take(3), c => Assert.Equal(.55, c.Opacity));
            Assert.Equal(1, cards[3].Opacity);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return reveal.Bounds.Height > 0 && reveal.Bounds.Height < expanded && cards[0].Opacity > cards[2].Opacity;
            });
            Assert.Equal(naturalCard, cards[0].Bounds.Size);
            var shown = reveal.Bounds.Height;
            var degrees = angle.Angle;
            Assert.InRange(degrees, .001, 179.999);
            Toggle(point);
            Assert.False(section.IsExpanded);
            Assert.Equal(shown, reveal.Bounds.Height);
            Assert.Equal(degrees, angle.Angle);
            Toggle(point);
            Assert.True(section.IsExpanded);
            field.Text = "--cpu";
            // Simulate an asynchronous preview adding wrapped lines midway through the reveal.
            Find<TextBox>(page, "ArgumentsPreviewBox").MinHeight = 300;
            await AwaitReveal(shell, reveal);
            Assert.Equal("--cpu", field.Text);
            Assert.Equal(180, angle.Angle);
            Assert.True(reveal.Bounds.Height > expanded);
            Assert.Equal(reveal.Child!.Bounds.Height, reveal.Bounds.Height);
            Assert.All(cards, c => { Assert.Equal(1, c.Opacity); Assert.Null(c.RenderTransform); });
        });

    [Fact]
    public Task ExpanderUsesImmediateKeyboardAutomationAndReducedMotionPaths() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            shell.CancelSetup();
            shell.GoToPage(4);
            await LayoutAsync(shell);
            var page = Page<SettingsPage>(shell);
            ById<TextBox>(page, "SettingsSearch").Text = "显存";
            await RenderPage<SettingsPage>(shell, capture: false);
            var field = Find<TextBox>(page, "AdvancedArgumentsBox");
            var section = field.GetVisualAncestors().OfType<Expander>().Single();
            var header = RevealHeader(section);
            var reveal = Reveal(section);
            Assert.True(header.Focus());
            shell.KeyPressQwerty(PhysicalKey.Space, RawInputModifiers.None);
            shell.KeyReleaseQwerty(PhysicalKey.Space, RawInputModifiers.None);
            Assert.False(section.IsExpanded);
            Assert.False(reveal.IsVisible);
            Assert.False(reveal.InMotion);
            section.IsExpanded = true;
            Assert.True(field.IsEffectivelyVisible);
            Assert.False(reveal.InMotion);
            MotionPreferences.TransitionsOverride = false;
            await PointerClickAsync(shell, header);
            Assert.False(section.IsExpanded);
            Assert.False(reveal.InMotion);
            Assert.False(field.IsEffectivelyVisible);
            Assert.True(header.IsFocused);
        });

    [Fact]
    public Task ExpanderFollowsAChangingTargetDuringNestedReveals() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            var welcome = Find<StackPanel>(Page<SetupPage>(shell), "WelcomePanel");
            var inner = new Expander { Header = "模型详情", Content = new Border { Height = 150 } };
            var preview = new Border { Height = 200 };
            var outer = new Expander { Header = "本地反推模型", Content = new StackPanel { Children = { inner, preview } } };
            welcome.Children.Insert(0, outer);
            await LayoutAsync(shell);
            using var frame = shell.CaptureRenderedFrame();
            var header = RevealHeader(outer);
            var reveal = Reveal(outer);
            var samples = new List<double>();
            reveal.PropertyChanged += (_, e) =>
            {
                if (!reveal.InMotion) return;
                if (e.Property.Name == "Timeline") preview.Height += 10;
                if (e.Property == Visual.BoundsProperty && reveal.Bounds.Height > 0)
                    samples.Add(reveal.Bounds.Height);
            };
            ToggleHeader(shell, header, header.TranslatePoint(new Point(24, 18), shell)!.Value);
            await WaitForUiAsync(shell, () =>
            {
                AvaloniaHeadlessPlatform.ForceRenderTimerTick();
                return reveal.Bounds.Height > 75;
            });
            var innerHeader = RevealHeader(inner);
            Assert.True(innerHeader.Focus(NavigationMethod.Pointer));
            ToggleHeader(shell, innerHeader, innerHeader.TranslatePoint(new Point(24, 18), shell)!.Value);
            Assert.True(inner.IsExpanded && Reveal(inner).InMotion && reveal.InMotion);
            var count = samples.Count;
            await AwaitReveal(shell, reveal);
            await AwaitReveal(shell, Reveal(inner));
            Assert.True(samples.Count > count + 1);
            Assert.Equal(samples.OrderBy(v => v), samples);
            Assert.Equal(reveal.Child!.Bounds.Height, reveal.Bounds.Height);
        });

    [Fact]
    public Task ExpanderNestedContentKeepsIndependentStateAndReleasesFocus() =>
        desktop.RunAsync(async shell =>
        {
            MotionPreferences.TransitionsOverride = true;
            var wizard = Page<SetupPage>(shell);
            var welcome = Find<StackPanel>(wizard, "WelcomePanel");
            var input = new TextBox { Text = "草稿" };
            var inner = new Expander { Header = "模型详情", Content = input };
            var outer = new Expander { Header = "本地反推模型", Content = inner, IsExpanded = true };
            welcome.Children.Insert(0, outer);
            await LayoutAsync(shell);
            Assert.True(outer.IsExpanded);
            Assert.False(inner.IsExpanded);
            var tall = Reveal(outer).Bounds.Height;
            await PointerClickAsync(shell, RevealHeader(inner));
            await AwaitReveal(shell, Reveal(inner));
            Assert.True(outer.IsExpanded);
            Assert.True(inner.IsExpanded);
            Assert.True(Reveal(outer).Bounds.Height > tall);
            Assert.True(input.Focus());
            outer.IsExpanded = false;
            Assert.True(RevealHeader(outer).IsFocused);
            Assert.False(input.IsEffectivelyVisible);
            outer.IsExpanded = true;
            await LayoutAsync(shell);
            Assert.True(input.IsEffectivelyVisible);
            Assert.True(inner.IsExpanded);
            Assert.Equal("草稿", input.Text);
        });
}
