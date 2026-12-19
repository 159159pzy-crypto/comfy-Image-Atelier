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
        foreach (var firstRun in new[] { false, true })
        {
            var transaction = new UpdateTransaction
            {
                Id = Guid.NewGuid().ToString("N"), Token = new string('a', 64), ProtocolVersion = 2,
                Candidate = new("2.0.0", updates.Store.CandidatePath("2.0.0", hash), 1, hash),
                Previous = new("1.0.0", previous, 1, new string('b', 64)),
                PreviousConfig = old.Clone(), PreviousConfigText = firstRun ? null : JsonSerializer.Serialize(old, JsonFile.Options),
                Parent = LauncherUpdateStore.Identity(owner)
            };
            if (firstRun) transaction.PreviousConfig.AppRoot = "";
            updates.Store.WriteTransaction(transaction);
            updates.Store.Save(new() { Active = transaction.Previous, PendingTransactionId = transaction.Id });
            JsonFile.Write(config, next);
            var candidateConfig = File.ReadAllBytes(config);
            var coordinator = new LauncherUpdateCoordinator(updates, recoveryBundle: () => (next.AppRoot, runtime));
            Task<int> Restore() => Task.Run(() => coordinator.Run(transaction.Id, transaction.Token, recoverOnly: true));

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
