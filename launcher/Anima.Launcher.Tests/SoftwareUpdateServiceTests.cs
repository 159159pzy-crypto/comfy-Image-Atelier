using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;

internal static class SoftwareUpdateServiceTests
{
    // Run with the repository test Python (including the workbench dependencies) on PATH.
    public static async Task<int> DataPair(string repository, string work, RuntimeManifest manifest)
    {
        var python = Commands.Find("python.exe") ?? throw new IOException("Workbench test Python is required.");
        var versions = Directory.CreateDirectory(Path.Combine(work, "versions")).FullName;
        var data = Directory.CreateDirectory(Path.Combine(work, "data")).FullName;
        var old = new LauncherConfig
        {
            AppRoot = Directory.CreateDirectory(Path.Combine(versions, "old")).FullName,
            DataDir = data, Python = python, ComfyRoot = Directory.CreateDirectory(Path.Combine(work, "comfy")).FullName,
            WebPort = FreePort(), ComfyPort = FreePort(), SetupComplete = true
        };
        File.WriteAllText(Path.Combine(old.AppRoot, "run.py"),
            "from pathlib import Path\nPath('should-never-start').touch()\nraise SystemExit(111)");
        var next = old.Clone();
        next.AppRoot = repository;
        var services = new ServiceManager(work, _ => { });
        var marker = Path.Combine(data, ".atelier-pairs", "pair.json");
        var passed = 0;
        void Check(bool ok, string message)
        {
            if (!ok) throw new Exception("FAIL: " + message);
            Console.WriteLine("PASS: " + message); passed++;
        }
        async Task Switch(LauncherConfig previous, LauncherConfig target) =>
            await services.SwitchWorkbenchWhenIdleAsync(previous, target, manifest, versions, false);
        using (new WorkbenchDataPair.SettingsDirectory(old, "prompt-editor").BeginWrite(".writer-lock"))
        {
            try { await Switch(old, next); Check(false, "first conversion overlapped a cold desktop write"); }
            catch (IOException) { passed++; }
        }
        Check(!File.Exists(marker) && !File.Exists(Path.Combine(data, ".atelier.lock")),
            "a pre-pair desktop save leaves no new service lock and the rejected switch never published");
        var path = Path.Combine(data, "history.sqlite3");
        await File.WriteAllTextAsync(path, "damaged customer file");
        try { await Switch(old, next); Check(false, "a stopped update must not silently accept a corrupt library"); }
        catch (IOException) { }
        Check(!File.Exists(marker) && File.ReadAllText(path) == "damaged customer file", "failed conversion leaves original intact");
        File.Delete(path);
        var originalEditor = PromptEditorStore.ForWorkbench(old);
        originalEditor.Save(new() { MaxResults = 4 });
        const string interrupt = """
            import os, sys
            from pathlib import Path
            from anima_webui import data_pair
            from anima_webui.workbench_directory import directory_writer
            publish = data_pair._write
            def stop_after_pointer(path, record):
                publish(path, record)
                if path.name == "pair.json":
                    os._exit(91)
            data_pair._write = stop_after_pointer
            with directory_writer(Path(sys.argv[1])) as root, data_pair.paired_directory(root):
                os._exit(92)
            """;
        try
        {
            await Commands.Run(python, ["-B", "-c", interrupt, data], repository, null, default);
            Check(false, "the first publication must be interrupted");
        }
        catch (CommandFailureException error) when (error.ExitCode == 91) { }
        try { PromptEditorStore.ForWorkbench(next).Save(new()); Check(false, "edited uncommitted copy"); }
        catch (InvalidDataException) { passed++; }
        try { await new AssistantConfiguration(next).Update(_ => { }, default); Check(false, "created uncommitted AI config"); }
        catch (InvalidDataException) { passed++; }
        try { originalEditor.Save(new()); Check(false, "stale editor changed original"); }
        catch (InvalidDataException) { passed++; }
        await Switch(old, next);
        var state = JsonFile.Read<System.Text.Json.JsonElement>(marker);
        var current = Path.Combine(data, ".atelier-pairs", state.GetProperty("slot").GetString()!, "current");
        Check(state.GetProperty("active").GetString() == "current" && File.Exists(Path.Combine(current, "history.sqlite3"))
            && !File.Exists(path), "a stopped update prepares a verified workbench copy before publishing");
        var mixed = old.Clone();
        mixed.DataDir = current;
        try { ServiceManager.WebUiArguments(mixed, "", new Dictionary<string, string>()); Check(false, "no managed path to old code"); }
        catch (InvalidDataException) { passed++; }
        try { ServiceManager.WebUiArguments(old, "", new Dictionary<string, string>()); Check(false, "old start before rollback"); }
        catch (InvalidDataException) { passed++; }
        File.WriteAllText(Path.Combine(current, "increment"), "new-only");
        Check(PromptEditorStore.ForWorkbench(next).ReadSettings().MaxResults == 4, "old editor preferences copied");
        var editor = PromptEditorStore.ForWorkbench(next);
        var assistant = new AssistantConfiguration(next);
        editor.Save(new() { MaxResults = 9 });
        await assistant.Update(doc => doc.ExpandPrompts.Add("test", new("test", "sample", "")), default);
        Check(File.Exists(Path.Combine(current, "ai", "config.json")) && !File.Exists(Path.Combine(data, "ai", "config.json")),
            "assistant settings follow the same copy as the workbench");
        using (new WorkbenchDataPair.SettingsDirectory(next, "prompt-editor").BeginWrite(".writer-lock"))
        {
            try { await Switch(next, old); Check(false, "rollback entered an active desktop edit"); }
            catch (IOException error) when (error.Message.Contains("保存")) { passed++; }
        }
        await Switch(next, old);
        var csv = Path.Combine(work, "delayed-import.csv");
        File.WriteAllText(csv, "tag,zh\nsky,天空\n");
        try { editor.Import(csv, "translations"); Check(false, "stale import reached inactive folder"); }
        catch (InvalidDataException) { passed++; }
        try { await assistant.Update(doc => doc.ExpandPrompts.Clear(), default); Check(false, "stale AI edit reached inactive folder"); }
        catch (InvalidDataException) { passed++; }
        Check(PromptEditorStore.ForWorkbench(old).ReadSettings().MaxResults == 4, "old preferences isolated on rollback");
        Check(JsonFile.Read<System.Text.Json.JsonElement>(marker).GetProperty("active").GetString() == "legacy"
            && !File.Exists(Path.Combine(old.AppRoot, "should-never-start")), "rollback uses new verifier without probing the old executable");
        var args = ServiceManager.WebUiArguments(old, "", new Dictionary<string, string>());
        Check(args[args.IndexOf("--data-dir") + 1] == data, "legacy receives only the original location");
        await Switch(old, next);
        Check(PromptEditorStore.ForWorkbench(next).ReadSettings().MaxResults == 9, "new preferences available on return");
        Check((await assistant.Read(default)).ExpandPrompts.ContainsKey("test") && editor.Dictionaries().Count == 0,
            "interrupted activation and delayed edits leave both sides fit for rollback and return");
        Check(File.ReadAllText(Path.Combine(current, "increment")) == "new-only" &&
              JsonFile.Read<System.Text.Json.JsonElement>(marker).GetProperty("slot").GetString() == state.GetProperty("slot").GetString(),
              "returning to the new program preserves its increments");
        passed += await PackagePairRecoveryTests.Run(work, old, next, manifest, marker, current);
        return passed;
    }

