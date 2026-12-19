using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using Anima.Launcher.Core;

/// <summary>Real coordinator/process handoff tests; all executables, state and services are isolated fixtures.</summary>
internal static class LauncherUpdateProcessTests
{
    private const string Marker = ".launcher-update-test-fixture";

    public static async Task<bool> TryHandleFixture(string[] args)
    {
        if (args.Contains("--package-info") && File.Exists(Path.Combine(AppContext.BaseDirectory, Marker)))
        {
            var metadata = JsonFile.Read<JsonElement>(Path.Combine(AppContext.BaseDirectory, "fixture-build-info.json"));
            var report = args[Array.IndexOf(args, "--report") + 1];
            JsonFile.Write(report, new LauncherPackageInfo(1, metadata.GetProperty("version").GetString()!, "single-exe-v1",
                Environment.ProcessPath!, AppContext.BaseDirectory, metadata, []));
            File.WriteAllText(Path.Combine(AppContext.BaseDirectory, "fixture-package-inspected.txt"), "true");
            return true;
        }
        var parent = args.Contains("--update-handshake");
        var showOnly = args is ["--show"];
        var prepare = args is ["--prepare-installed-update", _];
        if (!parent && !showOnly && !prepare && !args.Contains("--update-candidate") && !args.Contains("--recover-update")) return false;
        if (!File.Exists(Path.Combine(AppContext.BaseDirectory, Marker))) return false;
        var state = Environment.GetEnvironmentVariable("ANIMA_LAUNCHER_HOME") ?? throw new IOException("Fixture state is missing.");
        if (prepare)
        {
            var executable = Environment.ProcessPath!;
            using var updates = new LauncherUpdates(state, executable, args[1]);
            var saved = JsonFile.Read<LauncherConfig>(Path.Combine(state, "launcher.json"));
            var current = RuntimePolicies.NormalizeUpdateConfig(saved, state);
            var health = await ServiceManager.Json(current.WebUrl + "/api/launcher-health", default);
            if (!ServiceManager.IsOurWebUi(health, current)) throw new IOException("Unknown fixture workbench.");
            await updates.PrepareAsync(await updates.IdentifyAsync(executable, args[1], default), current, true, default);
            return true;
        }
        void ReportLaunch(string marker)
        {
            // Publish only complete process paths to the polling parent.
            var path = Path.Combine(state, marker);
            File.WriteAllText(path + ".tmp", Environment.ProcessPath);
            File.Move(path + ".tmp", path, true);
        }
        if (showOnly)
        {
            ReportLaunch("show-observed.txt");
            return true;
        }
        var store = new LauncherUpdateStore(state);
        var recovery = args.Contains("--recover-update");
        string Arg(string name) => args[Array.IndexOf(args, name) + 1];
        if (parent)
        {
            var id = Arg("--update-handshake");
            var token = Arg("--update-token");
            await WaitFor(() => store.ReadTransaction(id, token).Coordinator is not null);
            var ready = store.ReadTransaction(id, token);
            if (ready.ProtocolVersion != 1 || ready.Parent?.Pid != Environment.ProcessId || ready.CandidateProcess is not null)
                throw new InvalidDataException("Legacy coordinator acknowledgement was lost.");
            File.WriteAllText(Path.Combine(state, "parent-observed.txt"), ready.Id);
            return true;
        }
        var transaction = store.ReadTransaction(Arg(recovery ? "--recover-update" : "--update-candidate"), Arg("--update-token"));
        if (recovery)
        {
            // An earlier launcher refuses any transaction format other than v1.
            if (transaction.ProtocolVersion != 1) throw new InvalidDataException("Legacy recovery cannot read this transaction.");
            ReportLaunch("recovery-observed.txt");
            return true;
        }
        var mode = File.ReadAllText(Path.Combine(AppContext.BaseDirectory, Marker)).Trim();
        if (mode != "wait")
            transaction = store.RegisteredCandidate(transaction.Id, transaction.Token);
        File.WriteAllText(Path.Combine(state, "candidate-protocol.txt"), transaction.ProtocolVersion.ToString());
        if (mode == "crash") { Environment.ExitCode = 23; return true; }
        using var exit = new EventWaitHandle(false, EventResetMode.AutoReset, LauncherUpdateCoordinator.ExitEventName(transaction));
        File.WriteAllText(Path.Combine(state, "candidate-observed.txt"), Environment.ProcessId.ToString());
        if (mode != "wait")
        {
            var next = transaction.PreviousConfig.Clone();
            next.AppRoot = Path.Combine(state, "versions", "candidate-workbench");
            next.PinnedAppRoot = "";
            if (mode == "changed-data") next.DataDir = Path.Combine(state, "other-artwork");
            if (mode == "changed-root") next.ComfyRoot = Path.Combine(state, "other-environment");
            if (mode == "changed-port") next.ComfyPort = next.WebPort == 8201 ? 8202 : 8201;
            if (mode == "changed-install") next.InstallPending = true;
            if (mode == "changed-setup") next.SetupComplete = false;
            Directory.CreateDirectory(next.AppRoot);
            File.WriteAllText(Path.Combine(next.AppRoot, "run.py"), "# isolated updater fixture\n");
            var configFile = Path.Combine(state, "launcher.json");
            JsonFile.Write(configFile, next);
            if (mode.StartsWith("changed-", StringComparison.Ordinal))
                File.Copy(configFile, Path.Combine(state, "conflicting-settings.json"));
            var ready = new UpdateReady(transaction.Token, mode != "reject", mode == "reject" ? "fixture refused startup" : null, next.AppRoot, Environment.ProcessId);
            var text = JsonSerializer.Serialize(ready, JsonFile.Options);
            if (mode == "duplicate-ready") text = text.Insert(1, "\"sUcCeSs\":false,");
            var receipt = store.ReceiptPath(transaction.Id);
            File.WriteAllText(receipt + ".tmp", text);
            File.Move(receipt + ".tmp", receipt);
        }
        await Task.Run(() => exit.WaitOne(TimeSpan.FromSeconds(45)));
        return true;
    }

