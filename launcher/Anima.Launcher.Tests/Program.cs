using System.IO.Compression;
using System.Net;
using System.Net.Http.Headers;
using System.Net.Sockets;
using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using Anima.Launcher.Core;

if (Path.GetFileName(Environment.ProcessPath) == "nvidia-smi.exe")
{
    // Only the isolated download fixture launches this test apphost under that name.
    if (args is not ["--query-gpu=driver_version,compute_cap", "--format=csv,noheader"])
        throw new ArgumentException("Unexpected installation preflight query.");
    Console.WriteLine("580.00, 7.5");
    return;
}

var testArtifacts = Environment.GetEnvironmentVariable("ANIMA_LAUNCHER_TEST_ROOT");
using var isolatedLedger = DownloadDiskSpace.UseLedgerDirectory(Path.Combine(
    string.IsNullOrWhiteSpace(testArtifacts) ? Path.GetTempPath() : Path.GetFullPath(testArtifacts), "atelier-launcher-test-ledger"));

if (args.FirstOrDefault() == "--pac-startup-child")
{
    if (!OperatingSystem.IsWindows()) throw new PlatformNotSupportedException();
    await PacStartupTests.RunChildAsync(args[1], Guid.ParseExact(args[2], "N"));
    return;
}
if (await LauncherUpdateProcessTests.TryHandleFixture(args)) return;
if (await TaskServiceTests.TryHandleFixture(args)) return;
if (await DownloadCrashTests.TryHandleFixture(args)) return;
if (await WorkbenchMetadataRegressionTests.TryHandleFixture(args)) return;
if (await InstallationDependencyRecoveryTests.TryHandleFixture(args)) return;

if (args.FirstOrDefault() == "--exit-fixture")
{
    Console.WriteLine("ready");
    Console.Out.Flush();
    Console.ReadLine();
    Environment.Exit(23);
    return;
}
if (args.FirstOrDefault() == "--http-fixture")
{
    await ReleaseRecoveryTests.ServeFixture(args);
    return;
}
if (args.FirstOrDefault() == "--assistant-probe")
{
    if (args.Length < 2 || !Path.IsPathFullyQualified(args[1])) throw new ArgumentException("Please specify the Studio data directory.");
    using var assistant = new PromptAssistantClient(new LauncherConfig { DataDir = args[1] });
    var mode = args.Contains("--vision") ? AssistantMode.Reverse : AssistantMode.Rewrite;
    var configuredServices = await assistant.Services(CancellationToken.None, mode);
    var configuredTemplates = await assistant.Templates(CancellationToken.None, mode);
    Console.WriteLine($"Studio AI {mode}: {configuredServices.Count} services, {configuredServices.Sum(item => item.Models.Count)} models, {configuredTemplates.Count} templates");
    return;
}

var root = File.Exists(Path.Combine(Environment.CurrentDirectory, "launcher", "manifests", "launcher-manifest.json"))
    ? Environment.CurrentDirectory : Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "../../../../.."));
