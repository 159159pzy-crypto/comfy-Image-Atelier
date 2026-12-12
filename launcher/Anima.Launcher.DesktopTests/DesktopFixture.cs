using System.Text.Json;
using Anima.Launcher.Core;
using Anima.Launcher.Infrastructure;
using Anima.Launcher.Pages;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Headless;
using Avalonia.Threading;

[assembly: CollectionBehavior(DisableTestParallelization = true)]
[assembly: System.Runtime.Versioning.SupportedOSPlatform("windows")]

namespace Anima.Launcher.DesktopTests;

/// <summary>Real XAML, Skia, the application host and a disposable catalog. Never access an installed launcher.</summary>
public sealed class DesktopFixture : IAsyncDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-ui-");
    private readonly string? previous = Environment.GetEnvironmentVariable("ANIMA_LAUNCHER_HOME");
    private readonly HeadlessUnitTestSession session;

    public DesktopFixture()
    {
        Environment.SetEnvironmentVariable("ANIMA_LAUNCHER_HOME", sandbox.FullName);
        session = HeadlessUnitTestSession.StartNew(typeof(DesktopFixture));
    }

    public static AppBuilder BuildAvaloniaApp() => AppBuilder.Configure<App>().UseSkia()
        .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false });

    private static T Embedded<T>(string name)
    {
        using var stream = typeof(App).Assembly.GetManifestResourceStream("Anima.Launcher." + name);
        Assert.NotNull(stream);
        return JsonSerializer.Deserialize<T>(stream, JsonFile.Options)!;
    }

    internal Task RunAsync(Func<MainWindow, Task> test, int width = 1160, int height = 820,
        double scaling = 1, string theme = "light", Action? beforeOpen = null)
    {
        var token = TestContext.Current.CancellationToken;
        return session.Dispatch<bool>(async () =>
        {
            Assert.Equal(sandbox.FullName, Program.StateDir);
            foreach (var name in new[] { "launcher.json", "onboarding.json" })
                File.Delete(Path.Combine(sandbox.FullName, name));
            Program.AppRoot = sandbox.CreateSubdirectory("workbench").FullName;
            Program.Assets = sandbox.CreateSubdirectory("assets").FullName;
            Program.Runtime = Embedded<RuntimeManifest>("launcher-manifest.json");
            Program.Models = Embedded<ModelManifest>("model-manifest.json");
            Program.Sources = Embedded<SourceManifest>("source-profiles.json");
            Program.ModelProfiles = Embedded<ModelProfilesManifest>("model-profiles.json");
            using var host = LauncherRuntime.Build(Program.StateDir);
            await host.StartAsync(token);
            App.Services = host.Services;
            // Keep screenshots independent of the host's Windows transparency preference.
            // OpaqueFallbackPreservesThemeAndLayout exercises both palettes explicitly.
            ((App)Avalonia.Application.Current!).SetGlassEnabled(true);
            beforeOpen?.Invoke();
            var shell = new MainWindow(forceShow: true, startDesktopIntegration: false);
            try
            {
                shell.ApplyTheme(theme);
                shell.Width = width;
                shell.Height = height;
                shell.Show();
                shell.SetRenderScaling(scaling);
                await LayoutAsync(shell);
                await test(shell);
            }
            finally
            {
                MotionPreferences.TransitionsOverride = null;
                (shell.FindControl<ContentControl>("ContentFrame")?.Content as LauncherPage)?.Leave(typeof(MainWindow));
                shell.Close();
                shell.State.Dispose();
                await host.StopAsync(token);
            }
            return true;
        }, token);
    }

    internal static async Task LayoutAsync(Window shell)
    {
        await Dispatcher.UIThread.InvokeAsync(() => shell.UpdateLayout(), DispatcherPriority.Background);
    }

    public async ValueTask DisposeAsync()
    {
        await session.DisposeAsync();
        Environment.SetEnvironmentVariable("ANIMA_LAUNCHER_HOME", previous);
        sandbox.Delete(recursive: true);
    }
}
