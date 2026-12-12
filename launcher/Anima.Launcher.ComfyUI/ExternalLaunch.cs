using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Domain;

namespace Anima.Launcher.ComfyUI;

/// <summary>Builds a reviewable argv without running Python, importing nodes, or touching the installation.</summary>
public static class ExternalLaunch
{
    private static readonly Lazy<HashSet<string>> KnownNodes = new(() =>
    {
        using var stream = typeof(ExternalLaunch).Assembly.GetManifestResourceStream("known-nodes.json")!;
        using var doc = JsonDocument.Parse(stream);
        var names = doc.RootElement.GetProperty("nodes").EnumerateArray()
            .Select(item => item.GetProperty("id").GetString()!).ToHashSet(StringComparer.OrdinalIgnoreCase);
        names.Add("ComfyUI-Atelier-Resources");
        names.Remove("ComfyUI-Manager");
        return names;
    });

    private static readonly string[] RequiredFlags = ["--listen", "--port", "--disable-auto-launch",
        "--disable-all-custom-nodes", "--input-directory", "--output-directory", "--user-directory", "--temp-directory", "--database-url"];

    // Reviewed scripts only register model folder names. Other pre-start hooks may install packages,
    // update repositories or perform other maintenance before the server can report its identity.
    private static readonly Dictionary<string, string> ReviewedHooks = new(StringComparer.OrdinalIgnoreCase)
    {
        ["rgthree-comfy"] = "63fc7cddb398657386c083f67d01195ea5ac8f6609b5c2f905c97aa518e34f6d",
        ["comfyui-easy-use"] = "a4acc2f664a25ba896ff264fb84d702a12e454d712ab8b4f3fbce2a983ae5124"
    };

    private static string Digest(string path)
    {
        using var stream = File.OpenRead(path);
        return Convert.ToHexStringLower(SHA256.HashData(stream));
    }

    private static bool HasStartupMaintenance(string root, string name, string entry)
    {
        // These actions run during the module import itself, even with Manager disabled.
        if (name.Equals("forbidden-vision", StringComparison.OrdinalIgnoreCase)) return true;
        if (name.Equals("rgthree-comfy", StringComparison.OrdinalIgnoreCase))
            return Directory.Exists(Path.Combine(root, "web", "extensions", "rgthree"))
                || Directory.Exists(Path.Combine(root, "web", "extensions", "rgthree-comfy"));
        if (name.Equals("prompt-assistant", StringComparison.OrdinalIgnoreCase))
            return File.ReadAllText(entry).Contains("inject_version_to_frontend", StringComparison.Ordinal);
        return false;
    }

    internal static void RequireOrdinaryPath(string path)
    {
        if (!Path.IsPathFullyQualified(path) || path.StartsWith(@"\\", StringComparison.Ordinal))
            throw new InvalidDataException("仅启动权限需要本地完整路径。");
        for (var current = path; current != null; current = Path.GetDirectoryName(current))
            if ((File.Exists(current) || Directory.Exists(current)) && File.GetAttributes(current).HasFlag(FileAttributes.ReparsePoint))
                throw new InvalidDataException("仅启动权限无法绑定到链接或重定向路径，请选择实际目录：" + current);
    }

    public static LaunchRequest Review(string root, string python, string runtimeRoot, int port,
        IReadOnlyList<string> options, IReadOnlySet<string>? supported, Func<IEnumerable<string>, string> format)
    {
        LaunchOnlyPolicy.ValidateOptions(options);
        if (supported is null || RequiredFlags.Any(flag => !supported.Contains(flag)))
            throw new InvalidDataException("无法确认此版本支持所需的隔离启动参数。请使用原启动器运行后只读连接。");
        if (port is < 1024 or > 65535) throw new InvalidDataException("请选择有效的本机端口。");
        RequireOrdinaryPath(root);
        RequireOrdinaryPath(python);
        RequireOrdinaryPath(runtimeRoot);
        root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(root));
        python = Path.GetFullPath(python);
        var main = Path.Combine(root, "main.py");
        if (!Path.GetFileName(python).Equals("python.exe", StringComparison.OrdinalIgnoreCase) || !File.Exists(python)
            || !File.Exists(main) || !File.Exists(Path.Combine(root, "folder_paths.py")))
            throw new InvalidDataException("未找到所选环境的 main.py、folder_paths.py 或 python.exe，请重新选择环境。");