var manifestDir = Path.Combine(root, "launcher", "manifests");
var manifest = JsonFile.Read<RuntimeManifest>(Path.Combine(manifestDir, "launcher-manifest.json"));
if (args.FirstOrDefault() == "--onboarding-runtime-acceptance")
{
    await OnboardingRuntimeAcceptance.Run(root, args.ElementAtOrDefault(1) ?? "all", args.ElementAtOrDefault(2), args.ElementAtOrDefault(3));
    return;
}
if (args.FirstOrDefault() == "--dependency-install-acceptance")
{
    await DependencyInstallAcceptance.Run(root, args[1], args.ElementAtOrDefault(2) ?? "cold", args.ElementAtOrDefault(3) ?? "current");
    return;
}
var models = JsonFile.Read<ModelManifest>(Path.Combine(manifestDir, "model-manifest.json"));
var taggerModels = JsonFile.Read<ModelManifest>(Path.Combine(root, "anima_webui", "tagger-models.json"));
models = models with { Models = models.Models.Concat(taggerModels.Models).ToArray() };
if (args.FirstOrDefault() == "--onboarding-ui-fixture")
{
    await OnboardingUiFixture.Seed(Path.GetFullPath(args[1]), root, models, args.ElementAtOrDefault(2) ?? "configuration-issues");
    return;
}
if (args.FirstOrDefault() == "--download-tools-acceptance")
{
    await ArtifactNetworkTests.RunAcceptance(root, Path.GetFullPath(args[1]));
    return;
}
if (args.FirstOrDefault() == "--download-environment-acceptance")
{
    await ArtifactNetworkTests.RunEnvironmentAcceptance(root, Path.GetFullPath(args[1]));
    return;
}
if (args.FirstOrDefault() == "--installation-temp-acceptance")
{
    await ArtifactNetworkTests.RunTemporaryDirectoryAcceptance(root, Path.GetFullPath(args[1]));
    return;
}
if (args.FirstOrDefault() == "--seed-download-ui")
{
    await DownloadUiFixture.Seed(Path.GetFullPath(args[1]), root, models, args.Contains("--long-error"));
    return;
}
if (args.FirstOrDefault() == "--preview-latest")
{
    try
    {
        var previewTarget = Path.GetFullPath(args.ElementAtOrDefault(1) ?? throw new ArgumentException("Supply an empty preview target."));
        var state = previewTarget + ".launcher-state";
        if (Directory.Exists(previewTarget) && Directory.EnumerateFileSystemEntries(previewTarget).Any()
            || Directory.Exists(state) && Directory.EnumerateFileSystemEntries(state).Any())
            throw new IOException("Latest preview requires a new empty target and state directory; existing reviewed snapshots are preserved.");
        Directory.CreateDirectory(state);
        var configuration = new LauncherConfig { ComfyRoot = previewTarget, RuntimeRoot = state, AppRoot = root, DataDir = Path.Combine(state, "data") };
        var planned = InstallationPlanner.Create(configuration, manifest, state, true);
        var reviewed = await InstallationPlanner.ResolveStableAsync(planned, manifest, state, default);
        JsonFile.Write(Path.Combine(state, "preview-plan.json"), reviewed);
        JsonFile.Write(Path.Combine(state, "frozen-node-versions.json"), reviewed.NodeVersions);
        Console.WriteLine($"ComfyUI {reviewed.Release!.Tag}: {reviewed.Release.Commit}");
        foreach (var node in reviewed.NodeVersions) Console.WriteLine($"{node.Id} [{node.Branch}]: {node.Commit} {node.Url}");
        Console.WriteLine("LATEST PREVIEW FROZEN " + state);
    }
    catch (Exception error) { Console.WriteLine(error); Environment.ExitCode = 1; }
    return;
}
if (args.FirstOrDefault() == "--tagger-download")
{
    var config = new LauncherConfig { ComfyRoot = Path.GetFullPath(args[1]), Python = Path.GetFullPath(args[2]) };
    var chosen = taggerModels.Models.Single(model => model.Name == args[3]);
    Safety.Validate(manifest, new(1, [chosen]));
    var runtime = await TaggerRuntime.Probe(config, Path.Combine(root, "launcher/scripts/probe_comfy.py"), default);
    var status = (await Inventory.Scan(runtime, new(1, [chosen]), true, default)).Single();
    if (status.Destination.Length == 0) throw new IOException("Cannot confirm runtime wd_taggers path.");
    Console.WriteLine("Launcher package destination: " + status.Destination);
    using var dl = new Downloads();
    var lastPercent = -1;
    var progress = new Progress<DownloadProgress>(value =>
    {
        var percent = (int)(100 * value.Received / Math.Max(1, value.Total));
        if (percent / 5 != lastPercent / 5 || percent == 100) { Console.WriteLine($"{percent}% {value.Stage}"); lastPercent = percent; }
    });
    await ModelPackages.Fetch(dl, chosen, status.Destination, config, progress, default);
    Console.WriteLine("Launcher package final state: " + await ModelPackages.State(chosen, status.Destination, default));
    return;
}
if (args.Contains("--install-new"))
{
    var targetRoot = Path.GetFullPath(args[Array.IndexOf(args, "--install-new") + 1]);
    var state = targetRoot + ".launcher-state";
    Directory.CreateDirectory(state);
    var configuration = new LauncherConfig { ComfyRoot = targetRoot, ComfyPort = 18888, WebPort = 18990, AppRoot = root, DataDir = Path.Combine(state, "data") };
    using var dl = new Downloads();
    var logLock = new object();
    void InstallLog(string line) { lock (logLock) File.AppendAllText(Path.Combine(state, "install.log"), line + Environment.NewLine); }
    var lastProgress = DateTime.MinValue;
    var progress = new Progress<DownloadProgress>(value =>
    {
        if (DateTime.UtcNow - lastProgress < TimeSpan.FromSeconds(5) && value.Received != value.Total) return;
        lastProgress = DateTime.UtcNow;
        InstallLog($"{value.Name}: {value.Received}/{value.Total} · {value.Stage}");
    });
    var installer = new Installer(state, manifest, dl, InstallLog, progress);
    try { await installer.Install(configuration, true, default); JsonFile.Write(Path.Combine(state, "launcher.json"), configuration); Console.WriteLine("CLEAN INSTALL OK " + state); }
    catch (Exception ex) { Console.WriteLine(ex); Environment.ExitCode = 1; }
    return;
}
var work = Path.Combine(string.IsNullOrWhiteSpace(testArtifacts) ? Path.Combine(root, "output", "launcher-tests") : Path.GetFullPath(testArtifacts), Guid.NewGuid().ToString("N"));
Directory.CreateDirectory(work);
var count = 0;
if (args is ["--gpu-plan-only"])
{
    Console.WriteLine($"{await ManagedGpuTests.Run(work, manifest)} managed GPU planning checks passed");
    return;
}
if (args is ["--process-recovery-only"])
{
    Console.WriteLine($"{ProcessRecoveryTests.Run(work)} process recovery checks passed; artifacts: {work}");
    return;
}
if (args is ["--staging-recovery-only"])
{
    Console.WriteLine($"{await StagingRecoveryTests.Run(work)} staging recovery checks passed; artifacts: {work}");
    return;
}
if (args is ["--offline-update-arguments-only"])
{
    Console.WriteLine($"{await OfflineUpdateTests.Run(work, manifest)} offline update argument checks passed; artifacts: {work}");
    return;
}
var fixtureGroup = args is ["--fixture-group", var selectedGroup] ? selectedGroup : null;
if (fixtureGroup is not null) args = [];
if (fixtureGroup is null or "core") count += PromptEditorTests.Run(work);
if (args.Contains("--prompt-editor-only"))
{
    Console.WriteLine($"{count} prompt editor checks passed."); return;
}
if (args.FirstOrDefault() == "--imported-pip-health-only")
{
    count += await ImportedPipHealthTests.Run(work, root);
    Console.WriteLine($"{count} imported pip health checks passed; artifacts: {work}"); return;
}
if (args.FirstOrDefault() == "--aki-python-only")
{
    count += await AkiPythonTests.Run(work, manifest, args.Skip(1).FirstOrDefault());
    Console.WriteLine($"{count} Aki Python checks passed; artifacts: {work}"); return;
}
if (args.Contains("--pac-startup-only"))
{
    count += await PacStartupTests.RunAsync(work, root);
    Console.WriteLine($"{count} isolated PAC startup checks passed; artifacts: {work}"); return;
}
if (args.Contains("--external-connection-only"))
{
    count += await ExternalConnectionTests.Run(root, work, manifest);
    Console.WriteLine($"{count} external connection checks passed."); return;
}
if (args.Contains("--feature-preparation-only"))
{
    count += await FeaturePreparationTests.Run(work, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += ModelDownloadProjectionTests.Run(work);
    Console.WriteLine($"{count} feature preparation checks passed; artifacts: {work}"); return;
}
if (args.Contains("--installation-readiness-only"))
{
    count += await InstallationReadinessTests.Run(work, manifest);
    Console.WriteLine($"{count} installation readiness checks passed; artifacts: {work}"); return;
}
if (args.Contains("--forbidden-compat-only"))
{
    count += await ForbiddenVisionCompatibilityTests.Run(work, manifest);
    Console.WriteLine($"{count} Forbidden Vision compatibility checks passed; artifacts: {work}"); return;
}
if (args.Contains("--runtime-artifacts-only"))
{
    count += await RuntimeArtifactPlanningTests.Run(work, manifest);
    Console.WriteLine($"{count} runtime artifact planning checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-progress-recovery-only"))
{
    count += await DownloadProgressRecoveryTests.Run(work);
    Console.WriteLine($"{count} download progress recovery checks passed; artifacts: {work}"); return;
}
if (fixtureGroup is null or "core") count += ProductBrandingTests.Run(work);
if (args.Contains("--branding-only"))
{
    Console.WriteLine($"{count} product branding compatibility checks passed."); return;
}
void Check(bool condition, string label) { if (!condition) throw new Exception("FAIL: " + label); count++; Console.WriteLine("PASS: " + label); }
async Task Throws(Func<Task> operation, string label) { try { await operation(); } catch { Check(true, label); return; } throw new Exception("Expected failure: " + label); }
async Task ThrowsType<T>(Func<Task> operation, string label) where T : Exception
{
    try { await operation(); }
    catch (T) { Check(true, label); return; }
    throw new Exception("Expected " + typeof(T).Name + ": " + label);
}
if (args.Contains("--download-sources-only"))
{
    count += await DownloadSourceTests.Run(work, models);
    Console.WriteLine($"{count} download source checks passed."); return;
}
if (args.Contains("--setup-import-only"))
{
    count += await SetupImportTests.Run(work, root, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    Console.WriteLine($"{count} setup import checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-engine-only"))
{
    count += await DownloadEngineTests.Run(work);
    Console.WriteLine($"{count} download engine checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-representation-only"))
{
    count += await DownloadRepresentationTests.Run(work);
    Console.WriteLine($"{count} download representation checks passed; artifacts: {work}"); return;
}
if (args.Contains("--command-process-lifetime-only"))
{
    count += await CommandProcessLifetimeTests.Run(work);
    Console.WriteLine($"{count} command process lifetime checks passed; artifacts: {work}"); return;
}
if (args.Contains("--data-pair-only"))
{
    count += await SoftwareUpdateServiceTests.DataPair(root, work, manifest);
    count += await LocalWorkbenchTests.Run(root, work, manifest);
    Console.WriteLine($"{count} workbench data checks passed."); return;
}
if (args.Contains("--software-update-service-only"))
{
    count += await SoftwareUpdateServiceTests.Run(work, manifest);
    Console.WriteLine($"{count} software update service checks passed; artifacts: {work}"); return;
}
if (args.Contains("--native-process-only"))
{
    var total = await WindowsProcessInspectionTests.Run(work);
    Console.WriteLine($"{total} native process checks passed; artifacts: {work}"); return;
}
if (args.Contains("--cache-only"))
{
    var total = await LauncherCacheTests.Run(work);
    Console.WriteLine($"{total} cache checks passed; artifacts: {work}"); return;
}
if (args.Contains("--presentation-only"))
{
    var total = PresentationPerformanceTests.Run(work);
    Console.WriteLine($"{total} presentation checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-performance-only"))
{
    count += await DownloadPerformanceTests.Run(work);
    Console.WriteLine($"{count} download performance checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-crash-only"))
{
    count += await DownloadCrashTests.Run(work);
    Console.WriteLine($"{count} download crash recovery checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-tasks-only"))
{
    count += await TaskStoreTests.Run(work);
    count += await TaskServiceTests.Run(work);
    count += await ResourceOwnerTests.Run(work);
    count += ModelDownloadProjectionTests.Run(work);
    count += DownloadContextPresentationTests.Run(work);
    count += DownloadOwnerRecoveryTests.Run(work);
    Console.WriteLine($"{count} durable download task checks passed; artifacts: {work}"); return;
}
if (args.Contains("--artifact-network-only"))
{
    count += await ArtifactNetworkTests.Run(work);
    count += await PacStartupTests.RunAsync(work, root);
    Console.WriteLine($"{count} artifact and network checks passed; artifacts: {work}"); return;
}
if (args.Contains("--environment-lock-only"))
{
    count += await EnvironmentOperationLeaseTests.Run(work);
    Console.WriteLine($"{count} environment concurrency checks passed."); return;
}
if (args.Contains("--release-recovery-only"))
{
    count += await ReleaseRecoveryTests.Run(work, manifest);
    Console.WriteLine($"{count} release recovery checks passed; artifacts: {work}"); return;
}
if (args.Contains("--download-owner-recovery-only"))
{
    count += DownloadOwnerRecoveryTests.Run(work);
    Console.WriteLine($"{count} owner recovery checks passed; artifacts: {work}"); return;
}
if (args.Contains("--model-packages-only"))
{
    count += await ModelPackageTests.Run(work, manifest, taggerModels);
    Console.WriteLine($"{count} model package checks passed; artifacts: {work}"); return;
}
if (args.Contains("--comfy-release-only"))
{
    count += await ComfyReleaseUpdateTests.Run(work, manifest);
    count += ComfyUpdatePresentationTests.Run();
    Console.WriteLine($"{count} ComfyUI release and recovery checks passed."); return;
}
if (args.Contains("--comfy-update-probe-tests"))
{
    count += await ComfyUpdateProbeTests.Run(work);
    Console.WriteLine($"{count} ComfyUI isolated probe checks passed; artifacts: {work}"); return;
}
if (args.Contains("--node-releases-only"))
{
    count += await NodeReleaseTests.Run(work, manifest);
    Console.WriteLine($"{count} node release and install snapshot checks passed."); return;
}
if (args.Contains("--node-update-transactions-only"))
{
    count += await NodeUpdateTests.Run(work, manifest);
    Console.WriteLine($"{count} node update transaction checks passed; artifacts: {work}"); return;
}
if (args.Contains("--node-updates-only"))
{
    count += await WindowsProcessInspectionTests.Run(work);
count += await LauncherCacheTests.Run(work);
count += PresentationPerformanceTests.Run(work);
count += await NodeUpdateTests.Run(work, manifest);
count += await ForbiddenVisionCompatibilityTests.Run(work, manifest);
count += await RuntimeArtifactPlanningTests.Run(work, manifest);
    Console.WriteLine($"{count} node update and rollback checks passed."); return;
}
if (args.Contains("--launch-arguments-only"))
{
    count += await ComfyLaunchArgumentsTests.Run(work, manifest);
    Console.WriteLine($"{count} launch argument checks passed."); return;
}
if (args.Contains("--workbench-metadata-only"))
{
    count += await WorkbenchMetadataRegressionTests.Run(work, root);
    Console.WriteLine($"{count} editable workbench metadata checks passed; artifacts: {work}"); return;
}
if (args.Contains("--runtime-dependencies-only"))
{
    count += await RuntimeDependencyTests.Run(work);
    Console.WriteLine($"{count} runtime dependency checks passed."); return;
}
if (args.Contains("--dependency-transfers-only"))
{
    count += await DependencyTransferTests.Run(work);
    Console.WriteLine($"{count} dependency transfer checks passed; artifacts: {work}"); return;
}
if (args.Contains("--dependency-transfer-performance-only"))
{
    count += await DependencyTransferTests.RunPerformance(work);
    Console.WriteLine($"{count} dependency transfer performance checks passed; artifacts: {work}"); return;
}
if (args.Contains("--dependency-sources-only"))
{
    count += await DependencyPackageSourceTests.Run(work);
    Console.WriteLine($"{count} dependency source checks passed; artifacts: {work}"); return;
}
if (args.Contains("--dependency-progress-only"))
{
    count += DependencyProgressTests.Run();
    Console.WriteLine($"{count} dependency progress checks passed; artifacts: {work}"); return;
}
if (args.Contains("--installation-source-preferences-only"))
{
    count += await InstallationSourcePreferenceTests.Run(work);
    Console.WriteLine($"{count} installation source preference checks passed; artifacts: {work}"); return;
}
if (args.Contains("--git-fetch-transfer-only"))
{
    count += await GitFetchTransferTests.Run(work);
    Console.WriteLine($"{count} Git transfer checks passed; artifacts: {work}"); return;
}
if (args.Contains("--dependency-source-build-only"))
{
    count += await DependencyInstallationTests.RunSourceBuildTests(work);
    Console.WriteLine($"{count} dependency source build checks passed; artifacts: {work}"); return;
}
if (args.Contains("--dependency-installation-only"))
{
    count += await DependencyInstallationTests.Run(work);
    Console.WriteLine($"{count} dependency installation checks passed; artifacts: {work}"); return;
}
if (args.Contains("--updates-only") || args.Contains("--update-processes-only"))
{
    var processesOnly = args.Contains("--update-processes-only");
    count += await LauncherUpdateTests.Run(work);
    count += await LauncherUpdateProcessTests.Run(work, manifest, processesOnly);
    var group = processesOnly ? "launcher handover" : "software update";
    Console.WriteLine($"{count} {group} checks passed; artifacts: {work}");
    return;
}
if (args.Contains("--resource-policy-only"))
{
    count += await ResourcePolicyTests.Run(work, manifest);
    count += await InstallationReadinessTests.Run(work, manifest);
    count += await SetupModelSelectionTests.Run(work, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += DownloadOwnerRecoveryTests.Run(work);
    Console.WriteLine($"{count} resource policy checks passed; artifacts: {work}"); return;
}
if (args.Contains("--onboarding-five-pauses"))
{
    await InstallationPauseTests.Run(work, manifest);
    Console.WriteLine("Fresh-install pause fixture passed; artifacts: " + work);
    return;
}
if (args.Contains("--onboarding-only"))
{
    count += await ExternalConnectionTests.Run(root, work, manifest);
    count += await ResourcePolicyTests.Run(work, manifest);
    count += RuntimeCapabilityTests.Run(work, manifest);
    count += await InstallationReadinessTests.Run(work, manifest);
    count += await OnboardingTests.Run(work, manifest);
    count += await SetupCompletionTests.Run(work);
    count += await SetupModelSelectionTests.Run(work, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += await SetupImportTests.Run(work, root, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += await ModelBatchProgressTests.Run();
    await ModelLibraryTests.RunAsync(models, work, Check);
    Console.WriteLine($"{count} onboarding checks passed; artifacts: {work}");
    return;
}
if (args.Contains("--startup-only"))
{
    count += await ServiceStartupTests.Run(work);
    count += await ServiceLogConsumerTests.Run(work);
    Console.WriteLine($"{count} service startup checks passed; artifacts: {work}");
    return;
}
if (args.Contains("--assistant-only"))
{
    count += await PromptAssistantTests.Run(work);
    Console.WriteLine($"{count} Studio AI checks passed; artifacts: {work}");
    return;
}
var suiteOptions = new HashSet<string>(StringComparer.Ordinal)
    { "--core-only", "--after-artifacts", "--resume-node-updates", "--tagger-only", "--recovery-only", "--live", "--owned", "--generate" };
for (var i = 0; i < args.Length; i++)
{
    if (!suiteOptions.Contains(args[i]))
        throw new ArgumentException("Unknown test option. Select a documented test entry point; the default suite was not started: " + string.Join(" ", args));
    if (args[i] == "--live" && (++i >= args.Length || args[i].StartsWith("--", StringComparison.Ordinal)))
        throw new ArgumentException("Supply the ComfyUI root after --live.");
}

// The CLI and xUnit use the same checks. xUnit selects a group in a separate process because the
// service, update, PAC and crash fixtures relaunch the entry assembly as a real Windows apphost.
bool Includes(string name) => fixtureGroup is null || fixtureGroup == name;
var beforeArtifacts = !args.Contains("--core-only") && !args.Contains("--after-artifacts");
var beforeNodes = beforeArtifacts && !args.Contains("--resume-node-updates");
if (beforeNodes && Includes("runtime"))
{
    count += await DownloadSourceTests.Run(work, models);
    count += await ComfyLaunchArgumentsTests.Run(work, manifest);
    count += await RuntimeDependencyTests.Run(work);
}
if (beforeNodes && Includes("dependencies"))
{
    count += await DependencyPackageSourceTests.Run(work);
    count += await InstallationSourcePreferenceTests.Run(work);
    count += await GitFetchTransferTests.Run(work);
    count += DependencyProgressTests.Run();
    count += await DependencyTransferTests.Run(work);
    count += await DependencyInstallationTests.Run(work);
    count += await WorkbenchMetadataRegressionTests.Run(work, root);
}
if (beforeNodes && Includes("versions"))
{
    count += await ManagedGpuTests.Run(work, manifest);
    count += await ComfyReleaseUpdateTests.Run(work, manifest);
    count += ComfyUpdatePresentationTests.Run();
    count += await ComfyUpdateProbeTests.Run(work);
    count += await NodeReleaseTests.Run(work, manifest);
}
if (beforeArtifacts && Includes("nodes"))
{
    if (!beforeNodes) Console.WriteLine("Resuming after the previously verified download, launch argument, runtime dependency, ComfyUI update and node release groups.");
    count += await NodeUpdateTests.Run(work, manifest);
    count += await ModelPackageTests.Run(work, manifest, taggerModels);
    if (args.Contains("--tagger-only"))
    {
        Console.WriteLine($"{count} tagger package checks passed; artifacts: {work}");
        return;
    }
}
if (beforeArtifacts && Includes("onboarding"))
{
    count += await ExternalConnectionTests.Run(root, work, manifest);
    count += await OnboardingTests.Run(work, manifest);
    count += await AkiPythonTests.Run(work, manifest);
    count += await ImportedPipHealthTests.Run(work, root);
    count += await FeaturePreparationTests.Run(work, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += await SetupCompletionTests.Run(work);
    count += await ResourcePolicyTests.Run(work, manifest);
    count += await InstallationReadinessTests.Run(work, manifest);
    count += RuntimeCapabilityTests.Run(work, manifest);
    count += await SetupModelSelectionTests.Run(work, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += await SetupImportTests.Run(work, root, manifest, models,
        JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json")));
    count += await ModelBatchProgressTests.Run();
}
if (beforeArtifacts && Includes("downloads"))
{
    count += await DownloadEngineTests.Run(work);
    count += await DownloadRepresentationTests.Run(work);
    count += await DownloadProgressRecoveryTests.Run(work);
    count += await CommandProcessLifetimeTests.Run(work);
    count += await TaskStoreTests.Run(work);
    count += await ResourceOwnerTests.Run(work);
    count += ModelDownloadProjectionTests.Run(work);
    count += DownloadContextPresentationTests.Run(work);
    count += await TaskServiceTests.Run(work);
}
if (beforeArtifacts && Includes("network"))
{
    count += await ArtifactNetworkTests.Run(work);
    count += await PacStartupTests.RunAsync(work, root);
    count += await EnvironmentOperationLeaseTests.Run(work);
    count += DownloadOwnerRecoveryTests.Run(work);
}
if (!args.Contains("--core-only") && Includes("services"))
{
    await ModelLibraryTests.RunAsync(models, work, Check);
    count += await ServiceStartupTests.Run(work);
    count += await ServiceLogConsumerTests.Run(work);
    count += await ReleaseRecoveryTests.Run(work, manifest);
}
if (!args.Contains("--core-only") && Includes("updates"))
{
    count += await LauncherUpdateTests.Run(work);
    count += await LauncherUpdateProcessTests.Run(work, manifest);
    count += await PromptAssistantTests.Run(work);
}
if (!args.Contains("--core-only") && args.Contains("--recovery-only"))
{
    Console.WriteLine($"{count} recovery checks passed; artifacts: {work}");
    return;
}
if (fixtureGroup is not null && !Includes("core"))
{
    if (count < 1) throw new ArgumentException("Unknown or empty fixture group: " + fixtureGroup);
    Console.WriteLine($"{count} checks passed; artifacts: {work}");
    return;
}
Safety.Validate(manifest, models); Check(true, "shipped manifests validate");
var requiredV2Classes = new[] { "PromptSelector", "QuickGroupManager", "ResolutionPreset", "KreaSeedVarianceEnhancer", "ModelPassThrough", "VRAM_Debug", "Lora Loader (LoraManager)", "Any Switch (rgthree)", "ComfyMathExpression" };
var installedNodeClasses = manifest.Nodes.SelectMany(node => node.RequiredClasses).Concat(manifest.Comfy.RequiredClasses).ToHashSet(StringComparer.Ordinal);
Check(requiredV2Classes.All(installedNodeClasses.Contains), "v2 graph dependencies are pinned and startup-checked");
await Throws(() => Task.FromResult(Safety.Under(work, "../outside")), "path traversal rejected");
await Throws(() => Task.FromResult(Safety.Under(work, @"C:\outside")), "absolute destination rejected");
await Throws(() => Task.FromResult(Safety.Https("http://example.com/model")), "HTTP rejected");
await Throws(() => Task.FromResult(Safety.Https("https://user:secret@example.com/model")), "URL credentials rejected");
await Throws(() => Task.FromResult(Safety.Https("https://example.com/?token=secret")), "query tokens rejected");
await Throws(() => { Safety.Commit("main"); return Task.CompletedTask; }, "unlocked Git ref rejected");
await Throws(() => { Safety.FreeSpace(work, long.MaxValue - 268435456); return Task.CompletedTask; }, "disk space checked before download");

var data = Enumerable.Range(0, 4096).Select(i => (byte)(i % 251)).ToArray();
var hash = Convert.ToHexString(SHA256.HashData(data));
var target = Path.Combine(work, "model.bin");
var handler = new FakeHandler();
handler.Callback = request => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(data) });
using var download = new Downloads(_ => "private-token", handler);
await download.Fetch("model", "https://huggingface.co/a", target, data.Length, hash, null, default);
Check(File.ReadAllBytes(target).SequenceEqual(data), "verified download atomically committed");
Check(handler.Seen.Single().Auth == "Bearer private-token", "credential only sent to official host");
await download.Fetch("model", "https://huggingface.co/a", target, data.Length, hash, null, default);
Check(handler.Seen.Count == 1, "existing valid file avoids network");
await Throws(() => download.Fetch("model", "https://huggingface.co/a", target, data.Length, new string('0', 64), null, default), "existing conflicting file preserved");

var resumed = Path.Combine(work, "resumed.bin");
File.WriteAllBytes(resumed + ".part", data[..1000]);
JsonFile.Write(resumed + ".part.json", new ResumeInfo(hash, data.Length, "https://huggingface.co/a", "\"v1\""));
handler.Callback = request =>
{
    Check(request.Headers.Range?.Ranges.Single().From == 1000, "resume sends correct Range");
    var response = new HttpResponseMessage(HttpStatusCode.PartialContent) { Content = new ByteArrayContent(data[1000..]) };
    response.Content.Headers.ContentRange = new ContentRangeHeaderValue(1000, data.Length - 1, data.Length);
    return Task.FromResult(response);
};
await download.Fetch("model", "https://hf-mirror.com/a", resumed, data.Length, hash, null, default);
Check(File.ReadAllBytes(resumed).SequenceEqual(data), "resume across mirror keeps content identity");
Check(handler.Seen.Last().Auth is null, "mirror never receives official credential");

var ignored = Path.Combine(work, "ignored-range.bin");
File.WriteAllBytes(ignored + ".part", data[..1000]);
JsonFile.Write(ignored + ".part.json", new ResumeInfo(hash, data.Length, "https://example.com/a", null));
handler.Callback = _ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(data) });
await download.Fetch("model", "https://example.com/a", ignored, data.Length, hash, null, default);
Check(File.ReadAllBytes(ignored).SequenceEqual(data), "server ignoring Range restarts rather than appends");

handler.Callback = _ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(new byte[data.Length]) });
var bad = Path.Combine(work, "bad.bin");
await Throws(() => download.Fetch("bad", "https://example.com/a", bad, data.Length, hash, null, default), "bad SHA rejected");
Check(!File.Exists(bad) && !File.Exists(bad + ".part"), "bad content never becomes final model");
handler.Callback = request => Task.FromResult(request.RequestUri!.Host == "huggingface.co" ? new HttpResponseMessage(HttpStatusCode.Redirect) { Headers = { Location = new Uri("https://cdn.example.com/a?signature=abc") } } : new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(data) });
await download.Fetch("redirect", "https://huggingface.co/a", Path.Combine(work, "redirect.bin"), data.Length, hash, null, default);
Check(handler.Seen.Last().Auth is null, "credential stripped on cross-host redirect");
handler.Callback = _ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.Redirect) { Headers = { Location = new Uri("http://example.com/a") } });
await Throws(() => download.Fetch("redirect", "https://example.com/a", Path.Combine(work, "http.bin"), data.Length, hash, null, default), "HTTPS downgrade redirect rejected");
handler.Callback = _ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.Unauthorized));
await Throws(() => download.Fetch("auth", "https://civitai.com/a", Path.Combine(work, "auth.bin"), data.Length, hash, null, default), "authentication failure actionable");

