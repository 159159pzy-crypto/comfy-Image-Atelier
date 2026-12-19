using System.Diagnostics;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class PackagePairRecoveryTests
{
    // Match the desktop's content-addressed workbench snapshots. The test
    // must never run any of these scripts, including the previous run.py.
    private static string Snapshot(string state, string version, string entryPoint, bool paired)
    {
        var bundle = Directory.CreateDirectory(Path.Combine(state, "versions",
            version + "-" + Guid.NewGuid().ToString("N")[..16]));
        var payload = Path.Combine(bundle.FullName, "payload.zip");
        using (var zip = ZipFile.Open(payload, ZipArchiveMode.Create))
        {
            zip.CreateEntryFromFile(entryPoint, "run.py");
            using (var server = new StreamWriter(zip.CreateEntry("anima_webui/server.py").Open()))
                server.Write(paired ? "from .data_pair import paired_directory" : "# legacy");
            if (paired)
            {
                using var pair = new StreamWriter(zip.CreateEntry("anima_webui/data_pair.py").Open());
                pair.Write("# support paired directories");
            }
        }
        var hash = Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(payload)))[..16].ToLowerInvariant();
        var app = Path.Combine(bundle.FullName, "app-" + hash);
        ZipFile.ExtractToDirectory(payload, app);
        return app;
    }

    // Real --select-data and Python file locks, with no old executable launched.
    public static async Task<int> Run(string state, LauncherConfig old, LauncherConfig next, RuntimeManifest runtime,
        string pointer, string current)
    {
        var previous = Path.Combine(state, "previous.exe");
        using var updates = new LauncherUpdates(state, previous, "1.0.0");
        using var owner = Process.GetCurrentProcess();
        var hash = new string('c', 64);
        var config = Path.Combine(state, "launcher.json");
        var entryPoint = Path.Combine(old.AppRoot, "run.py");
        var count = 0;
        void Check(bool ok, string message)
        {
            if (!ok) throw new IOException(message);
            Console.WriteLine("PASS: " + message);
            count++;
        }
        string Selection() => JsonFile.Read<JsonElement>(pointer).GetProperty("active").GetString()!;
        UpdateTransaction Interrupted(LauncherUpdates registry, LauncherConfig before, bool firstRun) => new()
        {
            Id = Guid.NewGuid().ToString("N"), Token = new string('a', 64), ProtocolVersion = 2,
            Candidate = new("2.0.0", registry.Store.CandidatePath("2.0.0", hash), 1, hash),
            Previous = new("1.0.0", previous, 1, new string('b', 64)),
            PreviousConfig = before.Clone(), PreviousConfigText = firstRun ? null : JsonSerializer.Serialize(before, JsonFile.Options),
            Parent = LauncherUpdateStore.Identity(owner)
        };

        // The legacy snapshot has an external environment but no maintenance
        // decision. Even a working Python on PATH cannot replace a missing receipt.
        var unreviewed = Path.Combine(state, "unreviewed");
        using (var registry = new LauncherUpdates(unreviewed, previous, "1.0.0"))
        {
            var external = old.Clone();
            external.AppRoot = Snapshot(unreviewed, "1.0.0", entryPoint, paired: false);
            external.ComfyRoot = Directory.CreateDirectory(Path.Combine(unreviewed, "external")).FullName;
            external.ExternalEnvironmentMode = null;
            external.ManagedComfy = false;
            var pending = Interrupted(registry, external, false);
            registry.Store.WriteTransaction(pending);
            registry.Store.Save(new() { Active = pending.Previous, PendingTransactionId = pending.Id });
            var file = Path.Combine(unreviewed, "launcher.json");
            external.AppRoot = next.AppRoot;
            JsonFile.Write(file, external);
            var original = File.ReadAllBytes(file);
            var coordinator = new LauncherUpdateCoordinator(registry, recoveryBundle: () => (next.AppRoot, runtime));
            await Task.Run(() => coordinator.Run(pending.Id, pending.Token, recoverOnly: true));
            var blocked = registry.Store.ReadTransaction(pending.Id);
            Check(blocked.Phase == "recovery-required" && blocked.ProtocolVersion == 2
                && blocked.Error?.Contains("独立工作台") == true && registry.Store.Load().PendingTransactionId == pending.Id
                && File.ReadAllBytes(file).SequenceEqual(original) && Selection() == "current"
                && !Directory.EnumerateFileSystemEntries(external.ComfyRoot).Any(),
                "unreviewed external access without a prepared runtime cannot switch copies or publish legacy settings");
        }

        var standalone = old.Clone();
        standalone.ComfyRoot = "";
        standalone.AppRoot = Snapshot(state, "1.0.0", entryPoint, paired: false);
        var local = next.Clone();
        local.ComfyRoot = "";
        async Task VerifyGeneration(string scenario, string appRoot, string? expected = null,
            Action? prepare = null, string version = "2.0.0")
        {
            var snapshot = standalone.Clone();
            snapshot.AppRoot = appRoot;
            var interrupted = Interrupted(updates, snapshot, appRoot.Length == 0);
            interrupted.Previous = interrupted.Previous with { Version = version };
            interrupted.Candidate = new("2.1.0", updates.Store.CandidatePath("2.1.0", hash), 1, hash);
            updates.Store.WriteTransaction(interrupted);
            updates.Store.Save(new() { Active = interrupted.Previous, PendingTransactionId = interrupted.Id });
            JsonFile.Write(config, local);
            var before = File.ReadAllBytes(config);
            var marker = File.ReadAllBytes(pointer);
            var recovery = new LauncherUpdateCoordinator(updates, recoveryBundle: () =>
            {
                prepare?.Invoke();
                return (next.AppRoot, runtime);
            });
            await Task.Run(() => recovery.Run(interrupted.Id, interrupted.Token, recoverOnly: true));
            var result = updates.Store.ReadTransaction(interrupted.Id);
            var pending = updates.Store.Load().PendingTransactionId;
            var success = expected is null
                ? result.Phase == "recovery-required" && pending == interrupted.Id && result.ProtocolVersion == 2
                    && File.ReadAllBytes(config).SequenceEqual(before) && File.ReadAllBytes(pointer).SequenceEqual(marker)
                : result.Phase == "failed" && pending is null && Selection() == expected
                    && File.ReadAllText(config) == interrupted.PreviousConfigText;
            Check(success, $"{scenario}: phase={result.Phase}, active={Selection()}, expected={expected ?? "preserved"}");
        }

        // 2.0.0 existed before and after the pair format was introduced.
        // Losing the installed marker is not evidence for a legacy rollback.
        var paired = Snapshot(state, "2.0.0", entryPoint, paired: true);
        var script = Path.Combine(paired, "anima_webui", "data_pair.py");
        File.Move(script, script + ".offline");
        await VerifyGeneration("missing installed data_pair.py", paired);
        var services = new ServiceManager(state, _ => { });
        var target = local.Clone();
        target.AppRoot = paired;
        var versions = Path.Combine(state, "versions");
        async Task RejectSwitch(string label, Func<Task> attempt)
        {
            var original = File.ReadAllBytes(pointer);
            try { await attempt(); }
            catch (InvalidDataException error) when (error.Message.Contains("payload.zip"))
            {
                Check(File.ReadAllBytes(pointer).SequenceEqual(original), label);
                return;
            }
            throw new IOException($"{label}: unexpected selection, active={Selection()}");
        }
        await RejectSwitch("manual selection rejects an incomplete installed workbench",
            () => services.SelectWorkbenchDataAsync(local, target, runtime, default));
        await RejectSwitch("stopped software update rejects the same incomplete target",
            () => services.SwitchWorkbenchWhenIdleAsync(local, target, runtime, versions, false));
        using (var occupied = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, 0))
        {
            occupied.Start();
            var running = local.Clone();
            var desired = target.Clone();
            running.WebPort = desired.WebPort = ((System.Net.IPEndPoint)occupied.LocalEndpoint).Port;
            await RejectSwitch("running update rejects a damaged target before investigating shutdown",
                () => services.SwitchWorkbenchWhenIdleAsync(running, desired, runtime, versions, true));
            Check(!occupied.Pending(), "a damaged target does not even probe the running workbench");
        }
        File.Move(script + ".offline", script);
        await VerifyGeneration("data_pair.py disappears during recovery", paired,
            prepare: () => File.Move(script, script + ".offline"));
        File.Move(script + ".offline", script);
        await VerifyGeneration("missing workbench snapshot",
            Path.Combine(state, "versions", "2.0.0-0000000000000000", "app-0000000000000000"));
        await VerifyGeneration("ambiguous first run after a paired release", "");
        await VerifyGeneration("an editable checkout cannot be classified by launcher version", next.AppRoot,
            version: "1.9.0");
        var legacy = Snapshot(state, "2.0.0", entryPoint, paired: false);
        target.AppRoot = legacy;
        await services.SelectWorkbenchDataAsync(local, target, runtime, default);
        Check(Selection() == "legacy", "manual rollback with an intact legacy snapshot selects the original");
        await services.SelectWorkbenchDataAsync(target, local, runtime, default);
        Check(Selection() == "current" && File.Exists(Path.Combine(current, "increment")),
            "switching back to a source workbench keeps the paired copy and its increments");
        await VerifyGeneration("verified pre-pair 2.0.0", legacy, "legacy");
        await VerifyGeneration("verified paired 2.0.0", paired, "current");
        File.AppendAllText(Path.Combine(legacy, "anima_webui", "server.py"), "# changed locally");
        await VerifyGeneration("partially replaced legacy workbench", legacy);
        await RejectSwitch("manual rollback rejects a changed server",
            () => services.SelectWorkbenchDataAsync(local, target, runtime, default));
        File.AppendAllText(Path.Combine(Directory.GetParent(paired)!.FullName, "payload.zip"), "changed");
        await VerifyGeneration("archive identity disagrees with extraction path", paired);

        foreach (var firstRun in new[] { false, true })
        {
            var transaction = Interrupted(updates, standalone, firstRun);
            if (firstRun) transaction.PreviousConfig.AppRoot = "";
            updates.Store.WriteTransaction(transaction);
            updates.Store.Save(new() { Active = transaction.Previous, PendingTransactionId = transaction.Id });
            JsonFile.Write(config, local);
            var candidateConfig = File.ReadAllBytes(config);
            var coordinator = new LauncherUpdateCoordinator(updates, recoveryBundle: () => (next.AppRoot, runtime));
            Task<int> Restore() => Task.Run(() => coordinator.Run(transaction.Id, transaction.Token, recoverOnly: true));

            if (!firstRun)
            {
                var changed = local.Clone();
                changed.ComfyPort++;
                var raced = new LauncherUpdateCoordinator(updates, recoveryBundle: () =>
                {
                    JsonFile.Write(config, changed);
                    return (next.AppRoot, runtime);
                });
                await Task.Run(() => raced.Run(transaction.Id, transaction.Token, recoverOnly: true));
                var rejected = updates.Store.ReadTransaction(transaction.Id);
                Check(rejected.Phase == "recovery-required" && rejected.Error?.Contains("恢复期间") == true
                    && updates.Store.Load().PendingTransactionId == transaction.Id && Selection() == "current"
                    && JsonFile.Read<LauncherConfig>(config).ComfyPort == changed.ComfyPort,
                    "a change while checking the bundled runtime prevents both selection and config restoration");
                File.WriteAllBytes(config, candidateConfig);
            }

            using (new WorkbenchDataPair.SettingsDirectory(next, "prompt-editor").BeginWrite(".writer-lock"))
            {
                var outcome = await Restore();
                var blocked = updates.Store.ReadTransaction(transaction.Id);
                Check(outcome == 1 && blocked.Phase == "recovery-required" && blocked.ProtocolVersion == 2
                    && updates.Store.Load().PendingTransactionId == transaction.Id && Selection() == "current"
                    && File.ReadAllBytes(config).SequenceEqual(candidateConfig), "a desktop write preserves the candidate pair and pending recovery");
            }

            await Restore();
            var recovered = updates.Store.ReadTransaction(transaction.Id);
            Check(recovered.Phase == "failed" && recovered.ProtocolVersion == 1 && Selection() == "legacy"
                && updates.Store.Load().PendingTransactionId is null
                && (firstRun ? !File.Exists(config) : File.ReadAllText(config) == transaction.PreviousConfigText),
                $"a retry restores the actual legacy selection before returning a v1 transaction (firstRun={firstRun}): {recovered.Error}");
            Check(PromptEditorStore.ForWorkbench(old).ReadSettings().MaxResults == 4 && File.Exists(Path.Combine(current, "increment"))
                && !File.Exists(Path.Combine(standalone.AppRoot, "should-never-start"))
                && !File.Exists(Path.Combine(old.AppRoot, "should-never-start")), "old reader and candidate-only increments remain isolated");
            await new ServiceManager(state, _ => { }).SelectWorkbenchDataAsync(old, next, runtime, default);
            Check(Selection() == "current" && PromptEditorStore.ForWorkbench(next).ReadSettings().MaxResults == 9,
                "reopening the candidate retains its original selections");
        }
        return count;
    }
}
