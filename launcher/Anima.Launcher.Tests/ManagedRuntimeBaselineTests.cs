using Anima.Launcher.Core;

internal static class ManagedRuntimeBaselineTests
{
    public static async Task<int> Run(string work, RuntimeManifest manifest)
    {
        var checks = 0;
        void Check(bool condition, string label)
        {
            if (!condition) throw new Exception("FAIL: " + label);
            checks++;
            Console.WriteLine("PASS: " + label);
        }
        void Reject<T>(Action action, string label) where T : Exception
        {
            try { action(); }
            catch (T) { Check(true, label); return; }
            throw new Exception("Expected rejection: " + label);
        }

        Artifact[] Wheels(string flavor, string abi, char hash) => ManagedRuntimeBaseline.GpuPackages.Select(package =>
        {
            var name = $"{package}-2.11.0+{flavor}-{abi}-{abi}-win_amd64.whl";
            return new Artifact(package, $"https://download.pytorch.org/whl/{flavor}/{name}", 100000, new string(hash, 64), name);
        }).ToArray();
        var legacy = manifest with
        {
            Nodes = [], Tools = [], PythonVersion = "3.11.9", PythonRuntime = null, BootstrapConstraints = null, ManagedBaseConstraints = null,
            TorchWheels = Wheels("cu128", "cp311", 'd'), TorchIndex = "https://download.pytorch.org/whl/cu128",
            PythonConstraints = ["torch==2.11.0+cu128", "torchvision==2.11.0+cu128", "torchaudio==2.11.0+cu128"]
        };
        var historicalPython = PythonRuntimeInstallation.Resolve(legacy);
        string[] modernPins = ["torch==2.11.0+cu132", "torchvision==2.11.0+cu132", "torchaudio==2.11.0+cu132", "setuptools==84.2.1", "av==19.0.2", "wheel==0.48.0"];
        var modern = legacy with
        {
            PythonVersion = "3.14.10", PythonRuntime = historicalPython with
            {
                Version = "3.14.10", Build = "20261201", InstallationKey = "cpython-3.14.10-windows-x86_64-none",
                Artifact = historicalPython.Artifact with
                {
                    FileName = "cpython-3.14.10-fixture.tar.gz", Sha256 = new string('e', 64), ExecutableSha256 = new string('b', 64)
                }
            },
            TorchWheels = Wheels("cu132", "cp314", 'a'), TorchIndex = "https://download.pytorch.org/whl/cu132",
            PythonConstraints = modernPins, BootstrapConstraints = ["setuptools==84.2.1", "av==19.0.2", "wheel==0.48.0"],
            ManagedBaseConstraints = [.. modernPins, "pip==26.3", "numpy==2.5.5"]
        };
        Check(historicalPython.Version == "3.11.9" && historicalPython.Artifact.ExecutableSha256.Length == 0,
            "legacy plans without an inline archive resolve the historical Python 3.11.9 artifact and installation path");
        Reject<InvalidDataException>(() => _ = PythonRuntimeInstallation.Resolve(modern with { PythonRuntime = null }),
            "a newer Python plan without its frozen artifact does not silently borrow the legacy archive");
        Check(PythonRuntimeInstallation.ExecutablePath(work, modern.PythonRuntime!).Contains(modern.PythonRuntime!.Artifact.Sha256, StringComparison.Ordinal)
            && PythonRuntimeInstallation.ExecutablePath(work, historicalPython).EndsWith(Path.Combine("python", historicalPython.InstallationKey, "python.exe"), StringComparison.Ordinal),
            "same-version managed archives have content-addressed executable roots while historic runtime paths are retained");

        var config = new LauncherConfig { InstallRoot = Path.Combine(work, "baseline-transition") };
        var state = Path.Combine(work, "baseline-state");
        var oldPlan = await InstallationPlanner.ResolveStableAsync(InstallationPlanner.Create(config, legacy, state, true), legacy, state, default);
        JsonFile.Write(Path.Combine(oldPlan.ComfyRoot, ".anima-revision.json"), legacy.Comfy);
        var pendingNew = InstallationPlanner.Create(config, modern, state, true);
        var resumed = await InstallationPlanner.ResolveStableAsync(pendingNew, modern, state, default, newReview: true);
        Check(resumed.ResolvedRuntime!.PythonVersion == legacy.PythonVersion && resumed.ResolvedRuntime.TorchIndex == legacy.TorchIndex
            && resumed.Dependencies!.BootstrapConstraints is null && resumed.Downloads.Select(file => file.Destination)
                .Order(StringComparer.Ordinal).SequenceEqual(oldPlan.Downloads.Select(file => file.Destination).Order(StringComparer.Ordinal))
            && !resumed.Downloads.Any(file => file.Sha256 == modern.TorchWheels[0].Sha256),
            "a pending legacy root retains exact frozen Python, CUDA, and artifact budget after upgrading the launcher");
        var reviewedRoot = config.Clone();
        reviewedRoot.InstallRoot = Path.Combine(work, "unstarted-legacy-review");
        var oldReview = await InstallationPlanner.ResolveStableAsync(InstallationPlanner.Create(reviewedRoot, legacy, state, true), legacy, state, default);
        var replacedReview = await InstallationPlanner.ResolveStableAsync(InstallationPlanner.Create(reviewedRoot, modern, state, true), modern, state, default, newReview: true);
        Check(replacedReview.ResolvedRuntime!.PythonVersion == modern.PythonVersion && oldReview.ResolvedRuntime!.PythonVersion == legacy.PythonVersion,
            "explicitly re-reviewing an untouched root uses the new baseline without altering the frozen old plan");
        var newConfig = config.Clone();
        newConfig.InstallRoot = Path.Combine(work, "fresh-baseline");
        var fresh = await InstallationPlanner.ResolveStableAsync(InstallationPlanner.Create(newConfig, modern, state, true), modern, state, default);
        Check(fresh.ResolvedRuntime!.PythonVersion == modern.PythonVersion && fresh.Dependencies!.BootstrapConstraints!.SequenceEqual(modern.BootstrapConstraints!)
            && modern.BootstrapConstraints!.All(fresh.Dependencies.Constraints.Contains),
            "a newly reviewed empty root freezes all three bootstrap packages with the modern CUDA trio");
        Check(fresh.Dependencies!.ManagedBaseConstraints!.SequenceEqual(modern.ManagedBaseConstraints!)
            && modern.ManagedBaseConstraints!.All(fresh.Dependencies.Constraints.Contains),
            "the managed base lock is present before the first dependency solve and is bound to the reviewed plan");
        var priorModern = fresh.Dependencies with { ManagedBaseConstraints = null };
        Reject<InstallationPlanChangedException>(() => InstallationDependencyRecovery.ValidateInputs(priorModern, fresh.Dependencies),
            "a modern checkpoint without the full base lock cannot stand in for a newer approved plan");
        Check(DependencyInstallation.PlanIdentity(fresh.Dependencies) != DependencyInstallation.PlanIdentity(priorModern),
            "a different base lock cannot reuse prepared dependency work from the same environment");
        Reject<InstallationPlanChangedException>(() => ManagedRuntimeBaseline.RequireVersions(["numpy==2.5.5"], ["numpy==2.5.4"],
            allowMissing: true, "fixture"), "optional scope cannot authorize a different installed version of a base package");
        Reject<InstallationPlanChangedException>(() => InstallationDependencyRecovery.ValidateInputs(oldPlan.Dependencies!, fresh.Dependencies!),
            "a same-Comfy-commit old checkpoint cannot replace the modern managed dependency plan");
        var wrongGpu = fresh.Dependencies! with { Constraints = [.. oldPlan.Dependencies!.Constraints, .. modern.BootstrapConstraints!] };
        Reject<InstallationPlanChangedException>(() => InstallationDependencyRecovery.ValidateInputs(wrongGpu, fresh.Dependencies!),
            "a same-public-version GPU checkpoint with the wrong CUDA suffix is declined");
        Check(DependencyInstallation.PlanIdentity(fresh.Dependencies!) != DependencyInstallation.PlanIdentity(fresh.Dependencies! with { BootstrapConstraints = null }),
            "managed bootstrap contracts and legacy plans cannot share a prepared dependency checkpoint identity");
        var repairConfig = oldPlan.CreateConfig();
        repairConfig.ManagedComfy = true;
        var installed = ManagedRuntimeBaseline.GpuConstraints(modern).Append("setuptools==84.2.2");
        Check(ManagedRuntimeBaseline.ExistingBootstrap(repairConfig, modern, installed).SequenceEqual(["setuptools==84.2.2", "av==19.0.2", "wheel==0.48.0"]),
            "managed repair preserves already installed bootstrap versions and selects only missing packages from the matched baseline");
        Check(ManagedRuntimeBaseline.ExistingBootstrap(repairConfig, modern, ManagedRuntimeBaseline.GpuConstraints(legacy)).Length == 0,
            "the new bootstrap constraints never leak into a previously managed legacy CUDA environment");
        repairConfig.ExternalEnvironmentMode = "repair";
        Check(ManagedRuntimeBaseline.ExistingBootstrap(repairConfig, modern, installed).Length == 0,
            "external repair never inherits fresh managed Python package requirements");
        return checks;
    }
}