var legacy = Path.Combine(work, "clip"); Directory.CreateDirectory(legacy); File.WriteAllBytes(Path.Combine(legacy, "encoder.safetensors"), data);
var item = new ModelItem("enc", "enc", "base", "text_encoders", "encoder.safetensors", [], data.Length, hash, ["https://example.com/a"], "test", "");
var probe = new ProbeResult(work, "", new() { ["text_encoders"] = [Path.Combine(work, "text_encoders"), legacy] });
var scan = await Inventory.Scan(probe, new(1, [item]), true, default);
Check(scan.Single().State == "已校验" && scan.Single().FoundPath == Path.Combine(legacy, "encoder.safetensors"), "legacy clip recognized without duplicate download");
probe.Paths["text_encoders"] = [legacy, Path.Combine(work, "text_encoders")];
scan = await Inventory.Scan(probe, new(1, [item]), false, default);
Check(scan.Single().Destination.StartsWith(legacy), "configured default path honored");
Directory.CreateDirectory(Path.Combine(legacy, "sub")); File.Move(Path.Combine(legacy, "encoder.safetensors"), Path.Combine(legacy, "sub", "encoder.safetensors"));
scan = await Inventory.Scan(probe, new(1, [item]), true, default);
Check(!scan.Single().Missing, "subdirectory model found");
var detectorDir = Path.Combine(work, "external-detectors"); Directory.CreateDirectory(detectorDir);
File.WriteAllBytes(Path.Combine(detectorDir, "face.pt"), data);
probe.Paths["ultralytics_bbox"] = [detectorDir];
scan = await Inventory.Scan(probe, new(1, [item with { Category = "ultralytics", RelativePath = "bbox/face.pt" }]), true, default);
Check(scan.Single().State == "已校验" && scan.Single().Destination == Path.Combine(detectorDir, "face.pt"), "Impact extra detector roots recognized without duplicated bbox prefix");
var portable = Path.Combine(work, "portable"); Directory.CreateDirectory(Path.Combine(portable, "ComfyUI")); Directory.CreateDirectory(Path.Combine(portable, "python_embeded"));
File.WriteAllText(Path.Combine(portable, "ComfyUI", "main.py"), ""); File.WriteAllText(Path.Combine(portable, "ComfyUI", "folder_paths.py"), ""); File.WriteAllText(Path.Combine(portable, "python_embeded", "python.exe"), "");
Check(Inventory.NormalizeRoot(portable) == Path.Combine(portable, "ComfyUI") && Inventory.FindPython(Path.Combine(portable, "ComfyUI"), "").Contains("python_embeded"), "portable parent and bundled Python detected");
var toolsEnv = Environment.GetEnvironmentVariable("ANIMA_TOOLS_DIR");
var legacyToolsEnv = Environment.GetEnvironmentVariable("COMFYUI_ANIMA_TOOLS");
try
{
    Environment.SetEnvironmentVariable("ANIMA_TOOLS_DIR", null);
    Environment.SetEnvironmentVariable("COMFYUI_ANIMA_TOOLS", null);
    string AddTools(string comfyRoot, string name)
    {
        var folder = Path.Combine(comfyRoot, "custom_nodes", name);
        Directory.CreateDirectory(Path.Combine(folder, "js"));
        foreach (var filename in AnimaToolsDiscovery.DataFiles) File.WriteAllText(Path.Combine(folder, "js", filename), "[]");
        return folder;
    }
    var discoveryRoot = Path.Combine(work, "目录 with spaces");
    Check(AnimaToolsDiscovery.Resolve(discoveryRoot) is null, "absent tools remain optional");
    foreach (var name in new[] { AnimaToolsDiscovery.NodeId, AnimaToolsDiscovery.NodeId + "-main", AnimaToolsDiscovery.NodeId + "-master", "renamed 中文 provider" })
    {
        var instance = Path.Combine(discoveryRoot, name);
        var folder = AddTools(instance, name);
        Check(AnimaToolsDiscovery.Resolve(instance) == folder, "data signature discovers " + name);
    }
    var activeRoot = Path.Combine(discoveryRoot, "alias integration");
    var alias = AddTools(activeRoot, AnimaToolsDiscovery.NodeId + "-main");
    AddTools(activeRoot, "ignored.disabled");
    AddTools(activeRoot, "ignored.anima-installing");
    AddTools(activeRoot, ".ignored");
    Check(AnimaToolsDiscovery.Resolve(activeRoot) == alias, "disabled and staging copies do not create ambiguity");
    var animaManifest = manifest with { Nodes = [manifest.Nodes.Single(node => node.Id == AnimaToolsDiscovery.NodeId)] };
    var resolvedNodes = Inventory.ResolveNodeDirectories(activeRoot, animaManifest);
    var discoveredNodes = await Inventory.Nodes(activeRoot, animaManifest, null, default);
    Check(discoveredNodes.Single().Path == alias && discoveredNodes.Single().State != "缺失", "inventory reports the ZIP install's actual directory");
    var installPlan = Installer.PlanNodes(activeRoot, animaManifest).Single();
    Check(installPlan.Directory == alias && installPlan.PreserveExisting, "installer preserves alias installation without cloning a second copy");
    var startArguments = ServiceManager.WebUiArguments(new LauncherConfig { ComfyRoot = activeRoot, AppRoot = root }, "resources.json", resolvedNodes);
    Check(startArguments[startArguments.IndexOf("--anima-tools-dir") + 1] == alias, "WebUI startup receives the same resolved tools directory");
    var missingArguments = ServiceManager.WebUiArguments(new LauncherConfig { ComfyRoot = discoveryRoot, AppRoot = root }, "resources.json", Inventory.ResolveNodeDirectories(discoveryRoot, animaManifest));
    Check(!missingArguments.Contains("--anima-tools-dir"), "missing optional tools do not become an invalid explicit path");

    Environment.SetEnvironmentVariable("ANIMA_TOOLS_DIR", Path.Combine(work, "not-present"));
    Check(AnimaToolsDiscovery.Resolve(activeRoot, alias) == alias, "explicit selection has precedence over environment");
    await Throws(() => Task.FromResult(AnimaToolsDiscovery.Resolve(activeRoot)), "invalid selected environment never falls back to an automatic match");
    Environment.SetEnvironmentVariable("ANIMA_TOOLS_DIR", alias);
    Environment.SetEnvironmentVariable("COMFYUI_ANIMA_TOOLS", Path.Combine(work, "not-present-either"));
    Check(AnimaToolsDiscovery.Resolve(activeRoot) == alias, "primary environment wins over legacy environment");
    await Throws(() => Task.FromResult(AnimaToolsDiscovery.Resolve(activeRoot, Path.Combine(work, "invalid-explicit"))), "invalid explicit selection never falls back to valid environment");
    Environment.SetEnvironmentVariable("ANIMA_TOOLS_DIR", null);
    Environment.SetEnvironmentVariable("COMFYUI_ANIMA_TOOLS", alias);
    Check(AnimaToolsDiscovery.Resolve(activeRoot) == alias, "legacy environment remains supported");
    Environment.SetEnvironmentVariable("COMFYUI_ANIMA_TOOLS", null);
    var incompleteRoot = Path.Combine(discoveryRoot, "incomplete");
    Directory.CreateDirectory(Path.Combine(incompleteRoot, "custom_nodes", AnimaToolsDiscovery.NodeId + "-master", "js"));
    await Throws(() => Task.FromResult(Installer.PlanNodes(incompleteRoot, animaManifest)), "incomplete known installation blocks a duplicate clone");
    var partialRoot = Path.Combine(discoveryRoot, "partially renamed provider");
    var partialJs = Path.Combine(partialRoot, "custom_nodes", "custom provider name", "js");
    Directory.CreateDirectory(partialJs);
    File.WriteAllText(Path.Combine(partialJs, AnimaToolsDiscovery.DataFiles[0]), "[]");
    await Throws(() => Task.FromResult(Installer.PlanNodes(partialRoot, animaManifest)), "a renamed provider with only some data files blocks a duplicate clone");
    AddTools(activeRoot, AnimaToolsDiscovery.NodeId);
    await Throws(() => Task.FromResult(AnimaToolsDiscovery.Resolve(activeRoot)), "multiple valid providers require explicit selection");
    Check(AnimaToolsDiscovery.Resolve(activeRoot, alias) == alias, "explicit selection resolves multiple valid providers");
    var unusedState = Path.Combine(work, "ambiguous-install-state");
    var isolatedHandler = new FakeHandler();
    using var isolatedDownloads = new Downloads(null, isolatedHandler);
    var rejectedInstaller = new Installer(unusedState, animaManifest, isolatedDownloads, _ => { }, null);
    try { await rejectedInstaller.Install(new LauncherConfig { ComfyRoot = activeRoot, Python = "must-not-run.exe" }, false, default); throw new Exception("Ambiguous install unexpectedly ran"); }
    catch (InvalidDataException error) { Check(error.Message.Contains("多个") && isolatedHandler.Seen.Count == 0 && !Directory.Exists(unusedState), "ambiguous installation fails before commands, downloads, or state writes"); }
}
finally
{
    Environment.SetEnvironmentVariable("ANIMA_TOOLS_DIR", toolsEnv);
    Environment.SetEnvironmentVariable("COMFYUI_ANIMA_TOOLS", legacyToolsEnv);
}
await Throws(() => { new LauncherConfig { SchemaVersion = 9 }.Validate(); return Task.CompletedTask; }, "future config schema rejected");

