using Anima.Launcher.Core;

internal static class ManagedGpuTests
{
    // Offline release metadata forces the install plan down the production
    // bundled-commit path. Never install a package or use the machine's GPU.
    private sealed class Offline : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
            => throw new HttpRequestException("offline fixture");
    }

    private static RuntimeManifest Preset(RuntimeManifest source, bool legacy)
    {
        var build = legacy ? "cu128" : "cu130";
        var torch = legacy ? "2.11.0" : "2.13.0";
        var vision = legacy ? "0.26.0" : "0.28.0";
        const string audio = "2.11.0";
        var index = "https://download.pytorch.org/whl/" + build;
        var packages = new[] { ("torch", torch), ("torchvision", vision), ("torchaudio", audio) };
        Artifact Wheel(string name, string version, int i)
        {
            var executable = $"{name}-{version}+{build}-cp311-cp311-win_amd64.whl";
            return new(name, index + "/" + Uri.EscapeDataString(executable), (legacy ? 2000 : 1000) + i,
                new string((char)((legacy ? 'a' : 'd') + i), 64), executable);
        }
        return source with
        {
            Nodes = [], TorchIndex = index, TorchVersion = torch, TorchVisionVersion = vision, TorchAudioVersion = audio,
            TorchWheels = packages.Select((p, i) => Wheel(p.Item1, p.Item2, i)).ToArray(),
            PythonConstraints = packages.Select(p => $"{p.Item1}=={p.Item2}+{build}").ToArray(),
        };
    }

    public static async Task<int> Run(string work, RuntimeManifest template)
    {
        var state = Path.Combine(work, "gpu-plan");
        var config = new LauncherConfig { InstallRoot = Path.Combine(work, "gpu-install") };
        var old = Preset(template, true);
        var current = Preset(template, false);
        using var offline = new HttpClient(new Offline());
        using var releases = new ComfyReleases(offline);
        using var nodes = new NodeReleases(offline);
        var failures = new List<string>();
        int passed = 0;
        void Check(bool condition, string label)
        {
            if (condition) passed++;
            else failures.Add(label);
        }
        async Task Reject(Func<Task> action, string label)
        {
            try { await action(); }
            catch (InvalidDataException) { passed++; return; }
            failures.Add(label);
        }
        Task<InstallationPlan> Resolve(InstallationPlan plan, RuntimeManifest runtime) =>
            InstallationPlanner.ResolveStableAsync(plan, runtime, state, default, releases, nodes, newReview: true);
        InstallationPlan Review(RuntimeManifest runtime) => InstallationPlanner.Create(config, runtime, state, true);

        var original = await Resolve(Review(old), old);
        var resumed = await Resolve(Review(current), current);
        Check(resumed.ResolvedRuntime!.TorchIndex == old.TorchIndex &&
            resumed.Dependencies!.Constraints.SequenceEqual(old.PythonConstraints), "saved runtime and constraints");
        Check(resumed.EstimatedDownloadBytes == original.EstimatedDownloadBytes &&
            old.TorchWheels.All(w => resumed.Downloads.Any(a => a.Sha256 == w.Sha256 && a.Size == w.Size)) &&
            !current.TorchWheels.Any(w => resumed.Downloads.Any(a => a.Sha256 == w.Sha256)),
            "resume shows only the reviewed GPU archives and sizes");

        var extra = template.Nodes.First(n => n.Id == "ComfyUI-KJNodes");
        var expanded = current with { Nodes = [extra] };
        var enlarged = await Resolve(Review(expanded), expanded);
        Check(enlarged.ResolvedRuntime!.Nodes.Any(n => n.Id == extra.Id) &&
            enlarged.ResolvedRuntime.TorchVersion == old.TorchVersion &&
            enlarged.ResolvedRuntime.TorchVisionVersion == old.TorchVisionVersion &&
            enlarged.ResolvedRuntime.TorchAudioVersion == old.TorchAudioVersion &&
            enlarged.ResolvedRuntime.TorchIndex == old.TorchIndex &&
            enlarged.ResolvedRuntime.TorchWheels.Select(w => w.Sha256).SequenceEqual(old.TorchWheels.Select(w => w.Sha256)) &&
            enlarged.Dependencies!.Constraints.SequenceEqual(old.PythonConstraints),
            "selecting another node cannot change the reviewed GPU build");
        Check((await Resolve(original, current)).ResolvedRuntime!.TorchIndex == old.TorchIndex,
            "reopening an exact owner keeps its reviewed runtime");

        var different = original.Dependencies! with { Constraints = current.PythonConstraints };
        await Reject(() =>
        {
            InstallationDependencyRecovery.ValidateInputs(original.Dependencies!, different);
            return Task.CompletedTask;
        }, "checkpoint for another GPU build is rejected before installation");

        await Reject(() => Resolve(original with { ResolvedRuntime = current, Dependencies = different }, current),
            "an older download task may not overwrite the restored plan for the same root and core commit");

        var orphanConfig = new LauncherConfig { InstallRoot = Path.Combine(work, "gpu-orphan") };
        var orphan = InstallationPlanner.Create(orphanConfig, current, state, true);
        Directory.CreateDirectory(orphan.ComfyRoot);
        JsonFile.Write(Path.Combine(orphan.ComfyRoot, ".anima-revision.json"), old.Comfy);
        await Reject(() => Resolve(orphan, current), "a previous root missing its frozen GPU plan cannot adopt new wheels");

        var freshConfig = new LauncherConfig { InstallRoot = Path.Combine(work, "gpu-new") };
        var fresh = await Resolve(InstallationPlanner.Create(freshConfig, current, state, true), current);
        Check(fresh.ResolvedRuntime!.TorchIndex == current.TorchIndex &&
            fresh.Dependencies!.Constraints.SequenceEqual(current.PythonConstraints) &&
            current.TorchWheels.All(w => fresh.Downloads.Any(a => a.Sha256 == w.Sha256)), "new environment uses current build");
        Check(InstallationPlanner.IsNvidiaDriverSupported("570.65", resumed.ResolvedRuntime) &&
            !InstallationPlanner.IsNvidiaDriverSupported("570.64", resumed.ResolvedRuntime) &&
            !InstallationPlanner.IsNvidiaDriverSupported("579.99", fresh.ResolvedRuntime) &&
            InstallationPlanner.IsNvidiaDriverSupported("580.00", fresh.ResolvedRuntime), "driver follows the frozen wheels");
        Check(InstallationPlanner.SupportsCuda13("7.5") &&
            !InstallationPlanner.SupportsCuda13("7.0") &&
            !InstallationPlanner.SupportsCuda13("N/A") &&
            !InstallationPlanner.SupportsCuda13(""), "CUDA 13 requires at least Turing");
        var deep = Path.Combine(@"D:\", new string('a', 62));
        Check(InstallationPlanner.MayExceedPackagePathLimit(fresh with { ComfyRoot = deep }) &&
            !InstallationPlanner.MayExceedPackagePathLimit(resumed with { ComfyRoot = deep }) &&
            !InstallationPlanner.MayExceedPackagePathLimit(fresh with { ComfyRoot = @"D:\ai\ComfyUI" }),
            "path warning accounts for real CUDA 13 wheel paths");
        ManagedGpu.CheckPreset(template, null);
        await Reject(() =>
        {
            ManagedGpu.CheckPreset(old with { TorchWheels = current.TorchWheels }, original.Dependencies);
            return Task.CompletedTask;
        }, "a mixed archive list is rejected");
        var site = Directory.CreateDirectory(Path.Combine(fresh.ComfyRoot, ".venv", "Lib", "site-packages"));
        var constraints = Path.Combine(fresh.ComfyRoot, ".anima-constraints.txt");
        void CheckOld() => ManagedGpu.CheckDestination(fresh.ComfyRoot, old);
        Task CheckNew()
        {
            ManagedGpu.CheckDestination(fresh.ComfyRoot, current);
            return Task.CompletedTask;
        }
        File.WriteAllLines(constraints, old.PythonConstraints);
        CheckOld();
        await Reject(CheckNew, "a reviewed plan cannot overwrite a different lock");
        Check(File.ReadAllLines(constraints).SequenceEqual(old.PythonConstraints), "previous lock is intact");
        File.Delete(constraints);
        site.CreateSubdirectory("torch");
        await Reject(CheckNew, "unknown module without package metadata");
        var metadata = site.CreateSubdirectory("torch-2.11.0+cu128.dist-info");
        var path = Path.Combine(metadata.FullName, "METADATA");
        File.WriteAllText(path, "Metadata-Version: 2.1\nName: torch\nVersion: 2.11.0+cu128\n\nVersion: 2.13.0+cu130\n");
        CheckOld();
        await Reject(CheckNew, "checked destination no longer matches the plan");
        site.CreateSubdirectory("torch-2.13.0+cu130.dist-info");
        await Reject(() =>
        {
            CheckOld();
            return Task.CompletedTask;
        }, "ambiguous installed package metadata");
        var alternate = Path.Combine(work, "outside");
        var overrides = new Dictionary<string, string>
        {
            ["PYTHONPATH"] = alternate, ["PIP_USER"] = "1", ["PIP_TARGET"] = alternate, ["PIP_PREFIX"] = alternate,
            ["PIP_PYTHON"] = alternate, ["PIP_ROOT"] = alternate, ["UV_TARGET"] = alternate, ["UV_PREFIX"] = alternate,
        };
        var python = Path.Combine(work, "gpu-install", ".venv", "Scripts", "python.exe");
        foreach (var command in new[]
        {
            Commands.Info(python, ["-m", "pip", "install", "torch"], work, overrides),
            Commands.Info("uv.exe", ["pip", "install", "--python", python, "torch"], work, overrides),
        })
        {
            Check(!command.Environment.Values.Contains(alternate) && command.Environment["PIP_USER"] == "0",
                "pinned package installation must ignore inherited destinations");
        }
        var userLaunch = Commands.Info(python, ["main.py"], work, overrides);
        Check(userLaunch.Environment["PYTHONPATH"] == alternate && overrides["PIP_USER"] == "1",
            "unrelated launches and caller environment are unchanged");

        var repair = Directory.CreateDirectory(Path.Combine(work, "gpu-repair")).FullName;
        await Commands.Run(Commands.Find("python.exe") ?? throw new IOException("Missing Python"),
            ["-I", "-B", "-m", "venv", "--without-pip", ".venv"], repair, null, default);
        var target = new LauncherConfig { ComfyRoot = repair, Python = Path.Combine(repair, ".venv", "Scripts", "python.exe") };
        Check(await ManagedGpu.InstalledPinsAsync(target, false, default) == "", "genuinely empty environment permits explicit repair");
        async Task Unknown()
        {
            try { await ManagedGpu.InstalledPinsAsync(target, false, default); }
            catch (InvalidOperationException ex) when (ex.Message.Contains("PyTorch")) { passed++; return; }
            failures.Add("repair may not overwrite an unknown original GPU stack");
        }
        var existingFile = Path.Combine(repair, ".anima-constraints.txt");
        File.WriteAllLines(existingFile, old.PythonConstraints);
        await Unknown();
        Check(File.ReadAllLines(existingFile).SequenceEqual(old.PythonConstraints), "old pins retained");
        File.Delete(existingFile);
        var orphanModule = Directory.CreateDirectory(Path.Combine(repair, ".venv", "Lib", "site-packages", "torch"));
        File.WriteAllText(Path.Combine(orphanModule.FullName, "__init__.py"), "raise RuntimeError('do not import')");
        await Unknown();
        if (failures.Count > 0) throw new Exception("GPU planning: " + string.Join(" | ", failures));
        return passed;
    }
}