    public static async Task<int> Run(string work, RuntimeManifest manifest, bool processesOnly = false)
    {
        if (!OperatingSystem.IsWindows()) return 0;
        var root = Path.Combine(work, "update-processes");
        Directory.CreateDirectory(root);
        var passed = 0;
        void Check(bool ok, string message)
        {
            if (!ok) throw new Exception("FAIL: " + message);
            passed++;
            Console.WriteLine("PASS: " + message);
        }

        foreach (var mode in new[] { "success", "reject", "crash" })
        {
            var fixture = await Prepare(root, mode);
            try
            {
                using var parent = Process.Start(fixture.Updates.ProcessInfo(
                    fixture.Transaction.Previous.Executable, "--update-handshake", fixture.Transaction))!;
                fixture.Transaction.Parent = LauncherUpdateStore.Identity(parent);
                fixture.Updates.Store.WriteTransaction(fixture.Transaction);
                var outcome = await Task.Run(() => new LauncherUpdateCoordinator(fixture.Updates).Run(fixture.Transaction.Id, fixture.Transaction.Token));
                var state = fixture.Updates.Store.Load();
                var transaction = fixture.Updates.Store.ReadTransaction(fixture.Transaction.Id);
                Check(parent.HasExited && parent.ExitCode == 0
                    && File.ReadAllText(Path.Combine(fixture.State, "parent-observed.txt")) == transaction.Id,
                    $"{mode} leaves the v1 acknowledgement readable until the parent exits");
                Check(File.ReadAllText(Path.Combine(fixture.State, "candidate-protocol.txt")) == "2",
                    $"{mode} launch fences legacy recovery before candidate code can run");
                if (mode == "success")
                {
                    Check(outcome == 0 && state.Active == fixture.Transaction.Candidate && state.PendingTransactionId is null,
                        "coordinator commits a verified candidate subprocess only after its ready receipt");
                    Check(state.Previous == fixture.Transaction.Previous && transaction.Phase == "committed",
                        "coordinator retains the previous executable and finalizes the committed transaction");
                    var config = JsonFile.Read<LauncherConfig>(Path.Combine(fixture.State, "launcher.json"));
                    Check(config.DataDir == fixture.Transaction.PreviousConfig.DataDir && config.PinnedAppRoot == ""
                        && config.AppRoot.EndsWith("candidate-workbench"), "candidate commit preserves data paths and adopts the new bundle");
                    // A crash after the authoritative state write must not trigger rollback.
                    transaction.Phase = "candidate";
                    fixture.Updates.Store.WriteTransaction(transaction);
                    var replay = new LauncherUpdateCoordinator(fixture.Updates).Run(transaction.Id, transaction.Token, recoverOnly: true);
                    Check(replay == 0 && fixture.Updates.Store.ReadTransaction(transaction.Id).Phase == "committed"
                        && fixture.Updates.Store.Load().Active == fixture.Transaction.Candidate,
                        "reopening a transaction after its commit repairs the receipt without rolling back");
                }
                else
                {
                    Check(outcome == 1 && state.Active == fixture.Transaction.Previous && state.PendingTransactionId is null,
                        $"{mode} candidate restores the previous executable without leaving a pending transaction");
                    Check(File.ReadAllText(Path.Combine(fixture.State, "launcher.json")) == fixture.Transaction.PreviousConfigText,
                        $"{mode} rollback restores the complete original configuration bytes");
                    Check(state.Failed.Any(x => x.Sha256 == fixture.Transaction.Candidate.Sha256 && x.Version == fixture.Transaction.Candidate.Version),
                        $"{mode} candidate is recorded so normal entries cannot repeat the failed upgrade");
                    await WaitFor(() => File.Exists(Path.Combine(fixture.State, "recovery-observed.txt")));
                    Check(File.ReadAllText(Path.Combine(fixture.State, "recovery-observed.txt")) == fixture.Transaction.Previous.Executable,
                        $"{mode} rollback launches the immutable previous executable");
                }
            }
            finally { await StopCandidate(fixture); fixture.Updates.Dispose(); }
        }

        var interrupted = await Prepare(root, "wait");
        try
        {
            using var child = Process.Start(interrupted.Updates.ProcessInfo(interrupted.Transaction.Candidate.Executable, "--update-candidate", interrupted.Transaction))!;
            var candidate = LauncherUpdateStore.Identity(child);
            Check(candidate.Pid == child.Id && candidate.StartTimeUtcTicks == child.StartTime.ToUniversalTime().Ticks
                && LauncherUpdateStore.SamePath(candidate.Executable, interrupted.Transaction.Candidate.Executable)
                && LauncherUpdateStore.IsRunning(candidate), "a just-started child is identified by its actual image and creation time");
            interrupted.Transaction.CandidateProcess = candidate;
            interrupted.Transaction.Phase = "candidate";
            interrupted.Updates.Store.WriteTransaction(interrupted.Transaction);
            await WaitFor(() => File.Exists(Path.Combine(interrupted.State, "candidate-observed.txt")));
            var outcome = await Task.Run(() => new LauncherUpdateCoordinator(interrupted.Updates).Run(interrupted.Transaction.Id, interrupted.Transaction.Token, recoverOnly: true));
            Check(outcome == 1 && child.HasExited && interrupted.Updates.Store.Load().PendingTransactionId is null,
                "interrupted update cooperatively closes its candidate before restoring the old pointer");
            Check(!LauncherUpdateStore.IsRunning(candidate), "an exited candidate cannot be reclaimed from its old handle");
            await WaitFor(() => File.Exists(Path.Combine(interrupted.State, "recovery-observed.txt")));
            Check(File.ReadAllText(Path.Combine(interrupted.State, "launcher.json")) == interrupted.Transaction.PreviousConfigText,
                "interrupted update preserves the original configuration and starts recovery");
        }
        finally { await StopCandidate(interrupted); interrupted.Updates.Dispose(); }

        // The actual new WebUI can precede launcher.json persistence. Recovery
        // must inspect the live app directory and respect a 409 even in that gap.
        var unsaved = await Prepare(root, "unsaved-busy", candidateMode: "crash");
        var serviceConfig = unsaved.Transaction.PreviousConfig.Clone();
        serviceConfig.AppRoot = Path.Combine(unsaved.State, "versions", "candidate-workbench");
        using var service = await StartBusyWorkbench(unsaved.Transaction.Previous.Executable, serviceConfig);
        try
        {
            unsaved.Transaction.PreviousConfig.WebPort = serviceConfig.WebPort;
            JsonFile.Write(Path.Combine(unsaved.State, "launcher.json"), unsaved.Transaction.PreviousConfig);
            unsaved.Transaction.PreviousConfigText = File.ReadAllText(Path.Combine(unsaved.State, "launcher.json"));
            unsaved.Transaction.WorkbenchWasRunning = true;
            unsaved.Updates.Store.WriteTransaction(unsaved.Transaction);
            var identity = LauncherUpdateStore.Identity(service) with { Role = "WebUI", ShutdownToken = "fixture-idle-token" };
            JsonFile.Write(Path.Combine(unsaved.State, "processes.json"), new[] { identity });
            var outcome = await Task.Run(() => new LauncherUpdateCoordinator(unsaved.Updates).Run(unsaved.Transaction.Id, unsaved.Transaction.Token));
            Check(outcome == 1 && !service.HasExited && unsaved.Updates.Store.ReadTransaction(unsaved.Transaction.Id).Phase == "recovery-required",
                "rollback detects an unsaved candidate workbench and preserves it when its idle guard refuses");
            Check(unsaved.Updates.Store.Load().PendingTransactionId == unsaved.Transaction.Id
                && File.ReadAllText(Path.Combine(unsaved.State, "launcher.json")) == unsaved.Transaction.PreviousConfigText,
                "busy recovery retains its transaction and leaves configuration untouched");
            Check(unsaved.Updates.Store.ReadTransaction(unsaved.Transaction.Id).ProtocolVersion == 2,
                "the old entry cannot resume while the current workbench may still be writing");
            await EndFixture(service);
            var retry = await Task.Run(() => new LauncherUpdateCoordinator(unsaved.Updates).Run(unsaved.Transaction.Id, unsaved.Transaction.Token, recoverOnly: true));
            Check(retry == 1 && unsaved.Updates.Store.Load().PendingTransactionId is null
                && unsaved.Updates.Store.ReadTransaction(unsaved.Transaction.Id).Phase == "failed",
                "recovery can complete later after the protected workbench has stopped");
        }
        finally { await EndFixture(service); await StopCandidate(unsaved); unsaved.Updates.Dispose(); }
        var damaged = await Prepare(root, "damaged-previous", "reject");
        try
        {
            var original = damaged.Transaction.Previous;
            damaged.Transaction.Previous = original with { Sha256 = new string('f', 64) };
            damaged.Updates.Store.Mutate(state => state.Active = damaged.Transaction.Previous);
            damaged.Updates.Store.WriteTransaction(damaged.Transaction);
            var coordinator = new LauncherUpdateCoordinator(damaged.Updates);
            await Task.Run(() => coordinator.Run(damaged.Transaction.Id, damaged.Transaction.Token));
            var blocked = damaged.Updates.Store.ReadTransaction(damaged.Transaction.Id);
            Check(blocked.ProtocolVersion == 2 && blocked.Phase == "recovery-required"
                && damaged.Updates.Store.Load().PendingTransactionId == blocked.Id
                && File.ReadAllText(Path.Combine(damaged.State, "launcher.json")) != blocked.PreviousConfigText
                && !File.Exists(Path.Combine(damaged.State, "recovery-observed.txt")),
                "a mismatched previous executable cannot restore its config or clear the transaction");
            blocked.Previous = original;
            damaged.Updates.Store.Mutate(state => state.Active = original);
            damaged.Updates.Store.WriteTransaction(blocked);
            await Task.Run(() => coordinator.Run(blocked.Id, blocked.Token, recoverOnly: true));
            await WaitFor(() => File.Exists(Path.Combine(damaged.State, "recovery-observed.txt")));
            Check(damaged.Updates.Store.Load().PendingTransactionId is null
                && damaged.Updates.Store.ReadTransaction(blocked.Id).ProtocolVersion == 1,
                "the verified previous executable can retry the same recovery");
        }
        finally { await StopCandidate(damaged); damaged.Updates.Dispose(); }
        await ConnectionHandover(root, Check);
        await RecoveryLaunchModes(root, Check);
        if (processesOnly) return passed;
        return passed + await LauncherUpdateDownloadTests.Run(work) + await SoftwareUpdateServiceTests.Run(work, manifest);
    }