var interrupted = Path.Combine(work, "interrupted.bin");
var retryAttempt = 0;
handler.Callback = request =>
{
    if (retryAttempt++ == 0)
    {
        var content = new StreamContent(new MemoryStream(data[..1000]));
        content.Headers.ContentLength = data.Length;
        return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = content });
    }
    Check(request.Headers.Range?.Ranges.Single().From == 1000, "early EOF retries from retained bytes");
    var response = new HttpResponseMessage(HttpStatusCode.PartialContent) { Content = new ByteArrayContent(data[1000..]) };
    response.Content.Headers.ContentRange = new ContentRangeHeaderValue(1000, data.Length - 1, data.Length);
    return Task.FromResult(response);
};
await download.Fetch("retry", "https://example.com/a", interrupted, data.Length, hash, null, default);
Check(File.ReadAllBytes(interrupted).SequenceEqual(data), "retry completes and validates interrupted download");
var paused = Path.Combine(work, "paused.bin");
using (var cancellation = new CancellationTokenSource())
{
    handler.Callback = _ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(new PausingStream(data, cancellation)) });
    await Throws(() => download.Fetch("pause", "https://example.com/a", paused, data.Length, hash, null, cancellation.Token), "pause interrupts active transfer");
}
Check(!File.Exists(paused) && new FileInfo(paused + ".part").Length == 1000, "pause retains a resumable partial without publishing final file");
Downloads.CancelPartial(paused);
Check(!File.Exists(paused + ".part") && !File.Exists(paused + ".part.json"), "cancel removes only partial state");
var bigData = new byte[65 * 1024 * 1024]; Array.Fill(bigData, (byte)37);
var bigHash = Convert.ToHexString(SHA256.HashData(bigData));
var ranges = new List<(long, long)>();
handler.Callback = request =>
{
    var range = request.Headers.Range!.Ranges.Single(); var from = range.From!.Value; var to = range.To!.Value; ranges.Add((from, to));
    var response = new HttpResponseMessage(HttpStatusCode.PartialContent) { Content = new ByteArrayContent(bigData, (int)from, (int)(to - from + 1)) };
    response.Content.Headers.ContentRange = new ContentRangeHeaderValue(from, to, bigData.Length);
    return Task.FromResult(response);
};
await download.Fetch("large", "https://example.com/large", Path.Combine(work, "large.bin"), bigData.Length, bigHash, null, default);
Check(ranges.Count == 3 && ranges[1].Item1 == 32 * 1024 * 1024 && ranges[2].Item2 == bigData.Length - 1, "large artifacts use continuous bounded ranges");
var zip = Path.Combine(work, "evil.zip");
using (var archive = ZipFile.Open(zip, ZipArchiveMode.Create)) { using var writer = new StreamWriter(archive.CreateEntry("../escaped.txt").Open()); writer.Write("bad"); }
await Throws(() => { Installer.ExtractZip(zip, Path.Combine(work, "extract")); return Task.CompletedTask; }, "zip traversal rejected");

