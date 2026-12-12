using Anima.Launcher.Application;
using Anima.Launcher.Contracts;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Serilog;
using Serilog.Formatting.Json;

namespace Anima.Launcher.Infrastructure;

public static class LauncherRuntime
{
    public static IHost Build(string stateDirectory)
    {
        var builder = Host.CreateApplicationBuilder(new HostApplicationBuilderSettings
        {
            DisableDefaults = true,
            ContentRootPath = AppContext.BaseDirectory
        });
        var logPath = Path.Combine(Path.GetFullPath(stateDirectory), "logs", "launcher-tasks-.jsonl");
        var log = new LoggerConfiguration()
            .Filter.ByIncludingOnly(e => e.Properties.ContainsKey("TaskId"))
            .WriteTo.File(new JsonFormatter(), logPath, rollingInterval: RollingInterval.Day,
                fileSizeLimitBytes: 4 * 1024 * 1024, rollOnFileSizeLimit: true, retainedFileCountLimit: 7)
            .CreateLogger();
        builder.Logging.ClearProviders().AddSerilog(log, dispose: true);
        builder.Services.AddSingleton(_ => new LauncherCatalog(stateDirectory));
        builder.Services.AddSingleton<ILaunchPermissionStore>(sp => sp.GetRequiredService<LauncherCatalog>());
        builder.Services.AddSingleton<ILauncherTaskJournal>(sp => sp.GetRequiredService<LauncherCatalog>());
        builder.Services.AddHostedService<CatalogStartup>();
        builder.Services.AddSingleton<LauncherTaskQueue>();
        builder.Services.AddHostedService(sp => sp.GetRequiredService<LauncherTaskQueue>());
        return builder.Build();
    }

    private sealed class CatalogStartup(LauncherCatalog catalog) : IHostedService
    {
        public Task StartAsync(CancellationToken ct) => catalog.InitializeAsync(ct);
        public Task StopAsync(CancellationToken ct) => Task.CompletedTask;
    }
}
