using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;

internal static partial class Acceptance
{
    private static void Check(bool result, string label)
    {
        if (!result) throw new InvalidOperationException("FAIL " + label);
        Console.WriteLine("PASS " + label);
    }

    private static int Port()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        return ((IPEndPoint)listener.LocalEndpoint).Port;
    }

    private static async Task InitGit(string root, string git, CancellationToken ct)
    {
        if (Directory.Exists(Path.Combine(root, ".git"))) throw new IOException("Expected a fresh non-Git copy.");
        await Commands.Run(git, ["init", "-b", "baseline"], root, null, ct);
        await Commands.Run(git, ["config", "user.email", "fixture@example.invalid"], root, null, ct);
        await Commands.Run(git, ["config", "user.name", "Isolated acceptance"], root, null, ct);
        await Commands.Run(git, ["config", "core.autocrlf", "false"], root, null, ct);
    }

    private static async Task VerifyPython(LauncherConfig config, CancellationToken ct)
    {
        const string script = "import ast, pathlib, torch, aiohttp; ast.parse(pathlib.Path('main.py').read_text(encoding='utf-8')); print('verified',torch.__version__,aiohttp.__version__)";
        var output = await Commands.Run(config.Python, ["-B", "-s", "-c", script], config.ComfyRoot, null, ct,
            timeout: TimeSpan.FromMinutes(2));
        Check(output.Contains("verified"), "source syntax, torch and aiohttp imports " + output.Trim());
    }

    private static async Task Main(string[] args)
    {
        if (!OperatingSystem.IsWindows() || args.Length != 4 || args[2] is not ("standalone" or "aki"))
            throw new ArgumentException("Use Test-ExternalEnvironments.ps1 to create isolated copies first.");
        var repo = Path.GetFullPath(args[0]);
        var work = Path.TrimEndingDirectorySeparator(Path.GetFullPath(args[1]));
        var name = args[2];
        var phase = args[3];
        if (File.ReadAllText(Path.Combine(work, ".atelier-acceptance")).Trim() != work)
            throw new IOException("Missing isolated workspace receipt.");
        var copy = Path.Combine(work, name);
        var root = Inventory.NormalizeRoot(copy);
        var state = Path.Combine(work, "maintenance-" + name);
        var python = Inventory.FindPython(root, "");
        foreach (var path in new[] { root, python, state })
        {
            if (!path.StartsWith(work + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new IOException("Path outside the isolated copy.");
            ComfyUpdateCoordinator.CheckParents(Path.GetPathRoot(path)!, path);
        }
        Directory.CreateDirectory(state);
        var manifest = JsonFile.Read<RuntimeManifest>(Path.Combine(repo, "launcher", "manifests", "launcher-manifest.json"));
        using var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(45));
        var ct = deadline.Token;
        var git = Commands.Find("git.exe") ?? throw new FileNotFoundException("Git for Windows is required.");
        var config = new LauncherConfig
        {
            ComfyRoot = root, Python = python, AppRoot = repo, DataDir = Path.Combine(state, "data"),
            RuntimeRoot = Path.Combine(state, "runtime"), ExternalEnvironmentMode = "repair",
            ComfyPort = Port(), WebPort = Port(), ComfyArguments = ["--cpu"]
        };
        while (config.WebPort == config.ComfyPort) config.WebPort = Port();
        Check(File.Exists(python), $"{phase} {name} isolated interpreter {python}");
        await new ComfyUpdateCoordinator(state, git).EnsureStoppedAsync(config, ct);
        switch (phase)
        {
            case "import": await Import(config, state, manifest, ct); break;
            case "verify-isolated-nodes": await Import(config, state, manifest, ct, nodesOnly: true); break;
            case "repair": await Repair(config, state, manifest, ct); break;
            case "wheel": await RepairPython(config, state, ct); break;
            case "interrupt" or "recover" or "update": await Update(config, state, manifest, git, phase, ct); break;
            case "nodes": await NodeRecovery(config, state, manifest, git, ct); break;
            default: throw new ArgumentException("Unknown phase.");
        }
        Console.WriteLine($"PASS {phase} {name}");
    }
}