// Deterministic failures must not loop forever behind a retained .part file.
var stale = Path.Combine(work, "stale-range.bin");
File.WriteAllBytes(stale + ".part", data[..1000]);
JsonFile.Write(stale + ".part.json", new ResumeInfo(hash, data.Length, "https://example.com/s", null));
var staleCalls = 0;
handler.Callback = _ =>
{
    staleCalls++;
    if (staleCalls == 1)
    {
        var wrong = new HttpResponseMessage(HttpStatusCode.PartialContent) { Content = new ByteArrayContent(data) };
        wrong.Content.Headers.ContentRange = new ContentRangeHeaderValue(0, data.Length - 1, data.Length); // From=0 ≠ requested 1000
        return Task.FromResult(wrong);
    }
    // After self-heal the partial is gone; offset 0 issues no Range and gets a full response.
    return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(data) });
};
await download.Fetch("stale", "https://example.com/s", stale, data.Length, hash, null, default);
Check(staleCalls == 2 && File.ReadAllBytes(stale).SequenceEqual(data), "range mismatch self-heals with one fresh retry");

var managed = Path.Combine(work, "managed-root"); Directory.CreateDirectory(managed);
File.WriteAllText(Path.Combine(managed, ".anima-revision.json"), "{}");
Check(Installer.ConstraintsFor(true, manifest, "torch==9.9.9").SequenceEqual(manifest.PythonConstraints), "managed root uses full lock");
Check(Installer.ConstraintsFor(false, manifest, "torch==9.9.9\n").SequenceEqual(new[] { "torch==9.9.9" }), "imported root freezes only torch pins");

var sam2 = "numpy\n git+https://github.com/facebookresearch/sam2 \nsam2 @ git+https://github.com/facebookresearch/sam2@aaaaaaaa\ngit+https://github.com/facebookresearch/sam2.git@v1.0\nfoo==1";
var pinned = Installer.PinSam2(sam2, manifest.Sam2Commit);
Check(pinned is not null && pinned.Split('\n').Count(line => line == "SAM-2 @ git+https://github.com/facebookresearch/sam2@" + manifest.Sam2Commit) == 3, "sam2 variants all pinned to a named locked requirement for wheel cache reuse");
Check(Installer.PinSam2("numpy==1\nfoo==2", manifest.Sam2Commit) is null, "requirements without sam2 untouched");

var fakeConfig = new LauncherConfig { AppRoot = Path.Combine(work, "app"), DataDir = Path.Combine(work, "data"), ComfyPort = 18188 };
var goodHealth = JsonDocument.Parse("{\"app_dir\":\"" + fakeConfig.AppRoot.Replace("\\", "\\\\") + "\",\"data_dir\":\"" + fakeConfig.DataDir.Replace("\\", "\\\\") + "\",\"comfy_url\":\"http://127.0.0.1:18188\"}").RootElement.Clone();
Check(ServiceManager.IsOurWebUi(goodHealth, fakeConfig), "matching launcher-health reused");
Check(!ServiceManager.IsOurWebUi(null, fakeConfig), "missing health rejected");
Check(!ServiceManager.IsOurWebUi(JsonDocument.Parse("{}").RootElement, fakeConfig), "empty health object rejected without throwing");
Check(!ServiceManager.IsOurWebUi(JsonDocument.Parse("{\"app_dir\":null,\"comfy_url\":null}").RootElement, fakeConfig), "null fields rejected without throwing");
Check(!ServiceManager.IsOurWebUi(JsonDocument.Parse("[]").RootElement, fakeConfig), "non-object health rejected");

// Version switching helpers: workbench identification + owned-process records.
Check(ServiceManager.IsWorkbenchHealth(JsonDocument.Parse("{\"app\":\"anima-random-studio\",\"app_dir\":\"x\",\"data_dir\":\"y\",\"comfy_url\":\"z\"}").RootElement), "workbench health identified by app field");
Check(!ServiceManager.IsWorkbenchHealth(JsonDocument.Parse("{\"app\":\"comfyui\"}").RootElement), "foreign app rejected");
Check(!ServiceManager.IsWorkbenchHealth(null), "missing health not ours");
Check(!ServiceManager.IsWorkbenchHealth(goodHealth), "health without app field is not identified as workbench");
var legacyOwned = JsonFile.Read<OwnedProcess[]>(WriteJson(work, "owned-legacy.json", "[{\"pid\":123,\"startTimeUtcTicks\":456,\"executable\":\"python.exe\",\"role\":\"WebUI\"}]"));
Check(legacyOwned.Single().ShutdownToken is null, "legacy process record without token deserializes");
var tokenOwned = JsonFile.Read<OwnedProcess[]>(WriteJson(work, "owned-token.json", "[{\"pid\":123,\"startTimeUtcTicks\":456,\"executable\":\"python.exe\",\"role\":\"WebUI\",\"shutdownToken\":\"abc\"}]"));
Check(tokenOwned.Single().ShutdownToken == "abc", "shutdown token round-trips");

// Resource discovery may be incomplete before a user imports a model. Opening the
// workbench must still work, and duplicate basenames must never choose a random file.
var noModels = ServiceManager.ResourceBindings(JsonDocument.Parse("{}").RootElement);
Check(noModels.Count == 0, "empty model inventory does not block service readiness");
var resourceNodes = JsonDocument.Parse("""
    {"UNETLoader":{"input":{"required":{"unet_name":[["A/anima-base-v1.0.safetensors","B/anima-base-v1.0.safetensors","Krea/krea2_turbo_int8_convrot.safetensors"]]}}},
     "CLIPLoader":{"input":{"required":{"clip_name":[["Encoders/qwen_3_06b_base.safetensors"]]}}},
     "VAELoader":{"input":{"required":{"vae_name":[["qwen_image_vae.safetensors"]]}}}}
    """).RootElement;
var availableBindings = ServiceManager.ResourceBindings(resourceNodes);
Check(!availableBindings.ContainsKey("anima-base-v1.0.safetensors") && availableBindings["krea2_turbo_int8_convrot.safetensors"] == "Krea/krea2_turbo_int8_convrot.safetensors", "ambiguous base model omitted while available profile stays usable");
Check(availableBindings["qwen_3_06b_base.safetensors"] == "Encoders/qwen_3_06b_base.safetensors" && availableBindings["qwen_image_vae.safetensors"] == "qwen_image_vae.safetensors", "available encoder and shared VAE preserve their actual relative paths");
var exactNodes = JsonDocument.Parse("""{"UNETLoader":{"input":{"required":{"unet_name":[["anima-base-v1.0.safetensors","Other/anima-base-v1.0.safetensors"]]}}}}""").RootElement;
Check(ServiceManager.ResourceBindings(exactNodes)["anima-base-v1.0.safetensors"] == "anima-base-v1.0.safetensors", "unambiguous exact model path wins over matching subfolder basename");

foreach (var terminal in new[] { "completed", "stopped", "error", "cancelled" })
    Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{\"batch\":{\"status\":\"" + terminal + "\"},\"queue\":[]}").RootElement) == WorkbenchActivity.Idle, "retained " + terminal + " batch permits version switching");
foreach (var activeStatus in new[] { "running", "stopping" })
    Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{\"batch\":{\"status\":\"" + activeStatus + "\"},\"queue\":[]}").RootElement) == WorkbenchActivity.Busy, activeStatus + " batch blocks version switching");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{\"batch\":null,\"queue\":[]}").RootElement) == WorkbenchActivity.Idle, "unused workbench is idle");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{\"batch\":null,\"queue\":[{}]}").RootElement) == WorkbenchActivity.Busy, "queued work blocks version switching even without active batch");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("""{"batch":{"kind":"prompt_preview","stage":"prompt_processing","status":"running"},"queue":[]}""").RootElement) == WorkbenchActivity.Busy, "running standalone rewrite blocks version switching");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("""{"batch":null,"queue":[{"kind":"prompt_preview","job_id":"rewrite"}]}""").RootElement) == WorkbenchActivity.Busy, "queued standalone rewrite blocks version switching");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("""{"batch":null,"queue":[],"ai_busy":true}""").RootElement) == WorkbenchActivity.Busy, "independent AI jobs block version switching with an empty generation queue");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("""{"batch":null,"queue":[],"ai_busy":false}""").RootElement) == WorkbenchActivity.Idle, "idle AI and generation queues permit version switching");
