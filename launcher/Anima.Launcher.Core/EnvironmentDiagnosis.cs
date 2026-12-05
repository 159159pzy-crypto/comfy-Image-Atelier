using System.Runtime.InteropServices;
using System.Text.Json;

namespace Anima.Launcher.Core;

public enum DiagnosticStatus { Normal, Warning, Repairable, Manual, Unsupported, Unverified }

public sealed record EnvironmentFinding(string Code, string Area, DiagnosticStatus Status, string Evidence, string NextStep,
    bool BlocksBase = false, bool CanRepair = false);

public sealed record EnvironmentDiagnosisReport(string Version, string Root, string Mode, IReadOnlyList<EnvironmentFinding> Findings)
{
    public string ToShareableText()
    {
        static string Label(DiagnosticStatus status) => status switch
        {
            DiagnosticStatus.Normal => "正常", DiagnosticStatus.Warning => "警告", DiagnosticStatus.Repairable => "可修复",
            DiagnosticStatus.Manual => "需人工处理", DiagnosticStatus.Unsupported => "不支持", _ => "未验证"
        };
        return DiagnosticRedaction.Text(string.Join("\n", new[] { "Comfy Image Atelier " + Version, Mode + " · " + Root, "" }
            .Concat(Findings.Select(item => $"[{item.Code}] {item.Area} · {Label(item.Status)}"
                + (item.BlocksBase ? " · 影响基础功能" : "") + "\n" + item.Evidence
                + (item.NextStep.Length == 0 ? "" : "\n" + item.NextStep)))));
    }
}