    private sealed record Fixture(string State, LauncherUpdates Updates, UpdateTransaction Transaction);

    private static async Task ConnectionHandover(string root, Action<bool, string> check)
    {
        foreach (var mode in new[] { "changed-data", "changed-root", "changed-port", "changed-install",
            "changed-setup", "duplicate-ready", "stale-disk", "mixed-snapshot" })
        {
            var fixture = await Prepare(root, mode, external: mode is not ("changed-install" or "changed-setup"));
            using var updates = fixture.Updates;
            var tx = fixture.Transaction;
            var path = Path.Combine(fixture.State, "launcher.json");
            var stale = mode is "stale-disk" or "mixed-snapshot";
            if (stale)
            {
                var other = tx.PreviousConfig.Clone();
                other.DataDir = Path.Combine(fixture.State, "other-artwork");
                if (mode == "stale-disk") JsonFile.Write(path, other);
                else tx.PreviousConfigText = JsonSerializer.Serialize(other, JsonFile.Options);
                updates.Store.WriteTransaction(tx);
            }
            var original = File.ReadAllBytes(path);
            try
            {
                var code = await Task.Run(() => new LauncherUpdateCoordinator(updates).Run(tx.Id, tx.Token));
                var state = updates.Store.Load();
                var after = updates.Store.ReadTransaction(tx.Id);
                check(code == 1 && state.Active == tx.Previous && after.Phase != "committed",
                    mode + " cannot commit a different connection or ambiguous receipt");
                if (stale)
                    check(after.CandidateProcess is null && File.ReadAllBytes(path).SequenceEqual(original),
                        mode + " prevents candidate launch before touching either data copy");
                if (mode != "duplicate-ready")
                    check(state.PendingTransactionId == tx.Id && after.Phase == "recovery-required"
                        && after.ProtocolVersion == 2 && (stale || File.ReadAllBytes(path)
                            .SequenceEqual(File.ReadAllBytes(Path.Combine(fixture.State, "conflicting-settings.json")))),
                        mode + " retains the conflicting file and retry transaction");
                else
                    check(File.Exists(updates.Store.ReceiptPath(tx.Id)) && after.Phase == "failed"
                        && state.PendingTransactionId is null && File.ReadAllBytes(path).SequenceEqual(original),
                        "an ambiguous acknowledgement restores the verified old configuration");
            }
            finally { await StopCandidate(fixture); }
        }
    }

