using Anima.Launcher.Core;
using System.Text.Json;

internal static class ImportedPipHealthTests
{
    public static async Task<int> Run(string work, string repository)
    {
        var checks = 0;
        void Check(bool value, string label)
        {
            if (!value) throw new Exception("FAIL: " + label);
            checks++;
            Console.WriteLine("PASS: " + label);
        }
        var root = Directory.CreateDirectory(Path.Combine(work, "imported-pip-health")).FullName;
        var host = Path.Combine(repository, ".venv", "Scripts", "python.exe");
        if (!File.Exists(host)) host = Commands.Find("python.exe") ?? throw new FileNotFoundException("Python is required for pip health tests.");
        var venv = Path.Combine(root, "venv");
        // ensurepip only reads the interpreter's bundled wheels. The fixture uses real pip
        // checks and installed metadata without a network connection or user site-packages.
        await Commands.Run(host, ["-I", "-m", "venv", venv], root, null, default, timeout: TimeSpan.FromMinutes(2));
        var config = new LauncherConfig { ComfyRoot = root, Python = Path.Combine(venv, "Scripts", "python.exe"), ExternalEnvironmentMode = "repair" };
        var site = Path.Combine(venv, "Lib", "site-packages");
        string Install(string name, string[]? requires = null, string[]? extras = null)
        {
            var dist = Directory.CreateDirectory(Path.Combine(site, name.Replace('-', '_') + "-1.0.dist-info")).FullName;
            File.WriteAllLines(Path.Combine(dist, "METADATA"), new[] { "Metadata-Version: 2.1", "Name: " + name, "Version: 1.0" }
                .Concat((extras ?? []).Select(extra => "Provides-Extra: " + extra))
                .Concat((requires ?? []).Select(required => "Requires-Dist: " + required)).Append(""));
            return dist;
        }
        Install("third-party-node", ["absent-library>=2"]);
        Install("other-node", ["library-with-old-version>=2"]);
        Install("library-with-old-version");
        Install("feature-entry", ["feature-middle[deep]"]);
        Install("feature-middle", ["third-party-node; extra == 'deep'"], ["deep"]);
        Install("optional-entry", ["feature-entry; extra == 'image'"], ["image"]);
        var baseline = await ImportedPipHealth.CaptureAsync(config, default);
        Check(baseline.Length == 2, "real pip check captures both pre-existing missing and version conflicts");
        var snapshot = new ComfyDependencySnapshot(new string('0', 40), "", "", []) { ImportedPipBaseline = baseline };
        async Task Reject(LauncherConfig target, ComfyDependencySnapshot plan, string expected, string label)
        {
            try { await ImportedPipHealth.ValidateAsync(target, plan, default); }
            catch (Exception ex) when (ex is IOException or InvalidDataException or InvalidOperationException)
            {
                Check(ex.ToString().Contains(expected, StringComparison.OrdinalIgnoreCase), label + " (affected package reported)");
                return;
            }
            throw new Exception("FAIL: " + label);
        }
        await ImportedPipHealth.ValidateAsync(config, snapshot with { ImportedPipRoots = ["optional-entry", "feature-entry; python_version<'1'"] }, default);
        Check(true, "an imported repair preserves unrelated baseline conflicts and respects inactive extras and markers");
        await Reject(config, snapshot with { ImportedPipRoots = ["third_party_node>=1"] }, "third-party-node", "a planned requirement owns a pre-existing error");
        await Reject(config, snapshot with { ImportedPipRoots = ["library-with-old-version"] }, "other-node", "a planned dependency cannot leave an outside owner incompatible");
        await Reject(config, snapshot with { ImportedPipRoots = ["optional-entry[image]"] }, "third-party-node", "extras propagate transitively to the affected third-level package");
        await Reject(config, snapshot with { Packages = [new() { Name = "Feature_Entry", Version = "1.0" }] }, "third-party-node", "a resolved package is also a root for transitive validation");
        var original = await DependencyPlans.InventoryAsync(config, default);
        var previous = original.Select(entry => entry == "feature-entry==1.0" ? "feature-entry==0.9" : entry).ToArray();
        await Reject(config, snapshot with { EnvironmentPackages = previous }, "third-party-node", "packages changed during installation also bring their dependencies into scope");
        var backup = Path.Combine(work, "pip-health-backup");
        var backupSite = Path.Combine(backup, "python", "Lib", "site-packages");
        ComfyUpdateCoordinator.CopyDirectory(site, backupSite, default);
        var hook = Path.Combine(work, "unexpected-pth-execution");
        File.WriteAllText(Path.Combine(backupSite, "fixture-hook.pth"), $"import pathlib; pathlib.Path({JsonSerializer.Serialize(hook)}).touch()\n");
        var newProblem = Install("new-broken-node", ["new-missing-library"]);
        await Reject(config, snapshot, "new-broken-node", "an unrelated problem introduced after the review is rejected");
        Check((await ImportedPipHealth.FromRepairBackupAsync(config, backup, default)).SequenceEqual(baseline) && !File.Exists(hook),
            "resuming from the original backup recovers old findings without adopting a live conflict or executing backup .pth hooks");
        Directory.Delete(newProblem, true);
        await Reject(config, snapshot with { ImportedPipBaseline = null }, "third-party-node", "legacy import snapshots without a baseline require full pip health");
        var fresh = config.Clone();
        fresh.ExternalEnvironmentMode = null;
        fresh.ManagedComfy = true;
        await Reject(fresh, snapshot, "third-party-node", "fresh or managed installations remain strict even if a baseline is present");
        Directory.Move(Path.Combine(site, "pip"), Path.Combine(site, "disabled-pip-fixture"));
        try { await ImportedPipHealth.CaptureAsync(config, default); }
        catch (Exception ex) when (ex is IOException or InvalidDataException or InvalidOperationException)
        {
            Check(true, "an unavailable pip command cannot become a baseline finding");
            return checks;
        }
        throw new Exception("FAIL: missing pip was accepted as a baseline");
    }
}