    public static async Task<int> Run(string work, RuntimeManifest manifest)
    {
        var python = Commands.Find("python.exe") ?? throw new IOException("Python is required for software-update service fixtures.");
        var root = Path.Combine(work, "software-update-services");
        var versions = Path.Combine(root, "versions");
        var comfy = Path.Combine(root, "stopped-comfy");
        Directory.CreateDirectory(comfy);
        var startedMarker = Path.Combine(comfy, "comfy-was-started.txt");
        File.WriteAllText(Path.Combine(comfy, "main.py"), "from pathlib import Path\nPath(__file__).with_name('comfy-was-started.txt').write_text('unexpected start')\n");
        var passed = WebUiOwnershipTests.Run(work);
        void Check(bool ok, string message)
        {
            if (!ok) throw new Exception("FAIL: " + message);
            passed++;
            Console.WriteLine("PASS: " + message);
        }
        var previous = new LauncherConfig
        {
            AppRoot = Path.Combine(versions, "old"), DataDir = Path.Combine(root, "data"), ComfyRoot = comfy,
            Python = python, WebPort = FreePort(), ComfyPort = FreePort(), SetupComplete = true,
        };
        while (previous.WebPort == previous.ComfyPort) previous.ComfyPort = FreePort();
        WriteWorkbench(previous.AppRoot, failStatus: false);
        var target = previous.Clone(); target.AppRoot = Path.Combine(versions, "new");
        WriteWorkbench(target.AppRoot, failStatus: false);
        var runtime = manifest with { Nodes = [] };
        var services = new ServiceManager(root, _ => { });
        try
        {
            var webLog = Path.Combine(Directory.CreateDirectory(Path.Combine(root, "logs")).FullName, "WebUI.log");
            File.WriteAllText(webLog, "earlier diagnostics");
            using (File.Open(webLog, FileMode.Open, FileAccess.Read, FileShare.None))
                await services.StartWebUIForSoftwareUpdateAsync(previous, runtime, default);
            var actualLog = ServiceManager.ReadLastServiceLog(root, "WebUI");
            Check(actualLog is not null && actualLog.Path != webLog && File.Exists(actualLog.Path)
                && File.ReadAllText(webLog) == "earlier diagnostics",
                "a locked WebUI log preserves earlier diagnostics and still starts the verified workbench");
            var original = JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).Single();
            Check(!File.Exists(startedMarker) && !await ServiceManager.PortOpen(previous.ComfyPort)
                && services.IsOwnedRunning("WebUI") && !services.IsOwnedRunning("ComfyUI"),
                "update-only startup restores an offline workbench without starting stopped ComfyUI");
            await services.SwitchWorkbenchWhenIdleAsync(previous, target, runtime, versions, true);
            var health = await ServiceManager.Json(target.WebUrl + "/api/launcher-health");
            Check(!LauncherUpdateStore.IsRunning(original) && ServiceManager.IsOurWebUi(health, target)
                && !File.Exists(startedMarker) && !await ServiceManager.PortOpen(target.ComfyPort),
                "full workbench switch safely replaces only WebUI while stopped ComfyUI remains stopped");
            Check(JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).All(p => p.Role == "WebUI"),
                "software update never registers a newly started ComfyUI process");
            Check(await services.TryStopWebUiWhenIdleAsync(target, versions) == IdleShutdownResult.Stopped,
                "updated offline workbench retains its token and can exit through the idle guard");

