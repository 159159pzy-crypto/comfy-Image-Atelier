using Anima.Launcher.Core;

internal static class OfflineUpdateTests
{
    public static async Task<int> Run(string work, RuntimeManifest manifest)
    {
        var state = Directory.CreateDirectory(Path.Combine(work, "offline-update")).FullName;
        var versions = Path.Combine(state, "versions");
        var app = Path.Combine(versions, "2.0.0-0123456789abcdef", "app-0123456789abcdef");
        var package = Directory.CreateDirectory(Path.Combine(app, "anima_webui")).FullName;
        File.WriteAllText(Path.Combine(app, "run.py"), "# synthetic workbench");
        File.WriteAllText(Path.Combine(package, "generation_environment.py"), "# supports local-only");
        File.WriteAllText(Path.Combine(package, "data_pair.py"), "# supports paired data");
        var services = new ServiceManager(state, _ => { });
        var candidate = new LauncherConfig
        {
            AppRoot = app, DataDir = Path.Combine(state, "data"), Python = Path.Combine(state, "python.exe"),
            ComfyRoot = "", SetupComplete = true
        };
        var config = RuntimePolicies.NormalizeUpdateConfig(candidate, state);
        config.Validate();
        if (!RuntimePolicies.CanApplyBundledSoftwareUpdate(config, versions, workbenchWasRunning: true))
            throw new IOException("A running, bundled standalone workbench must remain updatable.");
        // No listener, interpreter, installer or external plug-in is required to prepare this command.
        manifest = manifest with { Nodes = [new Repository("fixture", "", "", [])] };
        var removed = config.Clone();
        removed.ComfyRoot = Path.Combine(state, "removed");
        removed.ExternalEnvironmentMode = "readOnly";
        foreach (var target in new[] { config, removed })
        {
            var (args, environment) = await services.UpdateWorkbenchLaunchAsync(target, manifest, default);
            if (args.Count(arg => arg == "--local-only") != 1 || args.Contains("--resource-paths")
                || args.Contains("--anima-tools-dir") || args.Contains("--comfy-root") || args.Contains("--comfy-pid")
                || args.Contains("--comfy-started") || !args.Contains(config.DataDir)
                || environment.GetValueOrDefault("PYTHONNOUSERSITE") != "1" || environment.GetValueOrDefault("PYTHONPATH") != "")
                throw new IOException("The updated standalone workbench requires the same isolated local launch.");
        }
        var legacy = removed.Clone();
        legacy.AppRoot = Directory.CreateDirectory(Path.Combine(state, "legacy")).FullName;
        File.WriteAllText(Path.Combine(legacy.AppRoot, "run.py"), "# no local-only capability");
        var previous = await services.UpdateWorkbenchLaunchAsync(legacy, manifest, default);
        if (previous.Args.Contains("--local-only") || !previous.Args.Contains(ExternalWorkbench.ResourceBindingsFile(state, legacy))
            || Directory.Exists(removed.ComfyRoot) || Directory.Exists(config.DataDir))
            throw new IOException("Legacy arguments or source directories were changed.");
        return 3;
    }
}