        var key = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(root.ToUpperInvariant() + "\n" + port)))[..20];
        var runtime = Path.GetFullPath(Path.Combine(runtimeRoot, "launch-only", key));
        RequireOrdinaryPath(runtime);
        if (runtime.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("仅启动模式的运行目录必须位于现有 ComfyUI 之外。");
        var fingerprints = new List<string>();
        void Bind(string file)
        {
            RequireOrdinaryPath(file);
            fingerprints.Add(file + ":" + Digest(file));
        }
        Bind(main);
        Bind(python);
        Bind(Path.Combine(root, "folder_paths.py"));
        Bind(Path.Combine(root, "comfy", "cli_args.py"));
        var cfg = Path.Combine(Path.GetDirectoryName(python)!, "..", "pyvenv.cfg");
        if (File.Exists(cfg)) Bind(Path.GetFullPath(cfg));
        var extraPaths = Path.Combine(root, "extra_model_paths.yaml");
        if (File.Exists(extraPaths)) Bind(extraPaths);
        // ComfyUI's allowlist matches folder names in *all* custom node roots. Do not implicitly
        // authorize a namesake in a second tree that was never reviewed.
        var additionalNodeRoots = File.Exists(extraPaths) &&
            File.ReadAllText(extraPaths).Contains("custom_nodes", StringComparison.OrdinalIgnoreCase);
        List<string> args = ["-B", "-s", main, "--listen", "127.0.0.1", "--port", port.ToString(System.Globalization.CultureInfo.InvariantCulture),
            "--disable-auto-launch", "--disable-all-custom-nodes"];
        if (supported.Contains("--disable-assets")) args.Add("--disable-assets");
        if (supported.Contains("--previews-directory")) args.AddRange(["--previews-directory", Path.Combine(runtime, "previews")]);
        List<string> included = [], skipped = [], maintenance = [];
        IsolatedNodeCopy? lora = null;
        var nodes = Path.Combine(root, "custom_nodes");
        if (Directory.Exists(nodes))
        {
            RequireOrdinaryPath(nodes);
            foreach (var dir in Directory.EnumerateDirectories(nodes).Order(StringComparer.Ordinal))
            {
                var name = Path.GetFileName(dir);
                if (name is "__pycache__" || name.EndsWith(".disabled", StringComparison.OrdinalIgnoreCase)) continue;
                var entry = Path.Combine(dir, "__init__.py");
                var hook = Path.Combine(dir, "prestartup_script.py");
                if (additionalNodeRoots || !supported.Contains("--whitelist-custom-nodes") || !KnownNodes.Value.Contains(name)
                    || File.GetAttributes(dir).HasFlag(FileAttributes.ReparsePoint) || !File.Exists(entry)
                    || File.GetAttributes(entry).HasFlag(FileAttributes.ReparsePoint)
                    || File.Exists(Path.Combine(dir, "manager_server.py"))
                    || File.Exists(hook) && (!ReviewedHooks.TryGetValue(name, out var expected) ||
                        File.GetAttributes(hook).HasFlag(FileAttributes.ReparsePoint) || Digest(hook) != expected))
                { skipped.Add(name); continue; }
                if (HasStartupMaintenance(root, name, entry))
                { skipped.Add(name); maintenance.Add(name); continue; }
                if (name.Equals(IsolatedLora.NodeName, StringComparison.OrdinalIgnoreCase))
                {
                    skipped.Add(name);
                    if (!supported.Contains("--extra-model-paths-config")) continue;
                    lora = IsolatedLora.Review(dir);
                    if (Path.Exists(Path.Combine(nodes, lora.Alias)))
                        throw new InvalidDataException("已有同名 LoRA Manager 隔离节点，未加载。");
                    included.Add(lora.Alias);
                    fingerprints.Add(dir + ":" + lora.Digest);
                    args.AddRange(["--extra-model-paths-config", IsolatedLora.ConfigFile(runtime, lora)]);
                    continue;
                }
                Bind(entry);
                if (File.Exists(hook)) Bind(hook);
                included.Add(name);
            }
        }
        if (included.Count > 0)
        {
            args.Add("--whitelist-custom-nodes");
            args.AddRange(included);
        }
        foreach (var folder in new[] { "input", "output", "temp", "user" })
        {
            args.Add($"--{folder}-directory");
            args.Add(Path.Combine(runtime, folder));
        }
        args.Add("--database-url");
        args.Add("sqlite:///" + Path.Combine(runtime, "user", "comfyui.db").Replace('\\', '/'));
        args.AddRange(options);
        var identity = LaunchOnlyPolicy.Identity(root, python, args, fingerprints);
        var preview = "仅允许启动这个 ComfyUI，并在空闲时停止由本启动器启动的实例。已运行的外部实例只连接。\n"
            + "工坊不安装、修复或更新环境。禁用 Manager 和未核准的自定义节点，保留模型路径。现有 Python 和已加载节点仍可自行执行代码、写入配置、日志和缓存，请仅授权可信环境。\n"
            + (additionalNodeRoots ? "额外路径包含自定义节点目录，无法逐一核对同名插件，将仅加载内置节点。\n" : "")
            + (maintenance.Count == 0 ? "" : "以下节点启动时可能自动下载、改写或删除文件，本次跳过：" + string.Join("、", maintenance) + "\n")
            + (lora is null ? "" : "LoRA Manager 使用工坊独立副本，跳过原节点，不复制原设置、密钥或模型数据。\n")
            + "运行数据：" + runtime + "\n加载节点：" + (included.Count == 0 ? "仅内置节点" : string.Join("、", included))
            + (skipped.Count == 0 ? "" : "\n跳过节点：" + string.Join("、", skipped))
            + "\n启动命令：" + format(new[] { python }.Concat(args));
        return new(identity, root, python, [.. args], runtime, [.. skipped], preview) { LoraCopy = lora };
    }

    public static Dictionary<string, string> PrepareRuntime(LaunchRequest request)
    {
        var root = request.RuntimeDirectory;
        foreach (var sub in new[] { "input", "output", "temp", "user", "cache", "tmp", "previews" })
        {
            var path = Path.Combine(root, sub);
            RequireOrdinaryPath(path);
            Directory.CreateDirectory(path);
        }
        var environment = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
        {
            ["PYTHONDONTWRITEBYTECODE"] = "1", ["PYTHONNOUSERSITE"] = "1", ["PYTHONHOME"] = "", ["PYTHONPATH"] = "",
            ["PIP_NO_INDEX"] = "1", ["UV_OFFLINE"] = "1", ["HF_HUB_OFFLINE"] = "1", ["TRANSFORMERS_OFFLINE"] = "1",
            ["XDG_CACHE_HOME"] = Path.Combine(root, "cache"),
            ["TEMP"] = Path.Combine(root, "tmp"), ["TMP"] = Path.Combine(root, "tmp"), ["TMPDIR"] = Path.Combine(root, "tmp")
        };
        IsolatedLora.Prepare(request, environment);
        return environment;
    }
}