Check(RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("""{"batch":null,"queue":[],"ai_busy":"invalid"}""").RootElement) == WorkbenchActivity.Unknown, "malformed AI activity never authorizes an automatic stop");
Check(RuntimePolicies.WorkbenchActivity(null) == WorkbenchActivity.Unknown && RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{}").RootElement) == WorkbenchActivity.Unknown && RuntimePolicies.WorkbenchActivity(JsonDocument.Parse("{\"batch\":{},\"queue\":[]}").RootElement) == WorkbenchActivity.Unknown, "missing or malformed activity never authorizes an automatic stop");
var versionsRoot = Path.Combine(work, "versions");
var oldVersion = Path.Combine(versionsRoot, "app-old");
var newVersion = Path.Combine(versionsRoot, "app-new");
Check(RuntimePolicies.ShouldSwitchBundledVersion(oldVersion, newVersion, versionsRoot, true, false), "managed old snapshot may upgrade when unpinned");
Check(!RuntimePolicies.ShouldSwitchBundledVersion(oldVersion, newVersion, versionsRoot, true, true), "user rollback pin survives the next launcher start");
Check(!RuntimePolicies.ShouldSwitchBundledVersion(oldVersion, newVersion, versionsRoot, false, false) && !RuntimePolicies.ShouldSwitchBundledVersion(newVersion, newVersion, versionsRoot, true, false), "first setup and current snapshot do not trigger an upgrade");
Check(!RuntimePolicies.ShouldSwitchBundledVersion(root, newVersion, versionsRoot, true, false) && !RuntimePolicies.ShouldSwitchBundledVersion(Path.Combine(work, "versions-other", "app-old"), newVersion, versionsRoot, true, false), "source checkouts and sibling paths are never automatic upgrade targets");
var scriptPath = Path.Combine(oldVersion, "run.py");
Check(RuntimePolicies.CommandLineMatchesSnapshot("python.exe \"" + scriptPath + "\" --port 8190", oldVersion), "snapshot ownership matches the absolute run.py argument");
Check(!RuntimePolicies.CommandLineMatchesSnapshot("python.exe -c print(1) --output \"" + oldVersion + "\"", oldVersion) && !RuntimePolicies.CommandLineMatchesSnapshot("python.exe \"" + scriptPath + ".other\"", oldVersion), "directory mentions and similar script names do not authorize process termination");
var originalConfig = new LauncherConfig { ComfyRoot = Path.Combine(work, "original"), ComfyArguments = ["--lowvram"], PinnedAppRoot = oldVersion };
var taskConfig = RuntimePolicies.SnapshotConfig(originalConfig);
originalConfig.ComfyRoot = Path.Combine(work, "changed");
originalConfig.ComfyArguments.Add("--cpu");
Check(taskConfig.ComfyRoot != originalConfig.ComfyRoot && taskConfig.ComfyArguments.SequenceEqual(new[] { "--lowvram" }) && taskConfig.PinnedAppRoot == oldVersion, "task snapshot preserves paths, rollback policy, and independent argument list");
await ThrowsType<InvalidDataException>(() => Task.FromResult(RuntimePolicies.SnapshotConfig(new LauncherConfig { WebPort = 8188 })), "invalid draft fails before becoming a task snapshot");
var legacyConfig = JsonSerializer.Deserialize<LauncherConfig>("{\"setupComplete\":true}", JsonFile.Options)!;
Check(!legacyConfig.StartOnLaunch && legacyConfig.SelectedProfile == "anima" && legacyConfig.PinnedAppRoot == "", "legacy configuration defaults to an explicit start and Anima profile");
var serviceRuntime = Path.Combine(work, "service-runtime");
var serviceConfig = new LauncherConfig { ManagedComfy = true, RuntimeRoot = serviceRuntime };
var serviceEnvironment = ServiceManager.BuildRuntimeEnvironment(serviceConfig);
Check(serviceEnvironment["HF_HOME"] == Path.Combine(serviceRuntime, "cache", "huggingface")
    && serviceEnvironment["HF_HUB_CACHE"] == serviceEnvironment["HUGGINGFACE_HUB_CACHE"]
    && serviceEnvironment["TORCH_HOME"] == Path.Combine(serviceRuntime, "cache", "torch")
    && serviceEnvironment["TEMP"] == Path.Combine(serviceRuntime, "temp") && serviceEnvironment["TMP"] == serviceEnvironment["TEMP"],
    "managed services route model caches and temporary files to the selected runtime volume");
