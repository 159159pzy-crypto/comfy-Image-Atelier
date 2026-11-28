using System.Text.Json;

namespace Anima.Launcher.Core;

/// <summary>Read-only import readiness, usable before third-party packages are installed.</summary>
public sealed record SetupImportReview(bool NeedsRepair, string[] MissingCoreModules)
{
    public string[] PreparationIssues { get; init; } = [];
    public DeclaredDependencyIssue[] DependencyIssues { get; init; } = [];

    public static async Task<SetupImportReview> InspectAsync(LauncherConfig config, RuntimeManifest manifest, CancellationToken ct, string? stateDir = null)
    {
        // Report interpreter compatibility before any TOML, dependency or model-path probes.
        if (config.ReadOnlyConnection) throw new InvalidOperationException("只读接入请检查正在运行的服务；补齐插件前请在向导中选择允许补齐。");
        if (!config.HasIsolatedWorkbench) await WorkbenchDependencies.ValidateInterpreterAsync(config, ct);
        // Match the core imports verified after installation, without loading torch,
        // initializing a GPU, importing custom nodes, or requiring packaging/PyYAML.
        const string script = """
import importlib.util, json
print(json.dumps([name for name in ('aiohttp', 'yaml', 'torch') if importlib.util.find_spec(name) is None]))
""";
        ct.ThrowIfCancellationRequested();
        var output = await Commands.Run(config.Python, ["-B", "-c", script], config.ComfyRoot, null, ct,
            timeout: TimeSpan.FromSeconds(30));
        var missing = JsonSerializer.Deserialize<string[]>(output)
            ?? throw new InvalidDataException("无法读取导入环境的核心依赖状态。");
        if (config.HasIsolatedWorkbench)
        {
            foreach (var module in new[] { "aiohttp", "yaml", "torch" }.Except(missing))
            {
                try { await Commands.Run(config.Python, ["-B", "-c", "import " + module], config.ComfyRoot, null, ct,
                    timeout: TimeSpan.FromSeconds(45)); }
                catch (Exception error) when (error is CommandFailureException or TimeoutException)
                { throw new InvalidOperationException($"所选解释器无法加载 {module}。请先在原整合包修复该模块：{error.Message}", error); }
            }
        }
        var nodes = await Inventory.Nodes(config.ComfyRoot, manifest, null, ct);
        ct.ThrowIfCancellationRequested();
        var preparation = new List<string>();
        preparation.AddRange(nodes.Where(node => node.State == "缺失")
            .Select(node => "需要安装插件：" + node.Name + "（" + node.Path + "）"));
        var dependencyTarget = config.Clone();
        if (config.HasIsolatedWorkbench) dependencyTarget.AppRoot = "";
        var dependencies = await WorkbenchDependencies.InspectAsync(dependencyTarget, manifest, ct);
        preparation.AddRange(dependencies.Issues.Select(issue => "依赖" + (issue.State == "unknown" ? "尚未验证" : "需要补齐") + "：" + issue.Message + "（" + issue.Source + "）"));
        var runtimeRoot = InstallationPlanner.ResolveRuntimeRoot(config,
            stateDir ?? Path.Combine(Path.GetTempPath(), "AnimaLauncher", "import-review"));
        preparation.AddRange(await SesquiRuntimePreparation.FilesIssuesAsync(config, manifest, ct));
        if (manifest.Nodes.Any(node => node.Id == ForbiddenVisionCompatibility.NodeId))
        {
            var face = ForbiddenVisionCompatibility.ResolveDirectory(config.ComfyRoot);
            if (face is null) preparation.Add("Forbidden Vision 下载管理尚未准备。");
            else
            {
                if (!await ForbiddenVisionCompatibility.IsPatchedAsync(config, face, ct))
                    preparation.Add("Forbidden Vision 可应用下载管理补丁：" + face);
                if (!File.Exists(Path.Combine(config.ComfyRoot, "custom_nodes", "skip_download_model")))
                    preparation.Add("可选模型的受管理下载标记缺失。");
            }
        }
        if (!missing.Contains("torch") && manifest.Nodes.Any(node => node.Id is "nvidia-rtx-vsr-pro" or "DLSS5-Comfyui"))
        {
            try
            {
                // A module's presence cannot prove its CUDA/native libraries work.
                // Probe only when the declared installation actually uses this SDK.
                var probe = await NvidiaRuntimePreparation.ProbeAsync(config, runtimeRoot, ct);
                if (probe.Supported)
                {
                    foreach (var feature in new[] { ("nvidia-rtx-vsr-pro", "nvidia"), ("DLSS5-Comfyui", "dlss") })
                    {
                        if (!manifest.Nodes.Any(node => node.Id == feature.Item1)) continue;
                        var status = await NvidiaRuntimePreparation.ValidateStatusAsync(config, runtimeRoot, ct, [feature.Item2]);
                        if (!NvidiaRuntimePreparation.IsReadyFor(probe, status, [feature.Item2]))
                            preparation.Add("当前显卡的 NVIDIA " + feature.Item2 + " 运行库需要准备或重新验证。");
                    }
                }
            }
            catch (OperationCanceledException) { throw; }
            catch (Exception error) when (error is IOException or InvalidOperationException or UnauthorizedAccessException)
            { preparation.Add("NVIDIA 运行库检查未通过：" + error.Message); }
        }
        var needsRepair = missing.Length > 0 || nodes.Any(node => node.State == "缺失") || preparation.Count > 0;
        if (needsRepair)
        {
            // Check the same boundary as Installer before the user starts an install.
            // A complete external interpreter can still be connected without mutation.
            try { await ImportedPython.ValidateForWriteAsync(config, ct); }
            catch (InvalidOperationException ex)
            {
                throw new InvalidOperationException("此导入环境需要补齐节点、依赖或安装准备。请选择此环境内的独立 .venv、venv、便携 Python 或秋叶整合包的专用 Python，或先在原环境中手动补齐后重新检查。"
                    + string.Join("；", preparation) + ex.Message, ex);
            }
        }
        if (config.ExternalEnvironmentMode == "repair")
        {
            try
            {
                foreach (var item in await ImportedPipHealth.CaptureAsync(config, ct))
                    preparation.Add("原环境已有 Python 依赖问题，补齐后将按所选功能复核：" + item);
            }
            catch (CommandFailureException error)
            { preparation.Add("当前无法记录修复前的 pip check，安装时将按备份核对：" + error.Message); }
        }
        return new(needsRepair, missing) { PreparationIssues = preparation.ToArray(), DependencyIssues = dependencies.Issues };
    }
}