            var failing = target.Clone(); failing.AppRoot = Path.Combine(versions, "failed-status");
            WriteWorkbench(failing.AppRoot, failStatus: true);
            try
            {
                await services.StartWebUIForSoftwareUpdateAsync(failing, runtime, default);
                Check(false, "failed candidate status must reject startup");
            }
            catch (IOException)
            {
                Check(services.IsOwnedRunning("WebUI") && await ServiceManager.PortOpen(failing.WebPort),
                    "failed update startup preserves its live WebUI instead of force-killing it");
            }
            var owned = JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).Single();
            Check(!string.IsNullOrWhiteSpace(owned.ShutdownToken) && !File.Exists(startedMarker),
                "failed startup retains ownership and shutdown credentials without starting ComfyUI");
            Check(await services.StopNewWorkbenchWhenIdleAsync(failing, versions, [owned], default)
                == IdleShutdownResult.IdentityMismatch && services.IsOwnedRunning("WebUI"),
                "rollback cannot claim a pre-existing listener even with a valid shutdown token");
            var failedCandidateShutdown = await services.StopNewWorkbenchWhenIdleAsync(failing, versions, [], default);
            Check(failedCandidateShutdown == IdleShutdownResult.Stopped,
                $"a failed live candidate remains recoverable through authenticated idle shutdown ({failedCandidateShutdown})");

            // The bootstrap's generic command helper must also opt out of its
            // usual timeout/cancellation process-tree termination.
            var childPid = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            using var cancellation = new CancellationTokenSource();
            var command = Commands.Run(python, ["-c", "import os,time; print(os.getpid(),flush=True); time.sleep(30)"], root,
                line => { if (int.TryParse(line, out var id)) childPid.TrySetResult(id); }, cancellation.Token, terminateOnFailure: false);
            var pid = await childPid.Task.WaitAsync(TimeSpan.FromSeconds(10));
            using var bootstrap = Process.GetProcessById(pid);
            try
            {
                cancellation.Cancel();
                try { await command; Check(false, "update bootstrap cancellation must propagate"); }
                catch (OperationCanceledException) { Check(!bootstrap.HasExited, "update bootstrap cancellation preserves the process and its service descendants"); }
            }
            finally { if (!bootstrap.HasExited) bootstrap.Kill(true); await bootstrap.WaitForExitAsync(); }
        }
        finally
        {
            // Test-only emergency cleanup is confined to the exact identities
            // launched into this new fixture state, never production processes.
            var records = Path.Combine(root, "processes.json");
            if (File.Exists(records))
                foreach (var identity in JsonFile.Read<OwnedProcess[]>(records))
                    if (LauncherUpdateStore.IsRunning(identity))
                    {
                        using var process = Process.GetProcessById(identity.Pid);
                        process.Kill(true);
                        await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
                    }
        }
        passed += await RunVenv(work, manifest, python);
        return passed;
    }

    private static async Task<int> RunVenv(string work, RuntimeManifest manifest, string python)
    {
        var root = Path.Combine(work, "software-update-venv-services");
        var versions = Path.Combine(root, "versions");
        var venv = Path.Combine(root, "venv");
        Directory.CreateDirectory(root);
        await Commands.Run(python, ["-m", "venv", "--without-pip", venv], root, null, default, timeout: TimeSpan.FromSeconds(30));
        var previous = new LauncherConfig
        {
            AppRoot = Path.Combine(versions, "old"), DataDir = Path.Combine(root, "data"), ComfyRoot = Path.Combine(root, "stopped-comfy"),
            Python = Path.Combine(venv, "Scripts", "python.exe"), WebPort = FreePort(), ComfyPort = FreePort(), SetupComplete = true,
        };
        while (previous.WebPort == previous.ComfyPort) previous.ComfyPort = FreePort();
        Directory.CreateDirectory(previous.ComfyRoot);
        var startedMarker = Path.Combine(previous.ComfyRoot, "comfy-was-started.txt");
        File.WriteAllText(Path.Combine(previous.ComfyRoot, "main.py"), "from pathlib import Path\nPath(__file__).with_name('comfy-was-started.txt').write_text('unexpected start')\n");
        WriteWorkbench(previous.AppRoot, failStatus: false);
        var target = previous.Clone(); target.AppRoot = Path.Combine(versions, "new");
        WriteWorkbench(target.AppRoot, failStatus: false);
        var runtime = manifest with { Nodes = [] };
        var started = new List<OwnedProcess>();
        var passed = 0;
        void Check(bool ok, string message)
        {
            if (!ok) throw new Exception("FAIL: " + message);
            passed++; Console.WriteLine("PASS: " + message);
        }
        OwnedProcess Current() => JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).Single();
        try
        {
            var services = new ServiceManager(root, _ => { });
            await services.StartWebUIForSoftwareUpdateAsync(previous, runtime, default);
            var original = Current(); started.Add(original);
            var listener = await WindowsProcessInspection.FindLoopbackListenerAsync(previous.WebPort);
            Check(listener != original.Pid && await WindowsProcessInspection.FindParentProcessIdAsync(listener) == original.Pid,
                "real Windows venv workbench listens in a direct child of the persisted launcher PID");
            var recovered = new ServiceManager(root, _ => { }); recovered.RecoverOwned();
            Check(await recovered.TryStopWebUiWhenIdleAsync(previous, versions) == IdleShutdownResult.Stopped,
                "recovered venv ownership authorizes authenticated idle shutdown");
            Check(File.Exists(Path.Combine(previous.AppRoot, "shutdown-request.txt"))
                && JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).Length == 0,
                "venv idle shutdown uses its token and removes the exited parent ownership record");

            await recovered.StartWebUIForSoftwareUpdateAsync(previous, runtime, default);
            original = Current(); started.Add(original);
            await recovered.SwitchWorkbenchWhenIdleAsync(previous, target, runtime, versions, true);
            started.Add(Current());
            Check(!LauncherUpdateStore.IsRunning(original)
                && ServiceManager.IsOurWebUi(await ServiceManager.Json(target.WebUrl + "/api/launcher-health"), target)
                && !File.Exists(startedMarker) && !await ServiceManager.PortOpen(target.ComfyPort),
                "venv software update replaces only the workbench and keeps ComfyUI stopped");
            var restarted = new ServiceManager(root, _ => { }); restarted.RecoverOwned();
            Check(await restarted.TryStopWebUiAsync(target, versions)
                && File.Exists(Path.Combine(target.AppRoot, "shutdown-request.txt")),
                "ordinary venv shutdown uses recovered credentials instead of force-killing the listener");
            Check(JsonFile.Read<OwnedProcess[]>(Path.Combine(root, "processes.json")).Length == 0,
                "ordinary venv shutdown removes the persisted parent PID");

            var otherRoot = Path.Combine(root, "other-owner");
            var otherVenv = Path.Combine(root, "other-venv");
            await Commands.Run(python, ["-m", "venv", "--without-pip", otherVenv], root, null, default, timeout: TimeSpan.FromSeconds(30));
            var other = previous.Clone(); other.AppRoot = Path.Combine(versions, "other");
            other.Python = Path.Combine(otherVenv, "Scripts", "python.exe"); other.WebPort = FreePort();
            while (other.WebPort == previous.WebPort || other.WebPort == other.ComfyPort) other.WebPort = FreePort();
            WriteWorkbench(other.AppRoot, failStatus: false);
            File.Delete(Path.Combine(previous.AppRoot, "shutdown-request.txt"));
            await restarted.StartWebUIForSoftwareUpdateAsync(previous, runtime, default);
            var active = Current(); started.Add(active);
            var unrelated = new ServiceManager(otherRoot, _ => { });
            await unrelated.StartWebUIForSoftwareUpdateAsync(other, runtime, default);
            var unrelatedOwner = JsonFile.Read<OwnedProcess[]>(Path.Combine(otherRoot, "processes.json")).Single();
            started.Add(unrelatedOwner);
            Check(await unrelated.TryStopWebUiWhenIdleAsync(previous, versions) == IdleShutdownResult.MissingToken,
                "a different real venv using the same base Python cannot supply the target's token");
            Check(!await unrelated.TryStopWebUiAsync(previous, Path.Combine(root, "not-a-snapshot"))
                && !File.Exists(Path.Combine(previous.AppRoot, "shutdown-request.txt"))
                && LauncherUpdateStore.IsRunning(active) && LauncherUpdateStore.IsRunning(unrelatedOwner),
                "unrelated venv ownership neither authenticates nor bypasses ordinary snapshot checks");
            File.WriteAllText(Path.Combine(previous.AppRoot, "shutdown-mode.txt"), "busy");
            Check(await restarted.TryStopWebUiWhenIdleAsync(previous, versions) == IdleShutdownResult.Busy
                && LauncherUpdateStore.IsRunning(active), "a busy venv workbench is never force-stopped by idle shutdown");
            File.Delete(Path.Combine(previous.AppRoot, "shutdown-mode.txt"));
            Check(await restarted.TryStopWebUiWhenIdleAsync(previous, versions) == IdleShutdownResult.Stopped
                && await unrelated.TryStopWebUiWhenIdleAsync(other, versions) == IdleShutdownResult.Stopped,
                "each real venv can still shut down using only its own recovered ownership");
        }
        finally
        {
            // Include a service whose readiness failed after its ownership was saved.
            // These are the two fixture-only state roots created by this test.
            foreach (var directory in new[] { root, Path.Combine(root, "other-owner") })
            {
                var path = Path.Combine(directory, "processes.json");
                if (File.Exists(path)) started.AddRange(JsonFile.Read<OwnedProcess[]>(path));
            }
            foreach (var identity in started.Distinct())
                if (LauncherUpdateStore.IsRunning(identity))
                {
                    using var process = Process.GetProcessById(identity.Pid);
                    process.Kill(true); await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
                }
        }
        return passed;
    }

    private static int FreePort()
    {
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start(); var port = ((IPEndPoint)listener.LocalEndpoint).Port; listener.Stop(); return port;
    }

    private static void WriteWorkbench(string directory, bool failStatus)
    {
        Directory.CreateDirectory(Path.Combine(directory, "anima_webui"));
        File.WriteAllText(Path.Combine(directory, "pyproject.toml"), "[project]\ndependencies=[]\n");
        File.WriteAllText(Path.Combine(directory, "anima_webui", "server.py"), "# launcher-shutdown fixture\n");
        File.WriteAllText(Path.Combine(directory, "status-mode.txt"), failStatus ? "fail" : "offline");
        File.WriteAllText(Path.Combine(directory, "run.py"), """
import argparse, json, os, threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
parser = argparse.ArgumentParser()
parser.add_argument('--host'); parser.add_argument('--port', type=int); parser.add_argument('--comfy-url')
parser.add_argument('--data-dir'); parser.add_argument('--resource-paths'); parser.add_argument('--no-browser', action='store_true')
parser.add_argument('--shutdown-token')
args = parser.parse_args()
root = Path(__file__).resolve().parent
def shutdown():
    server.shutdown(); server.server_close(); os._exit(0)
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_): pass
    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status); self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body); self.wfile.flush()
    def do_GET(self):
        if self.path == '/api/launcher-health':
            self.reply(200, dict(app='anima-random-studio', app_dir=str(root), data_dir=str(Path(args.data_dir).resolve()),
                                 comfy_url=args.comfy_url, idle_shutdown_supported=True))
        elif self.path == '/api/status':
            self.reply(503 if (root / 'status-mode.txt').read_text() == 'fail' else 200, dict(online=False))
        else: self.reply(404, {})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))))
        if self.path != '/api/launcher-shutdown' or body.get('token') != args.shutdown_token:
            self.reply(403, {}); return
        if (root / 'shutdown-mode.txt').exists() and (root / 'shutdown-mode.txt').read_text() == 'busy':
            self.reply(409, {}); return
        (root / 'shutdown-request.txt').write_text('authenticated')
        self.reply(200, dict(stopping=True))
        threading.Timer(0.1, shutdown).start()
server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
server.serve_forever()
""");
    }
}
