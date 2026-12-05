using System.Diagnostics;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class InstallationDependencyRecoveryTests
{
    public static async Task<bool> TryHandleFixture(string[] args)
    {
        if (args is ["--interrupt-external-restore-fixture", var stateDir])
        {
            var target = JsonFile.Read<LauncherConfig>(Path.Combine(stateDir, "restore-fixture-config.json"));
            var reviewed = await ExternalRepairBackup.ReviewLatestAsync(target, stateDir, default) ?? throw new Exception("Expected restoration review");
            await ExternalRepairBackup.RestoreCoreAsync(target, stateDir, reviewed, NoOperation, _ => Environment.Exit(93), default, NoOperation);
            return true;
        }
        if (args is not ["--interrupt-node-fixture", var directory]) return false;
        var config = JsonFile.Read<LauncherConfig>(Path.Combine(directory, "fixture-config.json"));
        var path = InstallationDependencyRecovery.CheckpointPath(config.ComfyRoot, new string('a', 40), directory);
        var saved = JsonFile.Read<ComfyDependencySnapshot>(path);
        await InstallationDependencyRecovery.CheckpointAsync(config, saved, path, async () =>
        {
            await Commands.Run(config.Python, ["-B", Path.Combine(directory, "install.py")], directory, null, default);
            Environment.Exit(89); // Terminate the installer without executing its finally block.
        }, _ => { });
        return true;
    }

    private static Task NoOperation(LauncherConfig _, CancellationToken __) => Task.CompletedTask;

    public static async Task<int> Run(string work)
    {
        var count = 0;
        void Check(bool result, string message)
        {
            if (!result) throw new Exception(message);
            count++;
            Console.WriteLine("PASS: " + message);
        }
        var directory = Directory.CreateDirectory(Path.Combine(work, "node interruption")).FullName;
        var root = Directory.CreateDirectory(Path.Combine(directory, "comfy")).FullName;
        var venv = Path.Combine(root, ".venv");
        var host = Commands.Find("python.exe") ?? throw new InvalidOperationException("Python required for the installer crash fixture.");
        await Commands.Run(host, ["-m", "venv", "--without-pip", venv], directory, null, default);
        var config = new LauncherConfig { ComfyRoot = root, Python = Path.Combine(venv, "Scripts", "python.exe") };
        JsonFile.Write(Path.Combine(directory, "fixture-config.json"), config);
        File.WriteAllText(Path.Combine(directory, "install.py"), """
            import sysconfig
            from pathlib import Path
            metadata = Path(sysconfig.get_path('purelib')) / 'httpcore-1.0.dist-info'
            metadata.mkdir()
            (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: httpcore\nVersion: 1.0\n')
            """);
        var (identity, baseline, _) = await DependencyPlans.ReadEnvironmentAsync(config, default);
        var initial = new ComfyDependencySnapshot(new string('a', 40), "", "", []);
        var saved = initial with { PlanVersion = 1, Resolved = true, PythonIdentity = identity, EnvironmentPackages = baseline };
        var path = InstallationDependencyRecovery.CheckpointPath(root, initial.ComfyCommit, directory);
        JsonFile.Write(path, saved);
        var start = new ProcessStartInfo("dotnet") { WorkingDirectory = directory, UseShellExecute = false, CreateNoWindow = true };
        start.ArgumentList.Add(typeof(InstallationDependencyRecoveryTests).Assembly.Location);
        start.ArgumentList.Add("--interrupt-node-fixture");
        start.ArgumentList.Add(directory);
        using var child = Process.Start(start)!;
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        await child.WaitForExitAsync(timeout.Token);
        Check(child.ExitCode == 89 && File.Exists(path + ".active.json"), "a terminated node installer leaves a durable active checkpoint");
        var plan = new InstallationPlan(JsonSerializer.Serialize(config, JsonFile.Options), root, directory, "anima", true, 0, 0, 0, []) { Dependencies = initial };
        var approved = await InstallationDependencyRecovery.ReviewAsync(plan, directory, default);
        var approval = approved.ReviewedDependencyAdditions!;
        Check(approval.Packages.SequenceEqual(["httpcore==1.0"]) && approved.DependencyReviewIssues.Single().Contains("httpcore==1.0")
            && JsonFile.Read<ComfyDependencySnapshot>(path).EnvironmentPackages.SequenceEqual(baseline),
            "fresh review displays exact newly installed packages without changing the old receipt");
        var current = await DependencyPlans.InventoryAsync(config, default);
        var accepted = InstallationDependencyRecovery.Apply(saved, approval, current);
        Check(accepted.EnvironmentPackages.Contains("httpcore==1.0"), "continuing the reviewed plan adopts only the acknowledged addition");
        try
        {
            InstallationDependencyRecovery.Apply(saved, approval, [.. current, "unreviewed==2"]);
            throw new Exception("unexpected package after review was accepted");
        }
        catch (InvalidOperationException) { Check(true, "environment changes between review and execution require another review"); }
        await InstallationDependencyRecovery.CheckpointAsync(config, accepted, path, () => Task.CompletedTask, _ => { });
        Check(!File.Exists(path + ".active.json") && InstallationDependencyRecovery.Review(saved, baseline) is null
            && InstallationDependencyRecovery.Apply(JsonFile.Read<ComfyDependencySnapshot>(path), approval, current).EnvironmentPackages.SequenceEqual(current),
            "the resumed checkpoint closes cleanly and replay is idempotent");
        File.WriteAllText(Path.Combine(directory, "failing-node.py"), File.ReadAllText(Path.Combine(directory, "install.py"))
            .Replace("httpcore", "node_extra", StringComparison.Ordinal) + "\nraise RuntimeError('fixture node failed')\n");
        try
        {
            await InstallationDependencyRecovery.CheckpointAsync(config, accepted, path, async () =>
                await Commands.Run(config.Python, ["-B", Path.Combine(directory, "failing-node.py")], directory, null, default), _ => { });
            throw new Exception("expected node install failure");
        }
        catch (CommandFailureException error) when (error.Message.Contains("fixture node failed")) { }
        var afterFailure = JsonFile.Read<ComfyDependencySnapshot>(path);
        await InstallationDependencyRecovery.CheckpointAsync(config, afterFailure, path, () => Task.CompletedTask, _ => { });
        Check(afterFailure.EnvironmentPackages.Contains("node_extra==1.0") && !File.Exists(path + ".active.json"),
            "a failing node that installs a dependency records its additions and retries without a new solve");

        var external = config.Clone();
        external.ExternalEnvironmentMode = "repair";
        external.RuntimeRoot = Path.Combine(directory, "external-runtime");
        var repair = plan with { Fresh = false, ExternalRepairBackupId = Guid.NewGuid().ToString("N"), RuntimeRoot = external.RuntimeRoot,
            ConfigurationJson = JsonSerializer.Serialize(external, JsonFile.Options) };
        var node = new Repository("fixture", "https://github.com/test/fixture.git", new string('b', 40), []);
        var existingNode = Path.Combine(root, "custom_nodes", node.Id);
        var missingNode = Path.Combine(root, "custom_nodes", "missing");
        var coreEntry = Path.Combine(root, "main.py");
        File.WriteAllText(coreEntry, "# original core");
        Directory.CreateDirectory(existingNode);
        File.WriteAllText(Path.Combine(existingNode, "settings.txt"), "original");
        File.WriteAllText(Path.Combine(root, ".anima-constraints.txt"), "fixture==1");
        var workflows = Directory.CreateDirectory(Path.Combine(root, "user", "default", "workflows")).FullName;
        File.WriteAllText(Path.Combine(workflows, "user-workflow.json"), "user data");
        NodeInstallPlan[] nodes = [new(node, existingNode, true), new(node with { Id = "missing" }, missingNode, false)];
        var volume = DownloadDiskSpace.VolumeRoot(directory);
        try
        {
            await ExternalRepairBackup.EnsureAsync(repair, nodes, [new(volume, long.MaxValue / 2, 0)], _ => { }, default);
            throw new Exception("insufficient backup disk should block repair");
        }
        catch (IOException error) when (error.Message.Contains("修复备份需")) { Check(true, "backup space admission includes room for the reviewed install"); }
        var backup = await ExternalRepairBackup.EnsureAsync(repair, nodes, [], _ => { }, default);
        Check(File.ReadAllText(Path.Combine(backup, "configuration", ".anima-constraints.txt")) == "fixture==1"
            && File.Exists(Path.Combine(backup, "python", "Scripts", "python.exe"))
            && !Directory.Exists(Path.Combine(backup, "configuration", "user"))
            && File.ReadAllText(Path.Combine(backup, "恢复说明.txt")).Contains("原先不存在：" + missingNode),
            "external repair saves private Python, environment configuration and original node absence, excluding user workflows");
        File.WriteAllText(Path.Combine(existingNode, "settings.txt"), "changed by repair");
        Directory.CreateDirectory(missingNode);
        var reused = await ExternalRepairBackup.EnsureAsync(repair, nodes, [], _ => { }, default);
        Check(reused == backup && File.ReadAllText(Path.Combine(backup, "nodes", "fixture", "settings.txt")) == "original"
            && !Directory.Exists(Path.Combine(backup, "nodes", "missing")), "retry retains the first verified pre-repair backup");

        var backedUpSettings = Path.Combine(backup, "nodes", "fixture", "settings.txt");
        File.WriteAllText(backedUpSettings, "tampered");
        await Reject(() => ExternalRepairBackup.EnsureAsync(repair, nodes, [], _ => { }, default),
            "external backup rejects same-length corruption");
        File.WriteAllText(backedUpSettings, "original");
        var extra = Directory.CreateDirectory(Path.Combine(backup, "nodes", "fixture", "extra")).FullName;
        await Reject(() => ExternalRepairBackup.EnsureAsync(repair, nodes, [], _ => { }, default),
            "external backup rejects an unexpected empty directory");
        Directory.Delete(extra);

        var settings = Path.Combine(existingNode, "settings.txt");
        File.WriteAllText(settings, "original");
        Directory.Delete(missingNode);
        var stateDir = Path.Combine(directory, "external-state");
        await ExternalRepairBackup.BeginTransactionAsync(repair, stateDir, backup, default);
        Check((await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default)) is { Status: "applying", CanRestore: true },
            "a durable interrupted repair with no live changes can be verified and closed");
        File.WriteAllText(settings, "post-repair");
        Directory.CreateDirectory(missingNode);
        File.WriteAllText(Path.Combine(missingNode, "new.txt"), "installed by repair");
        Check((await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default)) is { Status: "needs-review", CanRestore: false },
            "a partially written external environment cannot be automatically overwritten without completed evidence");
        await ExternalRepairBackup.CompleteTransactionAsync(external, stateDir, repair.ExternalRepairBackupId, default);
        var review = await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default);
        Check(review is { Status: "applied", CanRestore: true } && review.AffectedPaths.SequenceEqual([existingNode, missingNode]),
            "a completed repair previews its exact changed targets");
        File.WriteAllText(settings, "user-edited");
        await Reject(() => ExternalRepairBackup.RestoreCoreAsync(external, stateDir, review!, NoOperation, _ => { }, default, NoOperation),
            "external restore stops for same-length user changes after plan confirmation");
        Check(File.ReadAllText(settings) == "user-edited" && File.Exists(Path.Combine(missingNode, "new.txt")),
            "a conflict preserves all live targets");
        File.WriteAllText(settings, "post-repair");
        File.WriteAllText(coreEntry, "# replaced core");
        Check((await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default)) is { Status: "needs-review", CanRestore: false },
            "external restore blocks when core startup changes independently");
        File.WriteAllText(coreEntry, "# original core");

        var coreKey = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(root.ToUpperInvariant()))).ToLowerInvariant();
        var corePointer = Path.Combine(stateDir, "comfy-updates", coreKey + ".json");
        JsonFile.Write(corePointer, new ComfyUpdateBackup(root, external.Python, "previous", "new", directory, [], [], "complete", DateTimeOffset.UtcNow));
        Check((await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default)) is { Status: "needs-review", CanRestore: false },
            "external restore cannot run ahead of a newer completed core update");
        File.Delete(corePointer);

        JsonFile.Write(Path.Combine(stateDir, "restore-fixture-config.json"), external);
        var crashStart = new ProcessStartInfo("dotnet") { WorkingDirectory = directory, UseShellExecute = false, CreateNoWindow = true };
        crashStart.ArgumentList.Add(typeof(InstallationDependencyRecoveryTests).Assembly.Location);
        crashStart.ArgumentList.Add("--interrupt-external-restore-fixture");
        crashStart.ArgumentList.Add(stateDir);
        using var restoreProcess = Process.Start(crashStart)!;
        using var restoreTimeout = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        await restoreProcess.WaitForExitAsync(restoreTimeout.Token);
        Check(restoreProcess.ExitCode == 93 && !Directory.Exists(existingNode), "a terminated restore leaves the first directory safely preserved between renames");
        var retry = await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default);
        Check(retry is { Status: "restoring", CanRestore: true }, "restarting recognizes exact staged and preserved directory contents");
        await Reject(() => ExternalRepairBackup.RestoreCoreAsync(external, stateDir, retry!,
            (_, _) => throw new IOException("fixture validation failure"), _ => { }, default, NoOperation),
            "restore reports failed runtime validation after the files are recovered");
        var validateOnly = await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default);
        Check(validateOnly is { Status: "awaiting-validation", CanRestore: true } && validateOnly.Message.Contains("fixture validation failure")
            && File.ReadAllText(settings) == "original" && !Directory.Exists(missingNode),
            "the restored files and validation-pending state survive a failed verification");
        await ExternalRepairBackup.RestoreCoreAsync(external, stateDir, validateOnly!, async (target, ct) =>
        {
            await Commands.Run(target.Python, ["-I", "-B", "--version"], target.ComfyRoot, null, ct);
        }, _ => { }, default, NoOperation);
        Check((await ExternalRepairBackup.ReviewLatestAsync(external, stateDir, default)) is { Status: "restored", CanRestore: false }
            && File.ReadAllText(Path.Combine(workflows, "user-workflow.json")) == "user data"
            && Directory.EnumerateFiles(root, "settings.txt", SearchOption.AllDirectories).Any(path => path.Contains(".atelier-external-recovery-")
                && File.ReadAllText(path) == "post-repair"), "verified recovery preserves the replaced contents and leaves user workflows untouched");

        var legacy = repair with { ExternalRepairBackupId = Guid.NewGuid().ToString("N") };
        var oldBackup = WriteLegacyBackup(legacy, external, nodes);
        var oldSettings = Path.Combine(oldBackup, "nodes", "fixture", "settings.txt");
        File.WriteAllText(oldSettings, "tampered");
        await Reject(() => ExternalRepairBackup.EnsureAsync(legacy, nodes, [], _ => { }, default),
            "old byte-count backup with same-size differences cannot be promoted");
        File.WriteAllText(oldSettings, "original");
        var upgraded = await ExternalRepairBackup.EnsureAsync(legacy, nodes, [], _ => { }, default);
        var oldManifest = Path.Combine(upgraded, "manifest.json");
        var migrated = JsonFile.Read<JsonElement>(oldManifest);
        Check(migrated.GetProperty("formatVersion").GetInt32() == 1 && File.Exists(JsonFile.PreviousPath(oldManifest))
            && File.Exists(Path.Combine(upgraded, "configuration", "user", "default", "workflows", "user-workflow.json")),
            "an unchanged old backup is upgraded without discarding its historical receipt or extra user files");

        external.ExternalEnvironmentMode = "readOnly";
        var readOnly = repair with { ConfigurationJson = JsonSerializer.Serialize(external, JsonFile.Options), ExternalRepairBackupId = "" };
        Check(ExternalRepairBackup.Preview(readOnly) == "" && ExternalRepairBackup.Preview(repair).Contains(backup),
            "only explicit repair advertises an environment backup and its exact location");
        return count;

        async Task Reject(Func<Task> action, string message)
        {
            try { await action(); }
            catch (Exception error) when (error is IOException or InvalidDataException or InvalidOperationException)
            { Check(true, message); return; }
            throw new Exception(message);
        }
    }

    private static string WriteLegacyBackup(InstallationPlan plan, LauncherConfig config, NodeInstallPlan[] nodes)
    {
        var destination = Directory.CreateDirectory(Path.Combine(plan.RuntimeRoot, "external-repair-backups", plan.ExternalRepairBackupId)).FullName;
        var sources = new List<(string Original, string Copy)> { (ComfyUpdateCoordinator.IndependentPythonDirectory(config), "python") };
        sources.AddRange(nodes.OrderBy(item => item.Repository.Id, StringComparer.Ordinal).Select(item => (item.Directory, "nodes/" + item.Repository.Id)));
        var originalConfigurations = ComfyUpdateCoordinator.ConfigurationPaths.Concat([".anima-constraints.txt", ".anima-revision.json",
            "custom_nodes/skip_download_model", "custom_nodes/" + ResourceInspectionExtension.DirectoryName]);
        sources.AddRange(originalConfigurations.Select(relative => (Safety.Under(config.ComfyRoot, relative), "configuration/" + relative)));
        var targets = sources.Select(item =>
        {
            var isDirectory = Directory.Exists(item.Original);
            var existed = isDirectory || File.Exists(item.Original);
            var bytes = 0L;
            if (existed)
            {
                var target = Safety.Under(destination, item.Copy);
                Directory.CreateDirectory(Path.GetDirectoryName(target)!);
                if (isDirectory)
                {
                    ComfyUpdateCoordinator.CopyDirectory(item.Original, target, default);
                    bytes = ComfyUpdateCoordinator.DirectoryBytes(item.Original);
                }
                else
                {
                    File.Copy(item.Original, target);
                    bytes = new FileInfo(item.Original).Length;
                }
            }
            return new { item.Original, item.Copy, Existed = existed, IsDirectory = isDirectory, Bytes = bytes };
        }).ToArray();
        var bindingBytes = JsonSerializer.SerializeToUtf8Bytes(new
        {
            plan.ExternalRepairBackupId, Root = Path.GetFullPath(config.ComfyRoot), Python = config.Python, plan.Purpose,
            Sources = sources.Select(item => new { item.Original, item.Copy }),
            Nodes = nodes.OrderBy(node => node.Repository.Id, StringComparer.Ordinal).Select(node => node.Repository)
        }, JsonFile.Options);
        JsonFile.Write(Path.Combine(destination, "manifest.json"), new
        {
            Binding = Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(bindingBytes)), Created = DateTimeOffset.UtcNow, Targets = targets
        });
        File.WriteAllText(Path.Combine(destination, "恢复说明.txt"), "Legacy fixture");
        return destination;
    }
}