    private static async Task RecoveryLaunchModes(string root, Action<bool, string> check)
    {
        await Verify("1.0.0", "manual");
        await Verify("1.0.1", "show");
        await Verify("1.2.0", "show");
        await Verify("1.9.0", "show");
        await Verify("2.0.0", "show");
        await Verify("1.9.0", "show", reviewed: true);
        await Verify("1.9.0", "recover", reviewed: true, savedReview: true);
        await Verify("1.0.0", "recover", running: false, external: false);
        await Verify("1.0.0", "manual", running: false);
        await Verify("1.0.0", "manual", running: false, reviewed: true, savedReview: true);
        await Verify("1.0.1", "show", running: false);
        await Verify("1.9.0", "show", running: false);
        await Verify("1.9.0", "show", running: false, reviewed: true);
        await Verify("1.9.0", "recover", running: false, reviewed: true, savedReview: true);
        await VerifyInstalledReadOnly("1.7.0", "show");
        await VerifyInstalledReadOnly("1.8.0", "recover");

        async Task VerifyInstalledReadOnly(string version, string mode)
        {
            // Opening a newer installed entry can prepare a transaction while
            // the active backup predates the saved read-only connection mode.
            var state = Path.Combine(root, "installed-" + version, "state");
            using var updates = new LauncherUpdates(state, Environment.ProcessPath!, "2.1.0");
            var old = await CopyPackage(updates, version, "success");
            var next = await CopyPackage(updates, "2.1.0", "success");
            updates.Store.Save(new LauncherUpdateState { Active = old });
            var config = PreviousConfig(state, external: true);
            RuntimePolicies.UseReadOnlyEnvironment(config, state);
            config.StartOnLaunch = true;
            using var service = await StartBusyWorkbench(old.Executable, config);
            try
            {
                JsonFile.Write(Path.Combine(state, "launcher.json"), config);
                var entry = new ProcessStartInfo(next.Executable) { UseShellExecute = false, CreateNoWindow = true };
                entry.Environment["ANIMA_LAUNCHER_HOME"] = state;
                entry.ArgumentList.Add("--prepare-installed-update");
                entry.ArgumentList.Add(next.Version);
                using var process = Process.Start(entry)!;
                try { await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(20)); }
                finally { if (!process.HasExited) await EndFixture(process); }
                check(process.ExitCode == 0, "the newer entry prepares an update with a verified running workbench");
            }
            finally { await EndFixture(service); }

            var tx = updates.Store.ReadTransaction(updates.Store.Load().PendingTransactionId!);
            check(tx.Previous == old && tx.Candidate == next && tx.WorkbenchWasRunning && tx.PreviousConfig.ReadOnlyConnection
                && JsonSerializer.Deserialize<LauncherConfig>(tx.PreviousConfigText!, JsonFile.Options)!.ReadOnlyConnection
                && tx.Parent is not null && !LauncherUpdateStore.IsRunning(tx.Parent),
                "the old active package and both read-only settings survive the real parent exit");
            await Recover(new(state, updates, tx), mode, version + ", installed read-only",
                mode == "show" ? "不支持只读连接" : null);
        }

