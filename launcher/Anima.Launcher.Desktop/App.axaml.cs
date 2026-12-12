using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Markup.Xaml;

namespace Anima.Launcher;

public partial class App : Avalonia.Application
{
    internal static IServiceProvider Services { get; set; } = null!;
    internal static bool ForceShow { get; set; }
    internal static DesktopSession Shared => Shell.State;
    internal static MainWindow Shell { get; set; } = null!;
    private ResourceDictionary? materials;
    private bool glassEnabled;

    public override void Initialize()
    {
        AvaloniaXamlLoader.Load(this);
        ButtonMotion.Initialize();
        ProgressMotion.Initialize();
        RefreshMaterials();
        if (PlatformSettings is { } settings)
            settings.ColorValuesChanged += (_, _) => Dispatcher.UIThread.Post(RefreshMaterials);
    }

    internal void RefreshMaterials()
    {
        var highContrast = PlatformSettings?.GetColorValues().ContrastPreference == Avalonia.Platform.ColorContrastPreference.High;
        SetGlassEnabled(!highContrast && GlassPalette.TransparencyAllowed());
    }

    internal void SetGlassEnabled(bool enabled)
    {
        if (materials is not null && glassEnabled == enabled) return;
        var previous = materials;
        materials = GlassPalette.Create(enabled);
        glassEnabled = enabled;
        Resources.MergedDictionaries.Add(materials);
        if (previous is not null) Resources.MergedDictionaries.Remove(previous);
    }

    public override void OnFrameworkInitializationCompleted()
    {
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            desktop.MainWindow = new MainWindow(ForceShow);
        }
        base.OnFrameworkInitializationCompleted();
    }
}
