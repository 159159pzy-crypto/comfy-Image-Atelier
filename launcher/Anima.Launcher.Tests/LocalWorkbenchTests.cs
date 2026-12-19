using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class LocalWorkbenchTests
{
    public static async Task<int> Run(string repository, string work, RuntimeManifest manifest)
    {
        var passed = 0;
        void Check(bool ok, string message)
        {
            if (!ok) throw new Exception("FAIL: " + message);
            Console.WriteLine("PASS: " + message);
            passed++;
        }
        var state = Directory.CreateDirectory(Path.Combine(work, "isolated-local")).FullName;
        using var foreign = new TcpListener(IPAddress.Loopback, 0);
        foreign.Start();
        using var web = new TcpListener(IPAddress.Loopback, 0);
        web.Start();
        var config = new LauncherConfig
        {
            AppRoot = repository, DataDir = Path.Combine(state, "data"),
            ComfyRoot = Path.Combine(state, "removed"), Python = Path.Combine(state, "removed", "python.exe"),
            ExternalEnvironmentMode = "readOnly", SetupComplete = true,
            ComfyPort = ((IPEndPoint)foreign.LocalEndpoint).Port, WebPort = ((IPEndPoint)web.LocalEndpoint).Port
        };
        var services = new ServiceManager(state, Console.WriteLine);
        var testPython = Commands.Find("python.exe") ?? throw new IOException("Test Python missing");
        var interpreter = ExternalWorkbench.ExpectedPython(config, manifest, state);
        var directory = Path.GetDirectoryName(Path.GetDirectoryName(interpreter))!;
        await Commands.Run(testPython, ["-I", "-m", "venv", "--without-pip", directory], state, null, default);
        var packages = await Commands.Run(testPython, ["-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], state, null, default);
        try
        {
            try { await services.StartLocalWorkbenchAsync(config, manifest, default); Check(false, "foreign port must not be reused"); }
            catch (PortConflictException ex) { Check(ex.Port == config.WebPort, "foreign port rejected before opening data"); }
            Check(!Directory.Exists(config.DataDir), "foreign service left the data directory untouched");
            web.Stop();
            try { await services.StartLocalWorkbenchAsync(config, manifest, default); Check(false, "missing receipt accepted"); }
            catch (IOException ex) { Check(ex.Message.Contains("独立工作台"), "offline start needs an existing matching runtime receipt"); }
            File.WriteAllText(Path.Combine(directory, ".workbench-ready"), ExternalWorkbench.EnvironmentIdentity(config, manifest));
            try { await services.StartLocalWorkbenchAsync(config, manifest, default); Check(false, "broken runtime accepted"); }
            catch (InvalidOperationException ex) { Check(ex.Message.Contains("依赖尚未就绪"), "missing dependencies have a repair hint"); }
            Check(!Directory.Exists(config.DataDir) && !Directory.Exists(config.ComfyRoot) && !foreign.Pending()
                && !Directory.Exists(Path.Combine(state, "workbench-runtime", "cache")),
                "offline dependency failure does not provision packages, connect, create data or recreate the old installation");
            File.WriteAllText(Path.Combine(directory, "Lib", "site-packages", "fixture.pth"), packages.Trim() + Environment.NewLine);
            var managed = config.Clone();
            managed.ManagedComfy = true;
            managed.ExternalEnvironmentMode = null;
            managed.Python = Path.Combine(config.ComfyRoot, ".venv", "Scripts", "python.exe");
            foreach (var installed in new[] { false, true })
            {
                managed.SetupComplete = installed;
                Check(ExternalWorkbench.UsesIsolatedRuntime(managed)
                    && await ExternalWorkbench.LocalPythonAsync(managed, manifest, state, default) == interpreter,
                    $"managed startup selects a prepared workbench outside the ComfyUI venv (existing={installed})");
            }
            var managedLocal = await services.StartLocalWorkbenchAsync(managed, manifest, default);
            Check(managedLocal.LocalOnly && managedLocal.LocalRead && !managedLocal.CanGenerate
                && services.RunningOwned().Single().Executable == interpreter,
                "an installed managed workbench still starts when the generation installation has been removed");
            Check(await services.StopWorkbenchWhenIdleAsync(managed, default) == IdleShutdownResult.Stopped,
                "managed standalone startup preserves idle shutdown");
            var first = await services.StartLocalWorkbenchAsync(config, manifest, default);
            Check(first is { LocalRead: true, LocalWrite: true, Online: false, CanGenerate: false, CanShutdown: true },
                "standalone local workbench uses only the prepared runtime when the old directory is missing");
            var second = await services.StartLocalWorkbenchAsync(config, manifest, default);
            Check(first.InstanceId == second.InstanceId && services.RunningOwned().Length == 1,
                "two opens share the verified writer and process incarnation");
            var viewer = new ServiceManager(state, Console.WriteLine);
            var access = await viewer.InspectWorkbenchAsync(config, manifest, default);
            Check(access.InstanceId == first.InstanceId && !access.CanShutdown,
                "a second viewer can reuse the workbench without inheriting shutdown rights");
            var health = (await ServiceManager.Json(config.WebUrl + "/api/launcher-health"))!.Value;
            var changed = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(health)!;
            changed.Remove("capabilities");
            Check(!ServiceManager.IsOurWebUi(JsonSerializer.SerializeToElement(changed), config),
                "unknown capabilities do not authorize reuse of a current installation");
            changed = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(health)!;
            changed["library_id"] = JsonSerializer.SerializeToElement(Guid.NewGuid().ToString("N"));
            Check(!ServiceManager.IsOurWebUi(JsonSerializer.SerializeToElement(changed), config),
                "a different library at the same data path is rejected");
            var unrelated = config.Clone();
            unrelated.DataDir = Path.Combine(state, "other-data");
            var owned = services.RunningOwned();
            await services.StopStartedServicesAsync(config, []);
            Check(services.IsOwnedRunning("WebUI"), "setup cleanup leaves a previous writer running");
            try { await services.StopStartedServicesAsync(unrelated, owned); Check(false, "mismatched setup cleanup accepted"); }
            catch (IdleShutdownException)
            {
                Check(services.IsOwnedRunning("WebUI"), "setup cleanup also requires a verified library and idle writer");
            }
            try { await services.StopOwnedServicesWhenIdleAsync(unrelated, default); Check(false, "mismatched tray stop accepted"); }
            catch (IdleShutdownException)
            {
                Check(services.IsOwnedRunning("WebUI") && (await services.InspectWorkbenchAsync(config, manifest, default)).CanShutdown,
                    "stop-and-exit cannot kill an owned process with unverified data");
            }
            var stopped = await services.StopWorkbenchWhenIdleAsync(config, default);
            Check(stopped == IdleShutdownResult.Stopped && services.RunningOwned().Length == 0,
                "authenticated idle stop also works for source checkouts");
            Check(!foreign.Pending() && !Directory.Exists(config.ComfyRoot)
                && !File.Exists(ExternalWorkbench.ResourceBindingsFile(state, config)),
                "local access never probes, creates or repairs a missing generation environment or mapping");

            foreign.Stop();
            var source = Path.Combine(state, "fixture-comfy");
            Directory.CreateDirectory(Path.Combine(source, "output"));
            File.Copy(Path.Combine(repository, "tests", "fixtures", "workbench_environment.py"), Path.Combine(source, "main.py"));
            File.WriteAllText(Path.Combine(source, "folder_paths.py"), "# controlled");
            config.ComfyRoot = source;
            config.Python = testPython;
            var info = Commands.Info(testPython, ["-B", Path.Combine(source, "main.py"), "--models", "--port", config.ComfyPort.ToString()], source);
            using var child = Process.Start(info) ?? throw new IOException("Failed to start controlled generation service.");
            try
            {
                var marker = Path.Combine(source, "port");
                using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
                while (!File.Exists(marker))
                {
                    if (child.HasExited) throw new IOException(await child.StandardError.ReadToEndAsync());
                    await Task.Delay(50, timeout.Token);
                }
                var local = await services.StartLocalWorkbenchAsync(config, manifest, default);
                Check(local.LocalOnly && !local.Online, "explicit local start ignores even an available ComfyUI");
                await services.StartWebUI(config, manifest, default);
                var online = await services.InspectWorkbenchAsync(config, manifest, default);
                Check(online.Online && online.CanGenerate && online.CanShutdown && online.InstanceId != local.InstanceId,
                    "one-click verifies the selected listener and changes an idle local writer into a connected one");
                await services.StartWebUI(config, manifest, default);
                Check((await services.InspectWorkbenchAsync(config, manifest, default)).InstanceId == online.InstanceId,
                    "a second connected launch does not replace a healthy writer");
                Check(!child.HasExited && services.RunningOwned().All(record => record.Role == "WebUI"),
                    "a pre-existing generation listener never becomes launcher-owned");
            }
            finally
            {
                if (!child.HasExited) child.Kill(entireProcessTree: true);
                await child.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(10));
            }
            var disconnected = await services.InspectWorkbenchAsync(config, manifest, default);
            Check(disconnected.LocalRead && disconnected.LocalWrite && !disconnected.Online && !disconnected.CanGenerate,
                "a stopped generation process leaves local browsing and editing available");
            await services.StopOwnedServicesWhenIdleAsync(config, default);
            Check(!services.IsOwnedRunning("WebUI") && !await ServiceManager.PortOpen(config.WebPort, default),
                "the disconnected workbench can still stop safely");
        }
        finally
        {
            // Only process handles created by this isolated fixture can be present.
            if (services.RunningOwned().Length > 0) await services.StopOwnedAsync();
        }
        return passed;
    }
}