        async Task Verify(string version, string mode, bool running = true, bool reviewed = false, bool savedReview = false, bool external = true)
        {
            var name = $"access-{version}-{running}-{reviewed}-{savedReview}-{external}";
            var fixture = await Prepare(root, name, previousVersion: version, nextVersion: "2.1.0", external: external);
            using var updates = fixture.Updates;
            var tx = fixture.Transaction;
            tx.WorkbenchWasRunning = running;
            tx.ProtocolVersion = 2;
            tx.PreviousConfig.StartOnLaunch = true;
            var original = tx.PreviousConfig.Clone();
            if (savedReview) original.ExternalEnvironmentMode = "readOnly";
            if (reviewed) tx.PreviousConfig.ExternalEnvironmentMode = "readOnly";
            tx.PreviousConfigText = JsonSerializer.Serialize(original, JsonFile.Options).Insert(1, "\"retained\":true,");
            updates.Store.WriteTransaction(tx);
            var config = Path.Combine(fixture.State, "launcher.json");
            JsonFile.Write(config, tx.PreviousConfig);
            await Recover(fixture, mode, $"{version}, running={running}, reviewed={reviewed}, saved={savedReview}, external={external}",
                mode == "manual" ? "手动打开" : null);
        }

        async Task Recover(Fixture fixture, string mode, string scenario, string? expectedNotice)
        {
            var updates = fixture.Updates;
            var tx = fixture.Transaction;
            var shown = Path.Combine(fixture.State, "show-observed.txt");
            var recovered = Path.Combine(fixture.State, "recovery-observed.txt");
            var notices = new List<string>();
            await Task.Run(() => new LauncherUpdateCoordinator(updates, recoveryNotice: notices.Add)
                .Run(tx.Id, tx.Token, recoverOnly: true));
            if (mode != "manual") await WaitFor(() => File.Exists(shown) || File.Exists(recovered));
            var result = updates.Store.ReadTransaction(tx.Id);
            check(File.Exists(shown) == (mode == "show") && File.Exists(recovered) == (mode == "recover")
                && (mode == "manual" || File.ReadAllText(mode == "show" ? shown : recovered) == tx.Previous.Executable)
                && (expectedNotice is null ? notices.Count == 0
                    : notices.Count == 1 && notices[0].Contains(expectedNotice) && result.Error?.Contains(notices[0]) == true),
                $"old launcher receives only the permitted startup mode ({scenario}, mode={mode})");
            check(result.WorkbenchWasRunning == tx.WorkbenchWasRunning && result.PreviousConfig.StartOnLaunch
                && result.PreviousConfig.ExternalEnvironmentMode == tx.PreviousConfig.ExternalEnvironmentMode
                && File.ReadAllText(Path.Combine(fixture.State, "launcher.json")) == tx.PreviousConfigText
                && updates.Store.Load().PendingTransactionId is null && updates.Store.Load().Active == tx.Previous,
                "safe startup preserves the captured settings, original configuration bytes and running-state evidence");
        }
    }

    private static LauncherConfig PreviousConfig(string state, bool external)
    {
        var previous = new LauncherConfig
        {
            AppRoot = Path.Combine(state, "versions", "previous-workbench"), DataDir = Path.Combine(state, "retained-user-data"),
            PinnedAppRoot = Path.Combine(state, "versions", "previous-workbench"), ComfyRoot = external ? Path.Combine(state, "ComfyUI") : "",
            Python = Path.Combine(state, "missing-python.exe"), SetupComplete = true, StartOnLaunch = true,
        };
        var freePort = new TcpListener(IPAddress.Loopback, 0);
        freePort.Start(); previous.WebPort = ((IPEndPoint)freePort.LocalEndpoint).Port; freePort.Stop();
        Directory.CreateDirectory(previous.AppRoot);
        File.WriteAllText(Path.Combine(previous.AppRoot, "run.py"), "# retained old workbench\n");
        return previous;
    }

    private static async Task<Fixture> Prepare(string root, string name, string? candidateMode = null,
        string previousVersion = "1.0.0", string nextVersion = "1.0.1", bool external = false)
    {
        var state = Path.Combine(root, name, "state");
        var updates = new LauncherUpdates(state, Environment.ProcessPath!, previousVersion);
        var old = await CopyPackage(updates, previousVersion, "success");
        var next = await CopyPackage(updates, nextVersion, candidateMode ?? name);
        var previous = PreviousConfig(state, external);
        JsonFile.Write(Path.Combine(state, "launcher.json"), previous);
        var transaction = new UpdateTransaction
        {
            Id = Guid.NewGuid().ToString("N"), Token = Convert.ToHexString(RandomNumberGenerator.GetBytes(32)).ToLowerInvariant(),
            Previous = old, Candidate = next, PreviousConfig = previous, PreviousConfigText = File.ReadAllText(Path.Combine(state, "launcher.json")),
            WorkbenchWasRunning = false,
        };
        updates.Store.WriteTransaction(transaction);
        updates.Store.Save(new LauncherUpdateState { Active = old, PendingTransactionId = transaction.Id });
        return new(state, updates, transaction);
    }

    private static async Task<InstalledLauncher> CopyPackage(LauncherUpdates updates, string version, string mode)
    {
        var assembly = Assembly.GetEntryAssembly()!.Location;
        var source = Path.ChangeExtension(assembly, ".exe");
        var info = await updates.IdentifyAsync(source, version, default);
        var executable = updates.Store.CandidatePath(version, info.Sha256);
        var destination = Path.GetDirectoryName(executable)!;
        Directory.CreateDirectory(destination);
        foreach (var file in Directory.EnumerateFiles(Path.GetDirectoryName(assembly)!))
            File.Copy(file, Path.Combine(destination, Path.GetFileName(file)), true);
        File.Copy(source, executable, true);
        File.WriteAllText(Path.Combine(destination, Marker), mode);
        return info with { Executable = executable };
    }

    private static async Task<Process> StartBusyWorkbench(string executable, LauncherConfig config)
    {
        var info = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true };
        foreach (var arg in new[] { "--http-fixture", config.AppRoot, config.DataDir, config.ComfyUrl, "busy" }) info.ArgumentList.Add(arg);
        var process = Process.Start(info)!;
        try
        {
            var port = await process.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromSeconds(10));
            config.WebPort = int.Parse(port ?? throw new IOException("Fixture did not report its port."));
            return process;
        }
        catch { await EndFixture(process); process.Dispose(); throw; }
    }

    private static async Task WaitFor(Func<bool> ready)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        while (!ready()) await Task.Delay(50, deadline.Token);
    }

    private static async Task StopCandidate(Fixture fixture)
    {
        var transaction = fixture.Updates.Store.ReadTransaction(fixture.Transaction.Id);
        if (!LauncherUpdateStore.IsRunning(transaction.CandidateProcess)) return;
        if (OperatingSystem.IsWindows() && EventWaitHandle.TryOpenExisting(LauncherUpdateCoordinator.ExitEventName(transaction), out var signal)) { using (signal) signal.Set(); }
        using var process = Process.GetProcessById(transaction.CandidateProcess!.Pid);
        try { await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5)); }
        catch (TimeoutException) { await EndFixture(process); }
    }

    private static async Task EndFixture(Process process)
    {
        if (!process.HasExited) process.Kill(true);
        await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(5));
    }
}