Check(serviceEnvironment.Where(pair => pair.Key != "LORA_MANAGER_PORTABLE").All(pair => pair.Value.StartsWith(serviceRuntime + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
    && !Directory.Exists(serviceRuntime), "runtime environment planning confines all overrides to the chosen root without creating directories");
var inheritedHfHome = Environment.GetEnvironmentVariable("HF_HOME");
var serviceInfo = Commands.Info("python.exe", [], work, serviceEnvironment);
Check(serviceInfo.Environment["HF_HOME"] == serviceEnvironment["HF_HOME"] && serviceInfo.Environment["TMP"] == serviceEnvironment["TMP"]
    && Environment.GetEnvironmentVariable("HF_HOME") == inheritedHfHome, "runtime cache overrides apply only to child process configuration");
var legacyServiceEnvironment = ServiceManager.BuildRuntimeEnvironment(new LauncherConfig { ManagedComfy = true });
Check(legacyServiceEnvironment.Count == 1 && legacyServiceEnvironment["LORA_MANAGER_PORTABLE"] == "1", "legacy managed environments without a runtime path retain their cache defaults");
var importedServiceEnvironment = ServiceManager.BuildRuntimeEnvironment(new LauncherConfig { RuntimeRoot = serviceRuntime });
var importedServiceInfo = Commands.Info("python.exe", [], work, importedServiceEnvironment);
importedServiceInfo.Environment.TryGetValue("HF_HOME", out var importedHfHome);
Check(importedServiceEnvironment.Count == 0 && importedHfHome == inheritedHfHome,
    "imported environments preserve inherited model-cache settings even when an installer cache root is configured");
Check(ServiceManager.BuildRuntimeEnvironment(new LauncherConfig { RuntimeRoot = serviceRuntime }, hasManagedMarker: true)["HF_HOME"] == serviceEnvironment["HF_HOME"],
    "a managed repository marker restores runtime cache routing for an older saved configuration");
var profiles = JsonFile.Read<ModelProfilesManifest>(Path.Combine(manifestDir, "model-profiles.json"));
var animaModels = profiles.RequiredModels(models, "anima");
var kreaModels = profiles.RequiredModels(models, "krea2");
Check(animaModels.Length == 3 && animaModels.All(m => m.Id is "anima-base-v1" or "qwen-text" or "qwen-vae"), "Anima install selects only its three required base resources");
Check(kreaModels.Length == 3 && kreaModels.All(m => m.Id is "krea2-turbo" or "qwen3vl-krea2" or "qwen-vae"), "Krea install selects its profile resources and shared VAE");
await ThrowsType<InvalidDataException>(() => Task.FromResult(profiles.RequiredModels(models, "unknown")), "unknown model profile is rejected before installation");
var installParent = Path.Combine(work, "fresh-install-parent");
var installDraft = new LauncherConfig { InstallRoot = installParent, SelectedProfile = "anima", ComfyArguments = ["--lowvram"] };
var planState = Path.Combine(work, "plan-state");
var installationPlan = InstallationPlanner.Create(installDraft, manifest, planState, true, models, profiles);
Check(installationPlan.ComfyRoot == Path.Combine(installParent, "ComfyUI") && installationPlan.RuntimeRoot == Path.Combine(installParent, "runtime") && installationPlan.CreateConfig().Python == Path.Combine(installParent, "ComfyUI", ".venv", "Scripts", "python.exe"), "fresh install derives sibling environment and runtime directories from one parent");
installDraft.InstallRoot = Path.Combine(work, "later-edit");
installDraft.ComfyArguments.Add("--cpu");
var disposablePlanConfig = installationPlan.CreateConfig();
disposablePlanConfig.ComfyArguments.Clear();
Check(installationPlan.ComfyRoot == Path.Combine(installParent, "ComfyUI") && installationPlan.CreateConfig().ComfyArguments.SequenceEqual(new[] { "--lowvram" }), "installation plan stays unchanged after UI edits and returned-config mutations");
Check(!Directory.Exists(installParent) && !Directory.Exists(planState), "creating an installation plan performs no installation or directory writes");
var volumeEstimate = InstallationPlanner.EstimateVolumes(installationPlan);
Check(volumeEstimate.Length == 1 && volumeEstimate[0].RequiredBytes == installationPlan.EnvironmentBytes + installationPlan.RuntimeBytes + 256L * 1024 * 1024, "same-volume installation includes both environment and runtime reserves once");
var legacyInstallRoot = Path.Combine(work, "legacy-comfy-root");
var legacyPlan = InstallationPlanner.Create(new LauncherConfig { ComfyRoot = legacyInstallRoot }, manifest, planState, true);
Check(legacyPlan.ComfyRoot == legacyInstallRoot && legacyPlan.RuntimeRoot == planState, "legacy direct ComfyUI install path remains compatible");
await ThrowsType<InvalidDataException>(() => Task.FromResult(InstallationPlanner.Create(new LauncherConfig { ComfyRoot = legacyInstallRoot, RuntimeRoot = Path.Combine(legacyInstallRoot, "runtime") }, manifest, planState, true)), "nested runtime directory is rejected before installation");
Check(InstallationPlanner.IsNvidiaDriverSupported("580.00") && InstallationPlanner.IsNvidiaDriverSupported("580.10") && !InstallationPlanner.IsNvidiaDriverSupported("579.99") && !InstallationPlanner.IsNvidiaDriverSupported("not-a-driver"), "CUDA driver preflight accepts the minimum and rejects older or invalid versions");

var remainingTarget = Path.Combine(work, "remaining-download.bin");
Check(Downloads.RemainingBytes(remainingTarget, data.Length, hash) == data.Length, "missing download reserves its full size");
File.WriteAllBytes(remainingTarget + ".part", data[..1000]);
JsonFile.Write(remainingTarget + ".part.json", new ResumeInfo(hash, data.Length, "https://example.com/model", null));
Check(Downloads.RemainingBytes(remainingTarget, data.Length, hash) == data.Length - 1000, "matching resume identity credits only the retained partial bytes");
JsonFile.Write(remainingTarget + ".part.json", new ResumeInfo(new string('0', 64), data.Length, "https://example.com/model", null));
Check(Downloads.RemainingBytes(remainingTarget, data.Length, hash) == data.Length, "wrong partial checksum identity receives no disk-space credit");
File.WriteAllText(remainingTarget + ".part.json", "broken");
Check(Downloads.RemainingBytes(remainingTarget, data.Length, hash) == data.Length, "corrupt partial metadata retains a conservative full allocation");
JsonFile.Write(remainingTarget + ".part.json", new ResumeInfo(hash, 500, "https://example.com/model", null));
Check(Downloads.RemainingBytes(remainingTarget, 500, hash) == 500, "oversized partial receives no disk-space credit");
File.WriteAllBytes(remainingTarget, data);
Check(Downloads.RemainingBytes(remainingTarget, data.Length, hash) == 0, "existing final file requires no duplicate allocation before integrity verification");

var resumeManifest = manifest with
{
    Nodes = [],
    Tools = [new Artifact("resume-tool", "https://example.com/tool.zip", data.Length, hash, "tool.exe")],
    TorchWheels = [new Artifact("resume-wheel", "https://example.com/torch.whl", data.Length, hash, "torch.whl")],
    PythonRuntime = PythonRuntimeInstallation.Resolve(manifest) with
    {
        Artifact = new Artifact("resume-python", "https://example.com/python.tar.gz", data.Length, hash, "python.exe")
            { ArchiveFormat = "tar.gz" }
    },
};
var resumedConfig = new LauncherConfig { InstallRoot = Path.Combine(work, "resume-install") };
var resumeState = Path.Combine(work, "resume-install-state");
var emptyResumePlan = InstallationPlanner.Create(resumedConfig, resumeManifest, resumeState, true);
var runtimeCache = Path.Combine(emptyResumePlan.RuntimeRoot, "cache");
var wheelCache = Path.Combine(runtimeCache, "wheels", "torch.whl");
Directory.CreateDirectory(Path.GetDirectoryName(wheelCache)!);
File.WriteAllBytes(wheelCache + ".part", data[..1000]);
JsonFile.Write(wheelCache + ".part.json", new ResumeInfo(hash, data.Length, "https://example.com/torch.whl", null));
var partialResumePlan = InstallationPlanner.Create(resumedConfig, resumeManifest, resumeState, true);
var partialAllocationCredit = Math.Min(data.Length, DownloadDiskSpace.AllocatedBytes(wheelCache + ".part"));
Check(partialResumePlan.RuntimeBytes == emptyResumePlan.RuntimeBytes - partialAllocationCredit
    && partialResumePlan.EstimatedDownloadBytes == emptyResumePlan.EstimatedDownloadBytes - 1000,
    "resumed installation separates actual allocated disk bytes from retained network bytes");
File.WriteAllBytes(wheelCache, data);
File.WriteAllBytes(Path.Combine(runtimeCache, "resume-tool.zip"), data);
var pythonArchive = ArtifactCache.PathFor(emptyResumePlan.RuntimeRoot, resumeManifest.PythonRuntime!.Artifact);
Directory.CreateDirectory(Path.GetDirectoryName(pythonArchive)!);
File.WriteAllBytes(pythonArchive, data);
var cachedPlan = await InstallationPlanner.RefreshSpaceEstimateAsync(emptyResumePlan, default);
Check(cachedPlan.EstimatedDownloadBytes == 0 && cachedPlan.RuntimeBytes == cachedPlan.RuntimeReserveBytes, "verified complete caches remove download allocation from the frozen plan");
var corruptWheel = data.ToArray(); corruptWheel[0] ^= 1;
File.WriteAllBytes(wheelCache, corruptWheel);
var damagedCachePlan = await InstallationPlanner.RefreshSpaceEstimateAsync(emptyResumePlan, default);
Check(damagedCachePlan.EstimatedDownloadBytes == data.Length, "same-size corrupt legacy cache is excluded and fully budgeted for replacement");
Check(File.ReadAllBytes(wheelCache).SequenceEqual(corruptWheel), "space preflight never deletes or rewrites a corrupt cache");
File.WriteAllBytes(wheelCache, data);

var resumedEnvironment = emptyResumePlan.CreateConfig();
var resumedVenv = Path.Combine(resumedEnvironment.ComfyRoot, ".venv");
Directory.CreateDirectory(Path.Combine(resumedVenv, "Scripts"));
File.WriteAllText(Path.Combine(resumedVenv, "Scripts", "python.exe"), "fixture");
File.WriteAllText(Path.Combine(resumedVenv, "pyvenv.cfg"), "home = fixture");
JsonFile.Write(Path.Combine(resumedEnvironment.ComfyRoot, ".anima-revision.json"), resumeManifest.Comfy);
File.WriteAllLines(Path.Combine(resumedEnvironment.ComfyRoot, ".anima-constraints.txt"), resumeManifest.PythonConstraints);
foreach (var (package, version) in new[] { ("torch", resumeManifest.TorchVersion), ("torchvision", resumeManifest.TorchVisionVersion), ("torchaudio", resumeManifest.TorchAudioVersion) })
{
    var metadata = Path.Combine(resumedVenv, "Lib", "site-packages", package + "-" + version + ".dist-info");
    Directory.CreateDirectory(metadata);
    File.WriteAllText(Path.Combine(metadata, "RECORD"), "");
    File.WriteAllText(Path.Combine(metadata, "METADATA"), "Name: " + package + "\nVersion: " + version + "\n");
}
JsonFile.Write(Path.Combine(resumeState, "install-state.json"), new InstallJournal(resumedEnvironment.ComfyRoot, "验证运行依赖", "interrupted", DateTime.UtcNow));
var completedResumePlan = InstallationPlanner.Create(resumedConfig, resumeManifest, resumeState, true);
Check(completedResumePlan.EnvironmentBytes < 512L * 1024 * 1024 && completedResumePlan.RuntimeBytes < 512L * 1024 * 1024, "completed core stages and valid caches allow low-space continuation without a second full install reserve");
InstallationPlanner.PreserveCompletedStages(resumedEnvironment, resumeManifest, resumeState);
JsonFile.Write(Path.Combine(resumeState, "install-state.json"), new InstallJournal(resumedEnvironment.ComfyRoot, "准备隔离安装工具", "running", DateTime.UtcNow));
var restartedResumePlan = InstallationPlanner.Create(resumedConfig, resumeManifest, resumeState, true);
Check(restartedResumePlan.EnvironmentBytes == completedResumePlan.EnvironmentBytes, "completed stage evidence survives a restarted journal's earlier stage");
var changedLock = resumeManifest with { PythonConstraints = resumeManifest.PythonConstraints.Append("new-test-dependency==1.0").ToArray() };
var changedResumePlan = InstallationPlanner.Create(resumedConfig, changedLock, resumeState, true);
Check(changedResumePlan.EnvironmentBytes > completedResumePlan.EnvironmentBytes + 8L * 1024 * 1024 * 1024, "changed dependency lock does not reuse another manifest's completion record");

File.WriteAllText(Path.Combine(resumedEnvironment.ComfyRoot, "main.py"), "fixture");
File.WriteAllText(Path.Combine(resumedEnvironment.ComfyRoot, "folder_paths.py"), "fixture");
var unrelatedDefaultModel = Path.Combine(resumedEnvironment.ComfyRoot, "models", animaModels[0].Category, animaModels[0].RelativePath);
Directory.CreateDirectory(Path.GetDirectoryName(unrelatedDefaultModel)!);
File.WriteAllText(unrelatedDefaultModel, "import must not verify this model");
var importedPlan = InstallationPlanner.Create(resumedEnvironment, resumeManifest, resumeState, false, models, profiles);
Check(importedPlan.Downloads.Length == 0 && importedPlan.EstimatedDownloadBytes == 0, "import repair does not reserve optional base models or fresh-install tools");
var importedPrepared = await InstallationPlanner.PreparePlanAsync(importedPlan, models, profiles, "missing-probe-script.py", default);
Check(importedPrepared.RuntimeArtifactsPrepared && importedPrepared.ModelIds.IsEmpty && importedPrepared.ModelInventory.IsEmpty
    && importedPrepared.Downloads.IsEmpty && importedPrepared.ConfigurationJson == importedPlan.ConfigurationJson
    && File.ReadAllText(unrelatedDefaultModel) == "import must not verify this model"
    && importedPrepared.EstimatedDownloadBytes == 0
    && (await InstallationPlanner.RefreshSpaceEstimateAsync(importedPrepared, default)).EstimatedDownloadBytes == 0,
    "import planning prepares native scope without probing models, changing unrelated corrupt files or adding downloads");
var deferredPathsPreflight = await InstallationPlanner.PreflightAsync(importedPlan with { ModelPathsDeferred = true }, default);
Check(deferredPathsPreflight.CanInstall && deferredPathsPreflight.Issues.Single(issue => issue.Code == "model_paths_deferred").Blocking == false,
    "deferred model path discovery remains visible without blocking dependency recovery");

var smallModels = models with { Models = models.Models.Select(m => m with { Size = data.Length, Sha256 = hash }).ToArray() };
var externalModelRoot = Path.Combine(work, "external-model-paths");
var existingExternalModel = Path.Combine(externalModelRoot, "diffusion_models", "nested", animaModels[0].RelativePath);
Directory.CreateDirectory(Path.GetDirectoryName(existingExternalModel)!);
File.WriteAllBytes(existingExternalModel, corruptWheel);
var separateVolume = Path.GetPathRoot(work)!.Equals(@"Z:\", StringComparison.OrdinalIgnoreCase) ? @"Y:\" : @"Z:\";
var separateModelRoot = Path.Combine(separateVolume, "anima-preflight-test-" + Guid.NewGuid().ToString("N"));
var externalProbe = new ProbeResult(resumedEnvironment.ComfyRoot, resumedEnvironment.Python, new Dictionary<string, string[]>
{
    ["diffusion_models"] = [Path.Combine(externalModelRoot, "diffusion_models")],
    ["text_encoders"] = [Path.Combine(separateModelRoot, "text_encoders")],
    ["vae"] = [Path.Combine(separateModelRoot, "vae")],
});
var relocatedPlan = await InstallationPlanner.ResolveModelDestinationsAsync(
    InstallationPlanner.Create(resumedConfig, resumeManifest, resumeState, true, smallModels, profiles), externalProbe, smallModels, profiles, default);
Check(relocatedPlan.Downloads.Single(a => a.Destination == existingExternalModel).InEnvironment && relocatedPlan.EstimatedDownloadBytes == 2 * data.Length, "resumed planning reuses an existing model and budgets the other two base files without optional SeedVR2");
var relocatedVolumes = InstallationPlanner.EstimateVolumes(relocatedPlan);
var relocatedBudgetDiagnostic = new
{
    relocatedPlan.EnvironmentReserveBytes, relocatedPlan.RuntimeReserveBytes, relocatedPlan.EnvironmentBytes, relocatedPlan.RuntimeBytes,
    ModelBytes = data.Length, PartialWheelAllocationCredit = partialAllocationCredit, Volumes = relocatedVolumes,
    Artifacts = relocatedPlan.Downloads.Select(artifact => new
    {
        artifact.Destination, artifact.Size, artifact.InEnvironment, artifact.Bundled, artifact.VerifiedExisting,
        artifact.RequiresReplacement, artifact.RemainingBytes, artifact.RemainingAllocationBytes,
        artifact.LegacyDestinations, artifact.VerifiedLegacyDestinations
    }).ToArray()
};
JsonFile.Write(Path.Combine(work, "relocated-budget-diagnostic.json"), relocatedBudgetDiagnostic);
Console.WriteLine("Relocated volume budget diagnostic: " + Path.Combine(work, "relocated-budget-diagnostic.json"));
var unverifiedRuntimeArtifacts = relocatedPlan.Downloads.Where(artifact => !artifact.InEnvironment).ToArray();
var expectedUnverifiedRuntimeAllocation = 3L * data.Length - partialAllocationCredit;
Check(unverifiedRuntimeArtifacts.Length == 3
    && unverifiedRuntimeArtifacts.Single(artifact => Path.GetFileName(artifact.Destination) == "torch.whl").RemainingAllocationBytes == data.Length - partialAllocationCredit
    && unverifiedRuntimeArtifacts.Single(artifact => Path.GetFileName(artifact.Destination) == "tool.zip").RemainingAllocationBytes == data.Length
    && unverifiedRuntimeArtifacts.Single(artifact => Path.GetFileName(artifact.Destination) == "python.tar.gz").RemainingAllocationBytes == data.Length
    && relocatedPlan.RuntimeBytes == relocatedPlan.RuntimeReserveBytes + expectedUnverifiedRuntimeAllocation,
    "new relocated plan conservatively budgets its unverified tool/Python caches and credits only the wheel partial allocation");
Check(relocatedVolumes.Single(v => v.Volume == separateVolume).RequiredBytes == 2 * data.Length + 256L * 1024 * 1024
    && relocatedVolumes.Single(v => v.Volume.Equals(Path.GetPathRoot(work), StringComparison.OrdinalIgnoreCase)).RequiredBytes
        == relocatedPlan.EnvironmentReserveBytes + relocatedPlan.RuntimeReserveBytes + expectedUnverifiedRuntimeAllocation + data.Length + 256L * 1024 * 1024,
    "each volume includes only its own unverified models and cache allocations plus component reserves and one safety margin");
await ThrowsType<InvalidDataException>(() => InstallationPlanner.RefreshSpaceEstimateAsync(relocatedPlan, default), "preflight verifies the existing effective model path instead of a hardcoded models directory");
File.WriteAllBytes(existingExternalModel, data);
var verifiedRelocatedPlan = await InstallationPlanner.RefreshSpaceEstimateAsync(relocatedPlan, default);
Check(verifiedRelocatedPlan.EstimatedDownloadBytes == 2 * data.Length, "verified external models need no duplicate download allocation");
Check(verifiedRelocatedPlan.Downloads.Where(artifact => !artifact.InEnvironment).All(artifact => artifact.RemainingAllocationBytes == 0)
    && verifiedRelocatedPlan.RuntimeBytes == verifiedRelocatedPlan.RuntimeReserveBytes,
    "strong cache verification releases all three runtime archive allocations without dropping runtime component reserves");
var verifiedRelocatedVolumes = InstallationPlanner.EstimateVolumes(verifiedRelocatedPlan);
Check(verifiedRelocatedVolumes.Single(v => v.Volume == separateVolume).RequiredBytes == 2 * data.Length + 256L * 1024 * 1024
    && verifiedRelocatedVolumes.Single(v => v.Volume.Equals(Path.GetPathRoot(work), StringComparison.OrdinalIgnoreCase)).RequiredBytes == verifiedRelocatedPlan.EnvironmentReserveBytes + verifiedRelocatedPlan.RuntimeReserveBytes + 256L * 1024 * 1024,
    "verified external contents release only their own allocation while offline model volume and component reserves remain");

var metadataRoot = Path.Combine(work, "model-metadata");
Directory.CreateDirectory(metadataRoot);
var skippedMetadata = await ModelMetadata.EnsureDefaultAsync(new LauncherConfig { SelectedProfile = "krea2" }, manifest, models, profiles, Path.Combine(metadataRoot, "krea.safetensors"), default);
Check(!skippedMetadata.Created, "Krea profile never receives automatic Anima metadata");
var preservedModel = Path.Combine(metadataRoot, "preserved", profiles.Get("anima").ModelName);
Directory.CreateDirectory(Path.GetDirectoryName(preservedModel)!);
var preservedSidecar = Path.ChangeExtension(preservedModel, ".metadata.json");
File.WriteAllText(preservedSidecar, "user-authored metadata");
File.WriteAllText(preservedModel, "incorrect model fixture");
await ThrowsType<InvalidDataException>(() => ModelMetadata.EnsureDefaultAsync(new LauncherConfig(), manifest, models, profiles, preservedModel, default), "existing sidecar cannot bypass official model verification");
Check(File.ReadAllText(preservedSidecar) == "user-authored metadata", "existing model metadata is preserved when verification fails");
var invalidModel = Path.Combine(metadataRoot, profiles.Get("anima").ModelName);
File.WriteAllText(invalidModel, "incorrect model fixture");
await ThrowsType<InvalidDataException>(() => ModelMetadata.EnsureDefaultAsync(new LauncherConfig(), manifest, models, profiles, invalidModel, default), "unverified default model cannot receive trusted Anima metadata");
Check(!File.Exists(Path.ChangeExtension(invalidModel, ".metadata.json")), "invalid default model leaves no metadata sidecar");

using (var cancelledStop = new CancellationTokenSource())
{
    cancelledStop.Cancel();
    var cancelledState = Path.Combine(work, "cancelled-stop");
    var cancelledManager = new ServiceManager(cancelledState, _ => { });
    await ThrowsType<OperationCanceledException>(() => cancelledManager.StopOwnedAsync(ct: cancelledStop.Token), "cancelled stop request propagates even with no owned processes");
    Check(!Directory.Exists(cancelledState), "cancelled empty stop never writes ownership state");
}

count += ProcessRecoveryTests.Run(work);
count += await StagingRecoveryTests.Run(work);
count += await OfflineUpdateTests.Run(work, manifest);
var damagedState = Path.Combine(work, "damaged-process-state");
Directory.CreateDirectory(damagedState);
File.WriteAllText(Path.Combine(damagedState, "processes.json"), "{damaged");
var damagedLogs = new List<string>();
var recoveredManager = new ServiceManager(damagedState, damagedLogs.Add);
recoveredManager.RecoverOwned();
Check(!recoveredManager.IsOwnedRunning("WebUI") && !recoveredManager.IsOwnedRunning("ComfyUI") && !File.Exists(Path.Combine(damagedState, "processes.json")) && Directory.GetFiles(damagedState, "processes.json.corrupt-*").Length == 1, "damaged process record is backed up without acquiring any process ownership");
Check(damagedLogs.Count == 1, "damaged process record gives an actionable recovery log");
var invalidOwnerState = Path.Combine(work, "invalid-process-owner");
JsonFile.Write(Path.Combine(invalidOwnerState, "processes.json"), new[] { new OwnedProcess(Environment.ProcessId, 1, "wrong.exe", "WebUI") });
var invalidOwner = new ServiceManager(invalidOwnerState, _ => { });
invalidOwner.RecoverOwned();
Check(!invalidOwner.IsOwnedRunning("WebUI"), "PID match with wrong start time or executable never acquires ownership");

// An isolated loopback listener intentionally never replies; no user's services
// are touched and no HTTP installation or GPU work is needed for these checks.
var silentListener = new TcpListener(IPAddress.Loopback, 0);
silentListener.Start();
try
{
    var silentPort = ((IPEndPoint)silentListener.LocalEndpoint).Port;
    var silentUrl = $"http://127.0.0.1:{silentPort}/health";
    await ThrowsType<TimeoutException>(() => ServiceManager.Json(silentUrl, requestTimeout: TimeSpan.FromMilliseconds(120)), "HTTP deadline is reported as timeout, not user pause");
    using var userCancellation = new CancellationTokenSource(TimeSpan.FromMilliseconds(120));
    await ThrowsType<OperationCanceledException>(() => ServiceManager.Json(silentUrl, userCancellation.Token, TimeSpan.FromSeconds(5)), "HTTP user cancellation propagates without timeout reclassification");
    using var stoppedProbe = new CancellationTokenSource();
    stoppedProbe.Cancel();
    await ThrowsType<OperationCanceledException>(() => ServiceManager.PortOpen(silentPort, stoppedProbe.Token), "cancelled port probe stops immediately");
}
finally { silentListener.Stop(); }

var downloadTimeoutHandler = new FakeHandler { Callback = _ => Task.FromException<HttpResponseMessage>(new TaskCanceledException("simulated response timeout")) };
using (var timeoutDownload = new Downloads(handler: downloadTimeoutHandler))
    await ThrowsType<TimeoutException>(() => timeoutDownload.Fetch("timeout", "https://example.com/timeout", Path.Combine(work, "download-timeout.bin"), data.Length, hash, null, default), "exhausted download timeout is distinct from a user pause");
var expectedVersion = Assembly.GetEntryAssembly()!.GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion.Split('+')[0] ?? Assembly.GetEntryAssembly()!.GetName().Version!.ToString();
Check(downloadTimeoutHandler.UserAgents.All(agent => agent == "AnimaRandomStudio/" + expectedVersion), "download user agent follows the executable build version");

var cmd = Commands.Find("cmd.exe");
if (cmd is not null) await Throws(async () => { await Commands.Run(cmd, ["/c", "ping", "-n", "30", "127.0.0.1"], work, null, CancellationToken.None, timeout: TimeSpan.FromMilliseconds(500)); }, "command timeout kills hung process");

if (args.Contains("--live"))
{
    var comfy = args[Array.IndexOf(args, "--live") + 1];
    var python = Inventory.FindPython(comfy, "");
    var actual = await Inventory.Probe(comfy, python, Path.Combine(root, "launcher", "scripts", "probe_comfy.py"), default);
    var found = await Inventory.Scan(actual, models, false, default);
    JsonFile.Write(Path.Combine(work, "live-inventory.json"), found);
    Check(found.All(i => !i.Missing), "live imported ComfyUI model inventory complete");
    Check(found.Single(i => i.Model.Id == "qwen-text").FoundPath!.Contains("clip"), "live legacy encoder recognized");
    var config = new LauncherConfig { ComfyRoot = comfy, Python = python, AppRoot = root, DataDir = Path.Combine(work, "data"), WebPort = 18990, ComfyPort = args.Contains("--owned") ? 18888 : 8188 };
    var manager = new ServiceManager(work, Console.WriteLine);
    try
    {
    await manager.Start(config, manifest, default);
    Check(await ServiceManager.Json(config.WebUrl + "/api/status") is { } live && live.GetProperty("online").GetBoolean(), "real WebUI sees imported ComfyUI");
    if (args.Contains("--generate"))
    {
        var queue = (await ServiceManager.Json(config.ComfyUrl + "/queue"))!.Value;
        Check(queue.GetProperty("queue_running").GetArrayLength() == 0 && queue.GetProperty("queue_pending").GetArrayLength() == 0, "GPU queue idle before acceptance image");
        using var client = new HttpClient(new HttpClientHandler { UseProxy = false });
        using var response = await client.PostAsync(config.WebUrl + "/api/batches", new StringContent("{\"count\":1,\"width\":512,\"height\":512,\"steps\":4,\"extra_prompt\":\"1girl, portrait, gentle smile, simple background, safe\",\"hires\":{\"enabled\":false}}", System.Text.Encoding.UTF8, "application/json"));
        var text = await response.Content.ReadAsStringAsync();
        Check(response.IsSuccessStatusCode, "acceptance image submitted: " + text);
        var complete = false;
        for (var attempt = 0; attempt < 180; attempt++)
        {
            await Task.Delay(2000);
            var current = (await ServiceManager.Json(config.WebUrl + "/api/batches/current"))!.Value;
            var batch = current.GetProperty("batch");
            var state = batch.GetProperty("status").GetString();
            if (state == "completed") { JsonFile.Write(Path.Combine(work, "generation-result.json"), current); complete = true; break; }
            if (state is "failed" or "error") throw new Exception(current.ToString());
        }
        Check(complete, "real GPU generation completed");
    }
    }
    finally { var recovered = new ServiceManager(work, Console.WriteLine); recovered.RecoverOwned(); recovered.StopOwned(); }
    Check(!await ServiceManager.PortOpen(config.WebPort), "recovered owned WebUI stopped");
    Check(await ServiceManager.PortOpen(config.ComfyPort) == !args.Contains("--owned"), "ComfyUI ownership respected on shutdown");
}
Console.WriteLine($"{count} checks passed; artifacts: {work}");

static string WriteJson(string dir, string name, string content) { var path = Path.Combine(dir, name); File.WriteAllText(path, content); return path; }

sealed class FakeHandler : HttpMessageHandler
{
    public Func<HttpRequestMessage, Task<HttpResponseMessage>> Callback = null!;
    public List<(string Url, string? Auth)> Seen = [];
    public List<string> UserAgents = [];
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        Seen.Add((request.RequestUri!.ToString(), request.Headers.Authorization?.ToString()));
        UserAgents.Add(request.Headers.UserAgent.ToString());
        return Callback(request);
    }
}

sealed class PausingStream(byte[] bytes, CancellationTokenSource source) : MemoryStream(bytes)
{
    public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
    {
        if (Position >= 1000) source.Cancel();
        cancellationToken.ThrowIfCancellationRequested();
        return base.ReadAsync(buffer[..Math.Min(buffer.Length, 1000)], cancellationToken);
    }
}