public static class EnvironmentDiagnosis
{
    public static async Task<EnvironmentDiagnosisReport> CheckAsync(LauncherConfig configuration, RuntimeManifest runtime,
        string stateDir, CancellationToken ct, string? downloadWarning = null, string? lastFailure = null)
    {
        var config = configuration.Clone();
        var mode = config.ExternalEnvironmentMode switch { "readOnly" => "外部只读接入", "repair" => "外部环境补齐", _ => config.ManagedComfy ? "受管环境" : "现有安装" };
        var findings = new List<EnvironmentFinding>();
        void Add(string code, string area, DiagnosticStatus status, string evidence, string next = "", bool blocksBase = false)
            => findings.Add(new(code, area, status, evidence, next, blocksBase));
        async Task Check(string code, string area, Func<Task> check, string next, bool blocksBase = false)
        {
            ct.ThrowIfCancellationRequested();
            try { await check(); }
            catch (Exception error) when (error is IOException or InvalidOperationException or InvalidDataException or UnauthorizedAccessException
                or TimeoutException or ArgumentException or JsonException or System.ComponentModel.Win32Exception)
            { Add(code, area, DiagnosticStatus.Manual, error.Message, next, blocksBase); }
        }

        Add("SYS_HOST", "系统", DiagnosticStatus.Normal, RuntimeInformation.OSDescription + " · " + RuntimeInformation.OSArchitecture);
        if (lastFailure is { Length: > 0 })
            Add("LAST_OPERATION", "本次操作", DiagnosticStatus.Warning, lastFailure, "可在日志页查看本次操作详情。");
        if (downloadWarning is { Length: > 0 })
            Add("DOWNLOAD_CHECKPOINT", "下载任务", DiagnosticStatus.Warning, downloadWarning, "在下载页检查任务记录。");

        await Check("CONFIG_INVALID", "启动配置", () =>
        {
            config.Validate();
            Add("CONFIG_OK", "启动配置", DiagnosticStatus.Normal, $"ComfyUI 端口 {config.ComfyPort} · 工作台端口 {config.WebPort} · 网络模式 {config.NetworkMode}");
            return Task.CompletedTask;
        }, "检查设置中的启动参数、网络模式和端口。", true);

        if (string.IsNullOrWhiteSpace(config.ComfyRoot))
        {
            Add("ENV_UNSELECTED", "环境目录", DiagnosticStatus.Unverified, "尚未选择 ComfyUI 目录。", "使用安装向导选择安装或导入位置。");
            return new(runtime.Version, "尚未选择环境", mode, findings);
        }

        await Check("ENV_PATH", "环境目录", () =>
        {
            if (!Inventory.IsComfyDirectory(config.ComfyRoot)) throw new DirectoryNotFoundException("所选位置没有完整的 ComfyUI 入口：" + config.ComfyRoot);
            var drive = new DriveInfo(Path.GetPathRoot(Path.GetFullPath(config.ComfyRoot))!);
            Add("ENV_FOUND", "环境目录", DiagnosticStatus.Normal, $"{config.ComfyRoot}\n所在磁盘剩余 {drive.AvailableFreeSpace / 1073741824d:N1} GiB");
            return Task.CompletedTask;
        }, "确认目录和盘符，或在安装向导重新导入。", true);

        await Check("COMFY_IDENTITY", "ComfyUI 服务", async () =>
        {
            var service = await ServiceManager.InspectComfyReuseAsync(config, ct);
            if (service is null)
            {
                Add("COMFY_STOPPED", "ComfyUI 服务", DiagnosticStatus.Unverified, "所选端口当前未提供可验证的服务。", "启动对应环境后可复查注册节点和设备。");
                return;
            }
            if (!service.RootMatches || !service.Matches) throw new InvalidOperationException(service.Detail);
            var stats = await ServiceManager.Json(config.ComfyUrl + "/system_stats", ct, TimeSpan.FromSeconds(8));
            var nodes = await ServiceManager.Json(config.ComfyUrl + "/object_info", ct, TimeSpan.FromSeconds(12));
            if (await ServiceManager.InspectComfyReuseAsync(config, ct) is not { RootMatches: true, Matches: true })
                throw new IOException("检查期间服务身份已变化，请重新诊断。");
            Add("COMFY_LIVE", "ComfyUI 服务", DiagnosticStatus.Normal, "已核对目录与服务身份。");
            if (stats is { ValueKind: JsonValueKind.Object } system && system.TryGetProperty("system", out var description)
                && description.ValueKind == JsonValueKind.Object)
            {
                string Value(string key) => description.TryGetProperty(key, out var result) && result.ValueKind == JsonValueKind.String
                    ? result.GetString() ?? "未报告" : "未报告";
                var devices = system.TryGetProperty("devices", out var list) && list.ValueKind == JsonValueKind.Array
                    ? list.EnumerateArray().Where(device => device.ValueKind == JsonValueKind.Object)
                        .Select(device => device.TryGetProperty("name", out var name) ? name.ToString() : "未命名设备").ToArray() : [];
                Add("COMFY_RUNTIME", "计算后端", devices.Length > 0 ? DiagnosticStatus.Normal : DiagnosticStatus.Unverified,
                    $"ComfyUI {Value("comfyui_version")} · Python {Value("python_version")} · Torch {Value("pytorch_version")}\n"
                    + ExternalWorkbench.Backend(system) + (devices.Length > 0 ? " · " + string.Join("、", devices) : ""), "此项来自服务报告。实际生成需另行验证。");
            }
            if (nodes is not { ValueKind: JsonValueKind.Object } classes)
                Add("NODES_UNVERIFIED", "注册节点", DiagnosticStatus.Unverified, "服务未返回节点注册清单。");
            else
            {
                var missing = RuntimeCapabilities.StartupClasses(runtime).Where(name => !classes.TryGetProperty(name, out _)).ToArray();
                Add(missing.Length == 0 ? "NODES_BASE_OK" : "NODES_BASE_MISSING", "注册节点",
                    missing.Length == 0 ? DiagnosticStatus.Normal : DiagnosticStatus.Manual,
                    missing.Length == 0 ? "已核对基础节点类。" : "缺少 " + string.Join("、", missing),
                    missing.Length == 0 ? "" : "检查本次 ComfyUI 节点加载日志。", missing.Length > 0);
            }
        }, "检查服务目录、端口及启动日志。", true);

        if (!config.ReadOnlyConnection)
        {
            await Check("PYTHON_INVALID", "Python", async () =>
            {
                if (!Path.IsPathFullyQualified(config.Python) || !File.Exists(config.Python))
                    throw new FileNotFoundException("找不到选定的解释器：" + config.Python);
                var result = await InspectPythonAsync(config, ct);
                var evidence = PythonEvidence(result);
                var failures = result.GetProperty("imports").EnumerateObject().Where(item => item.Value.ValueKind == JsonValueKind.String)
                    .Select(item => item.Name + " · " + item.Value.GetString()).ToArray();
                Add(failures.Length > 0 ? "PYTHON_IMPORT" : "PYTHON_OK", "Python",
                    failures.Length > 0 ? DiagnosticStatus.Manual : DiagnosticStatus.Normal,
                    evidence + (failures.Length > 0 ? "\n" + string.Join("\n", failures) : "\naiohttp、yaml、torch 已实际导入。"),
                    failures.Length > 0 ? "检查解释器及软件包所在环境，再使用针对性依赖修复。" : "", failures.Length > 0);
            }, "重新选择该环境的解释器。", true);
        }

        if (config.ManagedComfy && File.Exists(config.Python))
        {
            await Check("OPTIONAL_ACCELERATION", "可选加速", async () =>
            {
                if (RuntimeDependencies.InstalledPackages(config.Python).GetValueOrDefault("torch")?.EndsWith("+cu132", StringComparison.OrdinalIgnoreCase) != true) return;
                foreach (var item in await RuntimeDependencies.ProbeOptionalAccelerationAsync(config, ct))
                {
                    var (status, evidence) = item.Status switch
                    {
                        "verified" => (DiagnosticStatus.Normal, "已执行 CUDA 注意力算子 " + item.Evidence + "。"),
                        "registered" => (DiagnosticStatus.Unverified, $"检测到 {item.Evidence} 个原生算子注册，尚需执行 GPU 算子。"),
                        "missing" => (DiagnosticStatus.Unverified, "当前环境未安装此可选加速包。"),
                        "mismatch" => (DiagnosticStatus.Warning, "此托管基线已验证的版本为 " + item.Evidence + "。"),
                        "disabled" => (DiagnosticStatus.Unverified, "当前启动参数禁用了此组件。"),
                        "unsupported" => (DiagnosticStatus.Unsupported, "当前设备无法执行 CUDA 探测。"),
                        "failed" => (DiagnosticStatus.Warning, item.Evidence),
                        _ => (DiagnosticStatus.Unverified, "未取得原生算子证据。"),
                    };
                    Add(item.Name.ToUpperInvariant(), "可选加速", status, string.Join(" · ", new[] { item.Name, item.Version, evidence }.Where(value => value.Length > 0)));
                }
            }, "检查可选组件和当前 CUDA 设备。");
        }

        await Check("WEBUI_UNAVAILABLE", "工作台", async () =>
        {
            var health = await ServiceManager.Json(config.WebUrl + "/api/launcher-health", ct, TimeSpan.FromSeconds(8));
            if (ServiceManager.IsWorkbenchHealth(health) && ServiceManager.IsOurWebUi(health, config))
                Add("WEBUI_OK", "工作台", DiagnosticStatus.Normal, "所选工作台的健康接口已响应。", "可使用工作台的实际生成流程复查模型与功能。");
            else if (await ServiceManager.PortOpen(config.WebPort, ct))
                Add("WEBUI_PORT_CONFLICT", "工作台", DiagnosticStatus.Manual, "端口已占用，无法确认工作台身份。", "在设置中检查工作台端口。", true);
            else Add("WEBUI_STOPPED", "工作台", DiagnosticStatus.Unverified, "工作台尚未提供健康接口。");
        }, "检查工作台是否启动及其日志。", true);

        var installState = Path.Combine(stateDir, "install-state.json");
        await Check("INSTALL_CHECKPOINT", "安装记录", () =>
        {
            if (File.Exists(installState))
            {
                var stage = JsonFile.Read<InstallJournal>(installState);
                if (LauncherUpdateStore.SamePath(config.ComfyRoot, stage.Root) && stage.Status is "running" or "interrupted")
                    Add("INSTALL_INTERRUPTED", "安装记录", DiagnosticStatus.Warning, "上次安装未完成的步骤：" + stage.Stage,
                        "在安装向导或下载页重新核对并继续原计划。");
            }
            return Task.CompletedTask;
        }, "查看安装日志并重新检查原计划。");
        return new(runtime.Version, config.ComfyRoot, mode, findings);
    }

