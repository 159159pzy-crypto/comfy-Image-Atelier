using System.Text.Json;
using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Media.Imaging;
using Avalonia.VisualTree;

namespace Anima.Launcher.DesktopTests;

// Opt in with ANIMA_UI_TEST_ARTIFACTS=1 or an absolute output directory.
// Each frame has a matching set of window-relative bounds in DIPs.
internal static class LayoutSnapshot
{
    internal static string? OutputDirectory => Environment.GetEnvironmentVariable("ANIMA_UI_TEST_ARTIFACTS") switch
    {
        null or "" or "0" => null,
        "1" => AppContext.BaseDirectory,
        var path when Path.IsPathFullyQualified(path) => path,
        _ => throw new ArgumentException("ANIMA_UI_TEST_ARTIFACTS must be 0, 1 or an absolute directory.")
    };

    private readonly record struct Bounds(double X, double Y, double Width, double Height);

    internal static void Save(string directory, MainWindow shell, LauncherPage page, Bitmap frame)
    {
        Directory.CreateDirectory(directory);
        var name = FormattableString.Invariant(
            $"{page.GetType().Name}-{shell.Bounds.Width}x{shell.Bounds.Height}-{shell.RenderScaling * 100:0}-{shell.ActualThemeVariant}");
        var file = Path.Combine(directory, name);
        var controls = new SortedDictionary<string, Bounds>(StringComparer.Ordinal);
        foreach (var control in shell.GetVisualDescendants().OfType<Control>())
        {
            if (!control.IsEffectivelyVisible || control.Bounds.Width <= 0 || control.Bounds.Height <= 0) continue;
            // Include public automation IDs and local XAML names, avoiding repeated template parts.
            var key = AutomationProperties.GetAutomationId(control);
            if (key is null && control.Name is { } localName &&
                (shell.FindControl<Control>(localName) == control || page.FindControl<Control>(localName) == control))
                key = localName;
            if (key is null) continue;
            var p = control.TranslatePoint(default, shell)!.Value;
            controls.Add(key, new(p.X, p.Y, control.Bounds.Width, control.Bounds.Height));
        }
        Assert.Contains("ContentFrame", controls.Keys);
        frame.Save(file + ".png", PngBitmapEncoderOptions.Default);
        File.WriteAllText(file + ".json", JsonSerializer.Serialize(controls, new JsonSerializerOptions { WriteIndented = true }));
    }
}
