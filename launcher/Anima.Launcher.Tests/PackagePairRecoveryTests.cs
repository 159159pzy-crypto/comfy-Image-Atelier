using System.Diagnostics;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class PackagePairRecoveryTests
{
    // Real --select-data and Python file locks, with no old executable launched.
    public static async Task<int> Run(string state, LauncherConfig old, LauncherConfig next, RuntimeManifest runtime,
        string pointer, string current)
    {
        var previous = Path.Combine(state, "previous.exe");
        using var updates = new LauncherUpdates(state, previous, "1.0.0");
        using var owner = Process.GetCurrentProcess();
        var hash = new string('c', 64);
        var config = Path.Combine(state, "launcher.json");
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
        var local = next.Clone();
        local.ComfyRoot = "";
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
                && !File.Exists(Path.Combine(old.AppRoot, "should-never-start")), "old reader and candidate-only increments remain isolated");
            await new ServiceManager(state, _ => { }).SelectWorkbenchDataAsync(old, next, runtime, default);
            Check(Selection() == "current" && PromptEditorStore.ForWorkbench(next).ReadSettings().MaxResults == 9,
                "reopening the candidate retains its original selections");
        }
        return count;
    }
}