    private static async Task<JsonElement> InspectPythonAsync(LauncherConfig config, CancellationToken ct)
    {
        const string script = """
import importlib, importlib.util, json, os, struct, sys, sysconfig
result = dict(executable=os.path.realpath(sys.executable), base=os.path.realpath(sys.base_prefix),
              version=sys.version.split()[0], bits=struct.calcsize('P') * 8,
              abi=sysconfig.get_config_var('SOABI') or sys.implementation.cache_tag,
              install=sysconfig.get_path('purelib'), pip=bool(importlib.util.find_spec('pip')), imports={})
for name in ('aiohttp', 'yaml', 'torch'):
    try:
        importlib.import_module(name)
        result['imports'][name] = None
    except Exception as exc:
        result['imports'][name] = f'{type(exc).__name__}: {exc}'
print(sys.argv[1] + json.dumps(result, ensure_ascii=True))
""";
        var marker = "ATELIER_PYTHON_" + Guid.NewGuid().ToString("N") + ":";
        var output = await Commands.Run(config.Python, ["-I", "-B", "-c", script, marker], Path.GetDirectoryName(config.Python)!,
            null, ct, timeout: TimeSpan.FromSeconds(60));
        var lines = output.Split('\n').Where(line => line.StartsWith(marker, StringComparison.Ordinal)).ToArray();
        if (lines.Length != 1) throw new InvalidDataException("没有收到完整的解释器诊断结果。");
        using var json = JsonDocument.Parse(lines[0][marker.Length..]);
        return json.RootElement.Clone();
    }

    private static string PythonEvidence(JsonElement result) => $"{result.GetProperty("executable")}\n"
        + $"{result.GetProperty("version")} · {result.GetProperty("bits")} 位 · ABI {result.GetProperty("abi")}\n"
        + $"基础解释器目录 {result.GetProperty("base")}\n依赖目录 {result.GetProperty("install")}\n"
        + (result.GetProperty("pip").GetBoolean() ? "已发现 pip。" : "未发现 pip。");
}
