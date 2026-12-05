using System.Collections.Immutable;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

public sealed record RuntimeArtifactHost(string PythonTag, string Generation, string Gpu, string VfxVersion, bool VcRuntime,
    bool? TorchCuda = null, string VfxArchiveSha256 = "");

/// <summary>Freezes conditional native downloads before installation, without importing custom nodes.</summary>
public static class RuntimeArtifactPlanning
{
    private const long GiB = 1024L * 1024 * 1024;
    public static string Identity => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(
        JsonSerializer.Serialize(new { Nvidia = NvidiaRuntimePreparation.Catalog(), Sesqui = SesquiRuntimePreparation.Weight }, JsonFile.Options))));
    public static string IdentityFor(IEnumerable<string> features) =>
        features.Contains(SetupFeatures.MossSesqui)
            ? Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(
                JsonSerializer.Serialize(new { Existing = Identity, Flux2 = SesquiRuntimePreparation.Flux2 }, JsonFile.Options))))
            : Identity;

    public static bool MatchesIdentity(InstallationPlan plan)
    {
        if (plan.RuntimeArtifactsIdentity.Length == 0 || plan.RuntimeArtifactsIdentity == IdentityFor(plan.Features)) return true;
        if (plan.ResourcePolicyVersion == 0 || plan.Features.Contains("nvidia")) return false;
        // The VFX wheel changed, but previously reviewed plans without VSR have the same artifacts.
        var previous = plan.Features.Contains(SetupFeatures.MossSesqui)
            ? "09461283A7538D4526AD047ED648066D369C3DAA9E68EFA38C70445C8F8BAC0E"
            : "63170BFA6E930FC2FAAA39F3612FA832032596EB9EC656591C6BC6CA2DD675F0";
        return plan.RuntimeArtifactsIdentity == previous;
    }

    public static void ValidateIdentity(InstallationPlan plan)
    {
        if (plan.Features.Contains("dlss") && plan.ResolvedRuntime is { } runtime && ManagedCudaHardware.UsesCuda132(runtime))
            throw new InstallationPlanChangedException(NvidiaRuntimePreparation.DlssProvenanceMessage);
        if (!MatchesIdentity(plan))
            throw new InstallationPlanChangedException("已确认计划的 NVIDIA/放大运行资源与当前安装包不同。已保留原安装现场与下载，请重新检查安装计划后继续。");
    }

    public static async Task<RuntimeArtifactHost> ProbeAsync(LauncherConfig config, RuntimeManifest runtime, bool fresh, CancellationToken ct)
    {
        var tag = "cp" + string.Join("", runtime.PythonVersion.Split('.').Take(2));
        var version = "";
        var vfxHash = "";
        var vc = false;
        bool? torchCuda = null;
        var torchGpu = "";
        var selection = NvidiaRuntimePreparation.DeviceSelection(config);
        if (File.Exists(config.Python))
        {
            const string code = """
import ctypes, importlib.metadata as m, json, sys, sysconfig
digest = ''
try:
    dist = m.distribution('nvidia-vfx')
    vfx = dist.version
    archive = json.loads(dist.read_text('direct_url.json') or '{}').get('archive_info', {})
    digest = (archive.get('hashes', {}).get('sha256') or archive.get('hash', '').removeprefix('sha256=')).lower()
except m.PackageNotFoundError: vfx = ''
vc = False
if sys.platform == 'win32':
    try:
        ctypes.WinDLL('vcruntime140.dll'); ctypes.WinDLL('msvcp140.dll'); vc = True
    except OSError: pass
cuda, gpu = None, ''
try:
    import torch
    cuda = torch.cuda.is_available()
    if cuda: gpu = torch.cuda.get_device_name(torch.cuda.current_device())
except Exception: pass
tag = f'cp{sys.version_info.major}{sys.version_info.minor}' + ('t' if sysconfig.get_config_var('Py_GIL_DISABLED') else '')
print(json.dumps(dict(pythonTag=tag, generation='', gpu=gpu, vfxVersion=vfx, vfxArchiveSha256=digest, vcRuntime=vc, torchCuda=cuda)))
""";
            var output = await Commands.Run(config.Python, ["-B", "-c", code], config.ComfyRoot, null, ct,
                NvidiaRuntimePreparation.ProbeEnvironment(selection), timeout: TimeSpan.FromSeconds(30));
            var python = JsonSerializer.Deserialize<RuntimeArtifactHost>(output.Trim().Split('\n').Last(), JsonFile.Options)
                ?? throw new InvalidDataException("无法读取运行库所需的 Python ABI。");
            tag = python.PythonTag; version = python.VfxVersion; vfxHash = python.VfxArchiveSha256; vc = python.VcRuntime;
            torchCuda = python.TorchCuda; torchGpu = python.Gpu;
        }
        else if (!fresh) throw new FileNotFoundException("导入环境的 Python 不存在。", config.Python);
        else if (OperatingSystem.IsWindows())
        {
            vc = NativeLibrary.TryLoad("vcruntime140.dll", out var first);
            if (vc) NativeLibrary.Free(first);
            var cpp = NativeLibrary.TryLoad("msvcp140.dll", out var second);
            if (cpp) NativeLibrary.Free(second);
            vc &= cpp;
        }
        string gpu = "", generation = "";
        // A resumed fresh install will still install its pinned CUDA torch. An
        // imported CPU-only interpreter, however, must retain that choice.
        if (fresh && torchCuda == false) torchCuda = null;
        if (selection.Enabled && OperatingSystem.IsWindows() && Environment.Is64BitOperatingSystem)
        {
            // NVML's row order does not identify an explicitly selected CUDA ordinal.
            var smi = torchCuda.HasValue || selection.Visibility is not null ? null : Commands.Find("nvidia-smi.exe");
            gpu = torchGpu;
            if (smi is not null)
            {
                try
                {
                    var names = await Commands.Run(smi, ["--query-gpu=name", "--format=csv,noheader"], Environment.CurrentDirectory, null, ct, timeout: TimeSpan.FromSeconds(20));
                    var observed = names.Split('\n', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries);
                    if (observed.Length == 1) gpu = observed[0];
                }
                catch (OperationCanceledException) { throw; }
                catch (InvalidOperationException) { /* No usable NVIDIA device; base generation remains available. */ }
            }
            var match = Regex.Match(gpu, @"\bRTX\s*([345])\d{2,3}\b", RegexOptions.IgnoreCase);
            if (match.Success) generation = "rtx" + match.Groups[1].Value + "0";
        }
        return new(tag, generation, gpu, version, vc, torchCuda, vfxHash);
    }

    public static async Task<InstallationPlan> PrepareAsync(InstallationPlan plan, RuntimeManifest runtime, CancellationToken ct,
        Func<LauncherConfig, RuntimeManifest, bool, CancellationToken, Task<RuntimeArtifactHost>>? probe = null)
    {
        // Do not expand a deserialized legacy plan's frozen download scope.
        if (plan.RuntimeArtifactsIdentity.Length == 0) return plan;
        ValidateIdentity(plan);
        if (plan.RuntimeArtifactsPrepared) return plan;
        if (plan.ResourcePolicyVersion > 0) runtime = SetupFeatures.SelectRuntime(runtime, plan.Features);
        var config = plan.CreateConfig();
        var artifacts = new List<Artifact>();
        long environmentReserve = 0, cacheReserve = 0;
        RuntimeArtifactHost? host = null;
        foreach (var weight in await SesquiRuntimePreparation.MissingAsync(config, runtime, ct))
        {
            artifacts.Add(weight);
            environmentReserve += weight.Size;
            cacheReserve += weight.Size;
        }
        if (runtime.Nodes.Any(node => node.Id is "nvidia-rtx-vsr-pro" or "DLSS5-Comfyui"))
        {
            host = await (probe ?? ProbeAsync)(config, runtime, plan.Fresh, ct);
            if (host.Generation.Length > 0)
            {
                var catalog = NvidiaRuntimePreparation.Catalog();
                var needsVsr = runtime.Nodes.Any(node => node.Id == "nvidia-rtx-vsr-pro");
                var needsDlss = runtime.Nodes.Any(node => node.Id == "DLSS5-Comfyui");
                var wheel = NvidiaRuntimePreparation.WheelFor(host.PythonTag);
                // Unsupported optional features remain selectable with a runtime issue;
                // they do not prevent preparing the independent base environment.
                if (needsVsr && wheel is not null && (host.VfxVersion != wheel.Version || host.VfxArchiveSha256 != wheel.Sha256))
                {
                    artifacts.Add(wheel);
                    // The official wheel contains compressed SDK models; reserve the
                    // expanded package and pip's separate extraction space.
                    environmentReserve += 2 * GiB;
                    cacheReserve += 2 * GiB;
                }
                if (!host.VcRuntime) artifacts.Add(catalog.VcRuntime);
                if (needsDlss)
                {
                    var node = NvidiaRuntimePreparation.ResolveDlssDirectory(config.ComfyRoot);
                    var variant = catalog.DlssRuntimes.Single(item => item.Generation == host.Generation);
                    var hostReady = node is not null && await Downloads.Verify(Path.Combine(node, "vendor", catalog.DlssHost.FileName), catalog.DlssHost.Size, catalog.DlssHost.Sha256, ct);
                    var dllReady = node is not null && await Downloads.Verify(Path.Combine(node, "vendor", variant.Generation, variant.Dll.FileName), variant.Dll.Size, variant.Dll.Sha256, ct);
                    if (!hostReady || host.Generation == "rtx40" && !dllReady) artifacts.Add(catalog.DlssArchive);
                    if (!hostReady) environmentReserve += catalog.DlssHost.Size;
                    if (!dllReady)
                    {
                        environmentReserve += variant.Dll.Size;
                        cacheReserve += variant.Dll.Size;
                        if (host.Generation != "rtx40")
                        {
                            artifacts.Add(variant.Archive);
                            var sevenZip = Path.Combine(plan.RuntimeRoot, "tools", "7zip-26.05");
                            if (!await HashMatches(Path.Combine(sevenZip, "7z.exe"), catalog.SevenZipExeSha256, ct)
                                || !await HashMatches(Path.Combine(sevenZip, "7z.dll"), catalog.SevenZipDllSha256, ct))
                            {
                                artifacts.Add(catalog.SevenZipBootstrap); artifacts.Add(catalog.SevenZipArchive);
                                cacheReserve += 8 * 1024 * 1024;
                            }
                        }
                    }
                }
            }
        }
        var frozen = artifacts.DistinctBy(item => item.Sha256).ToArray();
        var downloads = plan.Downloads.ToBuilder();
        foreach (var artifact in frozen)
        {
            var destination = ArtifactCache.PathFor(plan.RuntimeRoot, artifact);
            if (downloads.Any(item => item.Destination.Equals(destination, StringComparison.OrdinalIgnoreCase))) continue;
            downloads.Add(new(destination, artifact.Size, artifact.Sha256, false)
            {
                LegacyDestinations = ArtifactCache.LegacyPaths(plan.RuntimeRoot, artifact), RepairableStaging = true,
                RequiresReplacement = File.Exists(destination) && !await Downloads.Verify(destination, artifact.Size, artifact.Sha256, ct)
            });
        }
        var prepared = plan with
        {
            RuntimeArtifactsPrepared = true, FrozenRuntimeArtifacts = frozen, RuntimeArtifactHost = host,
            RuntimeArtifactEnvironmentReserve = environmentReserve, RuntimeArtifactCacheReserve = cacheReserve,
            EnvironmentReserveBytes = plan.EnvironmentReserveBytes + environmentReserve,
            RuntimeReserveBytes = plan.RuntimeReserveBytes + cacheReserve, Downloads = downloads.ToImmutable()
        };
        return await InstallationPlanner.RefreshSpaceEstimateAsync(prepared, ct);
    }

    public static async Task ValidateHostAsync(InstallationPlan plan, RuntimeManifest runtime, CancellationToken ct)
    {
        ValidateIdentity(plan);
        if (plan.RuntimeArtifactHost is not { } frozen) return;
        var current = await ProbeAsync(plan.CreateConfig(), runtime, plan.Fresh, ct);
        if (current.PythonTag != frozen.PythonTag || current.Generation != frozen.Generation || current.Gpu != frozen.Gpu)
            throw new InstallationPlanChangedException("检查后 Python ABI 或 NVIDIA 显卡发生变化。已保留安装现场，请重新检查下载计划。");
    }

    private static async Task<bool> HashMatches(string path, string sha256, CancellationToken ct)
    {
        if (!File.Exists(path)) return false;
        await using var stream = File.OpenRead(path);
        return Convert.ToHexString(await SHA256.HashDataAsync(stream, ct)).Equals(sha256, StringComparison.OrdinalIgnoreCase);
    }
}
