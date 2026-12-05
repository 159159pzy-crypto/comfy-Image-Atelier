using System.Diagnostics;
using System.Runtime.InteropServices;

namespace Anima.Launcher.Core;

public static class ManagedCudaHardware
{
    public const int RequiredDriverApi = 13020;

    private sealed record Device(string Uuid, string Bus, string Name, Version Capability);

    public static bool UsesCuda132(RuntimeManifest runtime) => runtime.TorchWheels.Any(wheel => wheel.Id == "torch"
        && wheel.Executable.Contains("+cu132-", StringComparison.OrdinalIgnoreCase));

    public static async Task<PreflightIssue[]> CheckAsync(LauncherConfig config, RuntimeManifest runtime, CancellationToken ct)
    {
        if (!UsesCuda132(runtime)) return [];
        if (!OperatingSystem.IsWindows()) return [new("nvidia_driver", "CUDA 13.2 托管环境需要 Windows x64 NVIDIA 驱动。")];

        var selection = ComfyLaunchArguments.NvidiaDevices(config.ComfyArguments, Environment.GetEnvironmentVariable("CUDA_VISIBLE_DEVICES"));
        if (!selection.Enabled)
            return [new("nvidia_gpu", "当前启动参数关闭了 CUDA。请先选择 NVIDIA CUDA 设备。")];
        var version = DriverApiVersion();
        if (version < RequiredDriverApi)
            return [new("nvidia_driver", $"当前 NVIDIA 驱动{(version == 0 ? "无法读取 CUDA 版本" : $"报告支持 CUDA {version / 1000}.{version % 1000 / 10}")}。新建托管环境需要驱动支持 CUDA 13.2 或更高版本。")];

        var smi = Path.Combine(Environment.SystemDirectory, "nvidia-smi.exe");
        if (!File.Exists(smi)) smi = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "NVIDIA Corporation", "NVSMI", "nvidia-smi.exe");
        if (!File.Exists(smi)) return [new("nvidia_gpu", "找不到 NVIDIA 驱动的 nvidia-smi，无法核对选定 GPU。")];
        try
        {
            var inventory = await Commands.Run(smi, ["--query-gpu=uuid,pci.bus_id,name,compute_cap", "--format=csv,noheader"],
                Environment.SystemDirectory, null, ct, timeout: TimeSpan.FromSeconds(10));
            return EvaluateSelection(inventory, selection.Visibility, Environment.GetEnvironmentVariable("CUDA_DEVICE_ORDER"));
        }
        catch (Exception ex) when (ex is not OperationCanceledException)
        { return [new("nvidia_gpu", "无法核对 NVIDIA GPU 和 CUDA 计算能力。" + ex.Message)]; }
    }

    internal static PreflightIssue[] EvaluateSelection(string inventory, string? visibility, string? deviceOrder)
    {
        var devices = new List<Device>();
        foreach (var line in inventory.Split(['\r', '\n'], StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            var cols = line.Split(',', StringSplitOptions.TrimEntries);
            if (cols.Length != 4 || !Version.TryParse(cols[3], out var capability))
                return [new("nvidia_gpu", "NVIDIA 驱动未返回可核对的 GPU 计算能力。")];
            devices.Add(new(cols[0], cols[1], cols[2], capability));
        }
        if (devices.Count == 0 || visibility is "") return [new("nvidia_gpu", "没有对当前启动参数可见的 NVIDIA GPU。")];

        var first = visibility?.Split(',')[0].Trim();
        if (first?.StartsWith("GPU-", StringComparison.OrdinalIgnoreCase) == true)
        {
            var matches = devices.Where(gpu => gpu.Uuid.StartsWith(first, StringComparison.OrdinalIgnoreCase)).ToArray();
            return matches.Length == 1 ? CheckDevice(matches[0]) : [new("nvidia_gpu", "CUDA GPU UUID 不存在或不唯一。")];
        }
        var index = 0;
        if (first is not null && (!int.TryParse(first, out index) || index < 0 || index >= devices.Count))
            return [new("nvidia_gpu", "CUDA 设备编号不在当前 GPU 列表内。")];
        if (devices.Count == 1) return CheckDevice(devices[0]);
        if (deviceOrder == "PCI_BUS_ID")
            return CheckDevice(devices.OrderBy(gpu => gpu.Bus, StringComparer.OrdinalIgnoreCase).ElementAt(index));
        if (devices.All(gpu => Supports(gpu.Capability))) return [];
        if (devices.All(gpu => !Supports(gpu.Capability))) return CheckDevice(devices[0]);
        return [new("nvidia_gpu", "多张 NVIDIA GPU 的兼容性不同。请用 CUDA GPU UUID 指定设备，或设置 CUDA_DEVICE_ORDER=PCI_BUS_ID 后使用编号。")];
    }

    private static bool Supports(Version capability) => capability.Major switch
    {
        7 => capability.Minor >= 5,
        8 or 9 or 10 or 12 => true,
        _ => false,
    };

    private static PreflightIssue[] CheckDevice(Device gpu) => Supports(gpu.Capability) ? []
        : [new("nvidia_gpu", $"{gpu.Name}（计算能力 {gpu.Capability}）没有此 CUDA 13.2 Windows wheel 可用的 GPU 架构。")];

    public static async Task VerifyRuntimeAsync(LauncherConfig config, RuntimeManifest runtime, CancellationToken ct)
    {
        if (!UsesCuda132(runtime)) return;
        var selection = ComfyLaunchArguments.NvidiaDevices(config.ComfyArguments, Environment.GetEnvironmentVariable("CUDA_VISIBLE_DEVICES"));
        if (!selection.Enabled) throw new InvalidOperationException("当前启动参数关闭了 CUDA。");
        var env = new Dictionary<string, string> { ["PYTHONHOME"] = "", ["PYTHONPATH"] = "", ["PYTHONNOUSERSITE"] = "1" };
        if (selection.Visibility is not null) env["CUDA_VISIBLE_DEVICES"] = selection.Visibility;
        await Commands.Run(config.Python, ["-B", "-c", """
            import torch
            import torchaudio
            import torchvision
            assert torch.version.cuda == '13.2', torch.version.cuda
            boxes = torch.tensor([[0., 0., 4., 4.]], device='cuda')
            scores = torch.ones(1, device='cuda')
            assert torchvision.ops.nms(boxes, scores, 0.5).tolist() == [0]
            waveform = torchaudio.functional.resample(torch.ones((1, 16), device='cuda'), 16000, 8000)
            assert waveform.is_cuda and waveform.shape[-1] == 8
            print(torch.cuda.get_device_name(), torch.cuda.get_device_capability(), torch.__version__)
            """], config.ComfyRoot, null, ct, env, timeout: TimeSpan.FromMinutes(2));
    }

    internal static int DriverApiVersion()
    {
        if (!OperatingSystem.IsWindows()) return 0;
        try { return GetDriverVersion(out var version) == 0 ? version : 0; }
        catch (Exception ex) when (ex is DllNotFoundException or EntryPointNotFoundException or BadImageFormatException) { return 0; }
    }

    internal static string DriverIdentity()
    {
        if (!OperatingSystem.IsWindows()) return "";
        var driver = Path.Combine(Environment.SystemDirectory, "nvcuda.dll");
        var version = File.Exists(driver) ? FileVersionInfo.GetVersionInfo(driver).FileVersion : "";
        return $"{DriverApiVersion()}|{version}";
    }

    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("nvcuda.dll", EntryPoint = "cuDriverGetVersion")]
    private static extern int GetDriverVersion(out int version);
}
