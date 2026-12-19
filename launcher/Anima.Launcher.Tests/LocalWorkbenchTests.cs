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
        await CheckSwitchChoicesAsync(Check);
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
            Check(!foreign.Pending(), $"managed local access never probes the generation listener at {foreign.LocalEndpoint}");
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
            Check(!foreign.Pending(), $"reopening a local workbench never probes {foreign.LocalEndpoint}");
            var editor = PromptEditorStore.ForWorkbench(config);
            editor.Save(new() { MaxResults = 8 });
            var assistant = new AssistantConfiguration(config);
            await assistant.Update(doc => doc.ExpandPrompts.Add("first", new("test", "sample", "")), default);
            Check(editor.ReadSettings().MaxResults == 8 && (await assistant.Read(default)).ExpandPrompts.ContainsKey("first"),
                "a running workbench releases the handover lock for both desktop editors");
            var viewer = new ServiceManager(state, Console.WriteLine);
            var access = await viewer.InspectWorkbenchAsync(config, manifest, default);
            Check(access.InstanceId == first.InstanceId && !access.HasShutdownControl && !access.CanShutdown,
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
            Check(!foreign.Pending(), $"local access never probes the generation listener at {foreign.LocalEndpoint}");
            Check(!Directory.Exists(config.ComfyRoot), "local access does not create the missing generation environment");
            Check(!File.Exists(ExternalWorkbench.ResourceBindingsFile(state, config)), "local access does not recreate resource mappings");

            foreign.Stop();
            var source = Path.Combine(state, "fixture-comfy");
            Directory.CreateDirectory(Path.Combine(source, "output"));
            InstallControlledPeer(repository, source);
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
                await CheckBusyReadAsync(services, config, manifest, online.InstanceId, Check);
                await services.StartWebUI(config, manifest, default);
                Check((await services.InspectWorkbenchAsync(config, manifest, default)).InstanceId == online.InstanceId,
                    "a second connected launch does not replace a healthy writer");
                Check(!child.HasExited && services.RunningOwned().All(record => record.Role == "WebUI"),
                    "a pre-existing generation listener never becomes launcher-owned");
                await CheckEnvironmentSwitchAsync(repository, state, services, config, manifest, testPython, child, Check);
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
            // Older workbenches identify only the history side of a pair.
            if (health.TryGetProperty("creative_id", out var creative))
                await CheckCreativeOnlyAsync(services, config, manifest, creative.GetString(), Check);
        }
        finally
        {
            // Only process handles created by this isolated fixture can be present.
            if (services.RunningOwned().Length > 0) await services.StopOwnedAsync();
        }
        return passed;
    }

    private static void InstallControlledPeer(string repository, string source)
    {
        File.Copy(Path.Combine(repository, "tests", "fixtures", "workbench_environment.py"), Path.Combine(source, "peer.py"));
        File.WriteAllText(Path.Combine(source, "main.py"), """
            import sys
            import time
            from http.server import ThreadingHTTPServer
            from peer import Handler, root

            class HeldRead(Handler):
                def do_GET(self):
                    if self.path.startswith("/object_info") and (root / "hold").exists():
                        (root / "reading").touch()
                        deadline = time.monotonic() + 30
                        while (root / "hold").exists() and time.monotonic() < deadline:
                            time.sleep(0.02)
                    super().do_GET()

            server = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[-1])), HeldRead)
            (root / "port").write_text(str(server.server_port))
            server.serve_forever()
            """);
    }

    private static async Task CheckBusyReadAsync(ServiceManager services, LauncherConfig config, RuntimeManifest manifest,
        string instance, Action<bool, string> check)
    {
        var hold = Path.Combine(config.ComfyRoot, "hold");
        var reading = Path.Combine(config.ComfyRoot, "reading");
        using var http = new HttpClient(new HttpClientHandler { UseProxy = false });
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(25));
        File.WriteAllText(hold, "");
        var read = http.GetAsync(config.WebUrl + "/api/resources?refresh=1", deadline.Token);
        try
        {
            while (!File.Exists(reading) && !read.IsCompleted) await Task.Delay(20, deadline.Token);
            check(File.Exists(reading), "resource refresh reached the controlled peer");
            var busy = await services.InspectWorkbenchAsync(config, manifest, deadline.Token);
            check(busy.InstanceId == instance && busy.HasShutdownControl && !busy.CanShutdown,
                "an active resource read preserves the owner's identity without granting idle shutdown");
            check(await services.StopWorkbenchWhenIdleAsync(config, deadline.Token) == IdleShutdownResult.Busy
                && services.IsOwnedRunning("WebUI") && !read.IsCompleted,
                "an active read prevents idle shutdown without losing the owned writer");
        }
        finally
        {
            File.Delete(hold);
            using var response = await read;
            response.EnsureSuccessStatusCode();
        }
        var idle = await services.InspectWorkbenchAsync(config, manifest, deadline.Token);
        check(idle.InstanceId == instance && idle.CanShutdown, "the same instance regains idle shutdown after the read");
    }

    private static async Task CheckCreativeOnlyAsync(ServiceManager services, LauncherConfig config, RuntimeManifest manifest,
        string? creative, Action<bool, string> check)
    {
        var current = WorkbenchDataPair.ActiveDirectory(config);
        var marker = Path.Combine(current, ".history.sqlite3.atelier");
        var backup = Path.Combine(config.DataDir, "saved-history-marker");
        File.Move(marker, backup);
        try
        {
            var access = await services.StartLocalWorkbenchAsync(config, manifest, default);
            var proof = (await ServiceManager.Json(config.WebUrl + "/api/launcher-health"))!.Value;
            check(!access.LocalRead && !access.LocalWrite && !access.CanGenerate && access.CanShutdown
                && proof.GetProperty("library_id").ValueKind == JsonValueKind.Null
                && creative is not null && proof.GetProperty("creative_id").GetString() == creative
                && proof.GetProperty("capabilities").GetProperty("creative_read").GetBoolean(),
                "the activated creative store identifies the live workbench without recreating history");
            try { PromptEditorStore.ForWorkbench(config); check(false, "creative-only health authorized desktop writes"); }
            catch (InvalidDataException) { check(!File.Exists(marker), "desktop writes still require a verified history marker"); }
            check(await services.StopWorkbenchWhenIdleAsync(config, default) == IdleShutdownResult.Stopped,
                "the identified creative-only workbench can stop when idle");
        }
        finally
        {
            if (!services.IsOwnedRunning("WebUI") && !File.Exists(marker)) File.Move(backup, marker);
        }
    }

    private static async Task CheckSwitchChoicesAsync(Action<bool, string> check)
    {
        var replies = new Queue<JsonElement>();
        var sent = new List<(string Action, string? Attempt)>();
        var choices = new List<bool>();
        var decision = SwitchDecision.StopCurrent;
        var plan = new WorkbenchSwitch(new LauncherConfig(), (_, canStop) =>
        {
            choices.Add(canStop);
            return Task.FromResult(decision);
        }, _ => { });
        JsonElement Reply(string status, string? attempt = null, string id = "ticket", string peer = "server") =>
            JsonSerializer.SerializeToElement(new { status, attempt_id = attempt, instance_id = peer, switch_id = id, message = status });
        async Task Run(params JsonElement[] steps)
        {
            sent.Clear();
            choices.Clear();
            replies.Clear();
            foreach (var step in steps) replies.Enqueue(step);
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            await ServiceManager.AwaitFrozenWriterAsync(plan, "server", "ticket", (action, attempt, _) =>
            {
                sent.Add((action, attempt));
                return Task.FromResult(replies.Dequeue());
            }, timeout.Token);
        }
        await Run(Reply("waiting", "a"), Reply("unknown"), Reply("ready"));
        check(sent.SequenceEqual([("wait", (string?)null), ("stop", "a"), ("wait", null)])
              && choices.SequenceEqual([true, false]) && replies.Count == 0,
            "only the displayed attempt can be stopped, unknown is never a shutdown acknowledgement");
        decision = SwitchDecision.Wait;
        await Run(Reply("waiting", "a"), Reply("ready"));
        check(sent.All(s => s == ("wait", null)) && choices.SequenceEqual([true]) && replies.Count == 0,
            "waiting to switch never sends stop");
        foreach (var wrong in new[] { Reply("ready", id: "different"), Reply("ready", peer: "different") })
        {
            try { await Run(wrong); throw new Exception("accepted a foreign switch acknowledgement"); }
            catch (IdleShutdownException) { check(sent.Count == 1, "wrong instance or switch fails closed"); }
        }
        decision = SwitchDecision.StopCurrent;
        try { await Run(Reply("waiting", "a"), Reply("waiting", "b")); throw new Exception("retargeted stop"); }
        catch (WorkbenchRecoveryException)
        {
            check(sent.Count == 2 && sent[^1] == ("stop", "a"), "a changed attempt never receives a second stop");
        }
        decision = SwitchDecision.Cancel;
        try { await Run(Reply("unknown")); throw new Exception("did not cancel"); }
        catch (SwitchCancelledException)
        {
            check(choices.SequenceEqual([false]) && sent.Count == 1, "unverified work offers wait or cancel only");
        }
    }

    private static async Task CheckEnvironmentSwitchAsync(string repository, string state, ServiceManager services,
        LauncherConfig config, RuntimeManifest manifest, string testPython, Process first, Action<bool, string> check)
    {
        var original = (await ServiceManager.Json(config.WebUrl + "/api/launcher-health"))!.Value;
        var second = config.Clone();
        var source = second.ComfyRoot = Path.Combine(state, "second-comfy");
        Directory.CreateDirectory(Path.Combine(source, "output"));
        File.Copy(Path.Combine(repository, "tests", "fixtures", "workbench_environment.py"), Path.Combine(source, "main.py"));
        File.WriteAllText(Path.Combine(source, "folder_paths.py"), "# controlled");
        var change = new WorkbenchSwitch(config.Clone(), (_, _) => throw new Exception("Idle writer should not need a stop choice."), Console.WriteLine);
        try
        {
            await services.StartWebUI(second, manifest, default, change);
            check(false, "the other process on the old port cannot become the selected listener");
        }
        catch (Exception error) when (error is PortConflictException or IOException or InvalidOperationException)
        {
            var live = (await ServiceManager.Json(config.WebUrl + "/api/launcher-health"))!.Value;
            check(live.GetProperty("instance_id").GetString() == original.GetProperty("instance_id").GetString()
                && live.GetProperty("switch_id").ValueKind == JsonValueKind.Null && !first.HasExited,
                "same-port substitution cancels the switch and leaves the original writer available");
        }
        var info = Commands.Info(testPython, ["-B", Path.Combine(source, "main.py"), "--models", "--port", "0"], source);
        using var other = Process.Start(info) ?? throw new IOException("Failed to start second controlled service.");
        try
        {
            using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(2));
            var marker = Path.Combine(source, "port");
            while (!File.Exists(marker) || !int.TryParse(await File.ReadAllTextAsync(marker, timeout.Token), out _))
            {
                if (other.HasExited) throw new IOException(await other.StandardError.ReadToEndAsync());
                await Task.Delay(50, timeout.Token);
            }
            second.ComfyPort = int.Parse(await File.ReadAllTextAsync(marker, timeout.Token));
            await services.StartWebUI(second, manifest, timeout.Token, change);
            var live = (await ServiceManager.Json(second.WebUrl + "/api/launcher-health", timeout.Token))!.Value;
            check(live.GetProperty("library_id").GetString() == original.GetProperty("library_id").GetString()
                && live.GetProperty("environment_id").GetString() != original.GetProperty("environment_id").GetString()
                && services.RunningOwned().Count(p => p.Role == "WebUI") == 1
                && (await services.InspectWorkbenchAsync(second, manifest, timeout.Token)).CanGenerate,
                "a verified second ComfyUI receives the only writer of the same library");
            await services.StartWebUI(config, manifest, timeout.Token, change with { Previous = second });
            var back = (await ServiceManager.Json(config.WebUrl + "/api/launcher-health", timeout.Token))!.Value;
            check(back.GetProperty("environment_id").GetString() == original.GetProperty("environment_id").GetString()
                && back.GetProperty("instance_id").GetString() != original.GetProperty("instance_id").GetString()
                && !first.HasExited && !other.HasExited && !File.Exists(Path.Combine(source, "sent"))
                && !File.Exists(Path.Combine(config.ComfyRoot, "sent")),
                "return to the original environment leaves both independent peers running and generates nothing");
        }
        finally
        {
            if (!other.HasExited) other.Kill(entireProcessTree: true);
            await other.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(10));
        }
    }
}
