using System.Text.Json;
using Anima.Launcher.Core;

internal static class RuntimeArtifactPlanningTests
{
    public static async Task<int> Run(string work, RuntimeManifest runtime)
    {
        var count = 0;
        void Check(bool value, string label) { if (!value) throw new Exception("FAIL: " + label); count++; Console.WriteLine("PASS: " + label); }
        Check(ComfyLaunchArguments.NvidiaDevices(["--cuda-device", "1,0"], "GPU-inherited") == (true, "1,0")
            && ComfyLaunchArguments.NvidiaDevices(["--cuda-device=all", "--default-device=1"], "GPU-inherited") == (true, "GPU-inherited")
            && ComfyLaunchArguments.NvidiaDevices(["--default-device=2"], null).Visibility?.Split(',').Take(4).SequenceEqual(["2", "0", "1", "3"]) == true
            && !ComfyLaunchArguments.NvidiaDevices(["--cpu", "--cuda-device=1"], null).Enabled,
            "native verification mirrors the configured CUDA subset, order and non-CUDA backend");
        async Task Reject(Func<Task> operation, string label)
        {
            try { await operation(); }
            catch (InvalidOperationException) { Check(true, label); return; }
            catch (InvalidDataException) { Check(true, label); return; }
            throw new Exception("Expected rejection: " + label);
        }
        async Task RejectDlss(Func<Task> operation, string label)
        {
            try { await operation(); }
            catch (InvalidOperationException error) when (error.Message.Contains("发布者签名", StringComparison.Ordinal))
            { Check(true, label); return; }
            throw new Exception("Expected DLSS provenance rejection: " + label);
        }
        var directory = Path.Combine(work, "runtime-artifacts");
        var config = new LauncherConfig { ComfyRoot = Path.Combine(directory, "ComfyUI"), RuntimeRoot = Path.Combine(directory, "runtime"),
            Python = Path.Combine(directory, "ComfyUI", ".venv", "Scripts", "python.exe") };
        var original = new InstallationPlan(JsonSerializer.Serialize(config, JsonFile.Options), config.ComfyRoot, config.RuntimeRoot, "anima", true, 0, 0, 0, [])
        { ResolvedRuntime = runtime, RuntimeArtifactsIdentity = RuntimeArtifactPlanning.Identity };
        Task<RuntimeArtifactHost> Host(LauncherConfig _, RuntimeManifest __, bool ___, CancellationToken ____) =>
            Task.FromResult(new RuntimeArtifactHost("cp311", "rtx40", "NVIDIA RTX 4060", "", false));
        var prepared = await RuntimeArtifactPlanning.PrepareAsync(original, runtime, default, Host);
        var catalog = NvidiaRuntimePreparation.Catalog();
        Check(prepared.RuntimeArtifactsPrepared && prepared.FrozenRuntimeArtifacts.Count(item => item.Id.StartsWith("nvidia-vfx")) == 1
            && prepared.FrozenRuntimeArtifacts.Any(item => item.FileName.Contains("cp311-cp311")),
            "native planning freezes exactly the selected ABI rather than all three NVIDIA wheels");
        Check(prepared.FrozenRuntimeArtifacts.All(item => item.Sha256 != catalog.DlssArchive.Sha256)
            && prepared.FrozenRuntimeArtifacts.Any(item => item.Sha256 == catalog.VcRuntime.Sha256)
            && !prepared.FrozenRuntimeArtifacts.Any(item => item.FileName.EndsWith(".rar"))
            && prepared.FrozenRuntimeArtifacts.Any(item => item.Id == SesquiRuntimePreparation.Weight.Id),
            "an implicit pre-policy RTX 40 scope retains VSR, VC runtime and Sesqui but queues no DLSS files");
        Check(prepared.Downloads.Length == prepared.FrozenRuntimeArtifacts.Length && prepared.EstimatedDownloadBytes == prepared.FrozenRuntimeArtifacts.Sum(item => item.Size)
            && prepared.EnvironmentReserveBytes > 2L * 1024 * 1024 * 1024 && prepared.RuntimeReserveBytes > 2L * 1024 * 1024 * 1024,
            "all frozen native artifacts contribute download bytes and both installation and extraction disk reserves");
        var resumed = JsonSerializer.Deserialize<InstallationPlan>(JsonSerializer.Serialize(prepared, JsonFile.Options), JsonFile.Options)!;
        var repeat = await RuntimeArtifactPlanning.PrepareAsync(resumed, runtime, default, (_, _, _, _) => throw new Exception("frozen host must not be reselected"));
        Check(repeat.RuntimeArtifactsIdentity == prepared.RuntimeArtifactsIdentity
            && repeat.Downloads.Select(item => (item.Destination, item.Sha256)).SequenceEqual(prepared.Downloads.Select(item => (item.Destination, item.Sha256)))
            && repeat.EnvironmentReserveBytes == prepared.EnvironmentReserveBytes, "resuming a prepared plan preserves its resources without doubling reserve or changing host selection");
        var legacy = original with { RuntimeArtifactsIdentity = "" };
        Check(ReferenceEquals(await RuntimeArtifactPlanning.PrepareAsync(legacy, runtime, default, (_, _, _, _) => throw new Exception("legacy host probe")), legacy),
            "legacy plans without a native snapshot do not silently gain new runtime downloads");
        await Reject(() => RuntimeArtifactPlanning.PrepareAsync(original with { RuntimeArtifactsIdentity = new string('0', 64) }, runtime, default, Host),
            "a different embedded native catalog refuses the stale plan and preserves the existing installation");
        var oldVfxCatalog = original with { RuntimeArtifactsIdentity = "63170BFA6E930FC2FAAA39F3612FA832032596EB9EC656591C6BC6CA2DD675F0",
            ResourcePolicyVersion = SetupFeatures.PolicyVersion, Features = ["base"] };
        Check(RuntimeArtifactPlanning.MatchesIdentity(oldVfxCatalog) && !RuntimeArtifactPlanning.MatchesIdentity(oldVfxCatalog with { Features = ["base", "nvidia"] }),
            "old VFX runtime receipts require new review only for plans that selected VSR");
        Task<RuntimeArtifactHost> UnexpectedProbe(LauncherConfig _, RuntimeManifest __, bool ___, CancellationToken ____) =>
            throw new Exception("DLSS provenance must be checked before any hardware probe");
        var historical = runtime with { PythonVersion = "3.11.9", TorchWheels = [] };
        var oldManaged = legacy with { ResolvedRuntime = historical, Features = ["dlss"] };
        var external = legacy with { Fresh = false, ResolvedRuntime = null, RequestedChoices = ["dlss"] };
        await RejectDlss(() => RuntimeArtifactPlanning.PrepareAsync(original with { Features = ["dlss"] }, runtime, default, UnexpectedProbe),
            "current managed DLSS planning is blocked before the probe");
        await RejectDlss(() => RuntimeArtifactPlanning.PrepareAsync(oldManaged, historical, default, UnexpectedProbe),
            "historic managed DLSS plan without a native identity is blocked before the probe");
        await RejectDlss(() => RuntimeArtifactPlanning.PrepareAsync(external, historical, default, UnexpectedProbe),
            "explicit external DLSS choice without a resolved runtime is blocked before the probe");
        await RejectDlss(() => RuntimeArtifactPlanning.PrepareAsync(resumed with { FrozenRuntimeArtifacts = [catalog.DlssArchive] }, historical, default, UnexpectedProbe),
            "a pre-policy prepared plan that froze DLSS is blocked without reselecting host or resources");
        await RejectDlss(() => RuntimeArtifactPlanning.PrepareAsync(legacy with
            {
                Downloads = [new(Path.Combine(config.RuntimeRoot, "old-staged.zip"), catalog.DlssArchive.Size, catalog.DlssArchive.Sha256.ToLowerInvariant(), false)]
            }, historical, default, UnexpectedProbe), "a legacy DLSS archive hash alone is enough to block the recorded download");
        using (var downloads = new Downloads())
        {
            await RejectDlss(() => new Installer(directory, historical, downloads, _ => { }, null).Install(oldManaged, default),
                "the installer rejects a historical DLSS plan before using the interpreter");
            await RejectDlss(() => NvidiaRuntimePreparation.PrepareAsync(config, config.RuntimeRoot, downloads, _ => { }, null, default, ["dlss"]),
                "direct native repair rejects DLSS before creating runtime state");
            Check(!Directory.Exists(config.RuntimeRoot), "DLSS rejection leaves the installation and download scene intact");
        }
        var withoutNvidia = await RuntimeArtifactPlanning.PrepareAsync(original, runtime, default,
            (_, _, _, _) => Task.FromResult(new RuntimeArtifactHost("cp311", "", "", "", false)));
        Check(withoutNvidia.FrozenRuntimeArtifacts.Select(item => item.Id).SequenceEqual([SesquiRuntimePreparation.Weight.Id]),
            "unsupported hardware receives only required base-generation assets and no NVIDIA disk reservation");
        var rtx30 = await RuntimeArtifactPlanning.PrepareAsync(original, runtime, default,
            (_, _, _, _) => Task.FromResult(new RuntimeArtifactHost("cp310", "rtx30", "NVIDIA RTX 3060", "", true)));
        Check(rtx30.FrozenRuntimeArtifacts.Any(item => item.FileName.Contains("cp310-cp310"))
            && rtx30.FrozenRuntimeArtifacts.All(item => item.FileName != "RTX30xx.rar")
            && rtx30.FrozenRuntimeArtifacts.All(item => item.Sha256 != catalog.SevenZipBootstrap.Sha256)
            && !rtx30.FrozenRuntimeArtifacts.Any(item => item.Sha256 == catalog.VcRuntime.Sha256),
            "RTX 30 import chooses its VSR ABI and reuses the installed VC runtime without DLSS or 7-Zip");
        var noModels = original with { Fresh = false, ModelIds = [] };
        var noModelsPrepared = await RuntimeArtifactPlanning.PrepareAsync(noModels, runtime, default, Host);
        Check(noModelsPrepared.EstimatedDownloadBytes > 0, "native planning also covers imported environments with no selected model downloads");

        var mossConfig = config.Clone();
        mossConfig.SelectedProfile = "moss_image";
        var plainMoss = SetupFeatures.Resolve(false, [], mossConfig.SelectedProfile);
        var selectedMoss = SetupFeatures.Resolve(false, [SetupFeatures.Prefix + "sesqui"], mossConfig.SelectedProfile);
        var mossPlan = original with { ResourcePolicyVersion = SetupFeatures.PolicyVersion, SelectedProfile = mossConfig.SelectedProfile,
            ConfigurationJson = JsonSerializer.Serialize(mossConfig, JsonFile.Options), Features = plainMoss,
            RuntimeArtifactsIdentity = RuntimeArtifactPlanning.IdentityFor(plainMoss) };
        var plainPrepared = await RuntimeArtifactPlanning.PrepareAsync(mossPlan, runtime, default, Host);
        Check(plainPrepared.FrozenRuntimeArtifacts.Length == 0 && plainPrepared.RuntimeArtifactEnvironmentReserve == 0,
            "MOSS with ordinary or bicubic sampling has no Sesqui files or reserve");
        var selectedManifest = SetupFeatures.SelectRuntime(runtime, selectedMoss);
        Check(SetupFeatures.MossClasses.All(selectedManifest.Comfy.RequiredClasses.Contains)
            && !SetupFeatures.SelectRuntime(runtime, ["sesqui"]).Comfy.RequiredClasses.Contains("EmptyFlux2LatentImage"),
            "MOSS native classes are scoped to the selected model");
        var selectedPlan = mossPlan with { Features = selectedMoss, RuntimeArtifactsIdentity = RuntimeArtifactPlanning.IdentityFor(selectedMoss) };
        var fluxPrepared = await RuntimeArtifactPlanning.PrepareAsync(selectedPlan, runtime, default, Host);
        var flux = SesquiRuntimePreparation.Flux2;
        Check(fluxPrepared.FrozenRuntimeArtifacts.Select(file => file.Id).SequenceEqual([flux.Id])
            && fluxPrepared.RuntimeArtifactCacheReserve == flux.Size && fluxPrepared.RuntimeArtifactEnvironmentReserve == flux.Size
            && fluxPrepared.Downloads.Any(file => file.Sha256 == flux.Sha256 && file.Size == 12525400),
            "MOSS with Sesqui freezes only its Flux2 adapter, download identity and unpacked/cache space");
        var missingFlux = await SesquiRuntimePreparation.FilesIssuesAsync(mossConfig, selectedManifest, default);
        Check(missingFlux.Length == 1 && missingFlux[0].Contains(flux.FileName), "MOSS readiness identifies the missing Flux2 adapter");
        var shared = await SesquiRuntimePreparation.MissingAsync(config, selectedManifest, default);
        Check(shared.Select(file => file.Id).ToHashSet().SetEquals([flux.Id, SesquiRuntimePreparation.Weight.Id]),
            "combined Anima and MOSS preparation counts both distinct adapters");
        var implicitAnima = SetupFeatures.Resolve(true, ["moss-base"], "anima");
        var existingScope = await SesquiRuntimePreparation.MissingAsync(config, SetupFeatures.SelectRuntime(runtime, implicitAnima), default);
        Check(existingScope.Select(file => file.Id).SequenceEqual([SesquiRuntimePreparation.Weight.Id])
            && RuntimeArtifactPlanning.IdentityFor(implicitAnima) == RuntimeArtifactPlanning.Identity,
            "fresh Anima's implicit Sesqui and a plain optional MOSS download do not add Flux2 or change the historical download identity");
        RuntimeArtifactPlanning.ValidateIdentity(original);
        await Reject(() => { RuntimeArtifactPlanning.ValidateIdentity(selectedPlan with { RuntimeArtifactsIdentity = RuntimeArtifactPlanning.Identity });
            return Task.CompletedTask; }, "a changed MOSS Sesqui scope requires review while original Wan plans keep their identity");

        var sesqui = Path.Combine(config.ComfyRoot, "custom_nodes", "SesquiLSR");
        Directory.CreateDirectory(Path.Combine(sesqui, "models"));
        File.WriteAllText(Path.Combine(sesqui, "nodes.py"), "class SesquiLatentUpscale:\n    pass\n");
        Check((await SesquiRuntimePreparation.FilesIssuesAsync(config, runtime, default)).Any(issue => issue.Contains("upscaler_Wan21")),
            "registered Sesqui nodes cannot pass readiness when their actual Wan 2.1 weight is missing");
        File.WriteAllText(Path.Combine(sesqui, "models", SesquiRuntimePreparation.Weight.FileName), "version https://git-lfs.github.com/spec/v1\n");
        Check((await SesquiRuntimePreparation.FilesIssuesAsync(config, runtime, default)).Length > 0,
            "an unresolved LFS pointer or damaged weight fails SHA-256 validation before first generation");
        ForbiddenVisionCompatibility.ValidatePlannedVersion(ForbiddenVisionCompatibility.NodeId, ForbiddenVisionCompatibility.SupportedCommit);
        await Reject(() => { ForbiddenVisionCompatibility.ValidatePlannedVersion(ForbiddenVisionCompatibility.NodeId, new string('a', 40)); return Task.CompletedTask; },
            "an unsupported Forbidden Vision release fails at planning instead of late installation");
        return count;
    }
}
