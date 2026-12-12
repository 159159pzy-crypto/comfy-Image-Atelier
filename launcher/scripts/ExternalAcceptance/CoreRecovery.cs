using Anima.Launcher.Core;

internal static partial class Acceptance
{
    private static async Task Update(LauncherConfig config, string state, RuntimeManifest runtime, string git, string phase, CancellationToken ct)
    {
        var root = config.ComfyRoot;
        async Task<string> Git(params string[] args) => (await Commands.Run(git, args, root, null, ct)).Trim();
        if (phase == "interrupt")
        {
            await InitGit(root, git, ct);
            await Git("add", "main.py", "folder_paths.py", "comfy/cli_args.py", "requirements.txt", "manager_requirements.txt");
            await Git("commit", "-m", "Explicit isolated source baseline");
            await Git("checkout", "-b", "fixture");
            File.AppendAllText(Path.Combine(root, "main.py"), "\n# Offline acceptance update marker\n");
            await Git("commit", "-am", "Offline acceptance update marker only");
            await Git("checkout", "baseline");
        }
        var previous = await Git("rev-parse", "baseline");
        var target = await Git("rev-parse", "fixture");
        var release = new ComfyRelease("v0.0.0", target, null, "https://github.com/Comfy-Org/ComfyUI/releases/tag/v0.0.0");
        var snapshot = new ComfyDependencySnapshot(target, File.ReadAllText(Path.Combine(root, "requirements.txt")),
            File.ReadAllText(Path.Combine(root, "manager_requirements.txt")), []) { Resolved = true };
        var updater = new ComfyUpdateCoordinator(state, git, Console.WriteLine, async (r, commit, token) =>
        {
            await Commands.Run(git, ["fetch", r, commit], r, null, token);
        });
        if (phase == "interrupt")
        {
            Check(await Git("rev-parse", "HEAD") == previous, "before interrupted update " + previous);
            await updater.UpdateAsync(config, release, runtime, snapshot, async (_, _, _) =>
            {
                Check(await Git("rev-parse", "HEAD") == target, "interruption after checkout " + target);
                Console.Out.Flush();
                Environment.Exit(61);
            }, VerifyPython, ct, validateRecovery: VerifyPython);
            throw new Exception("Expected a process interruption");
        }
        if (phase == "recover")
            Check(updater.Previous(config) is { Status: "updating", Phase: "dependencies" }, "reloaded interrupted transaction");
        else
        {
            var completed = await updater.UpdateAsync(config, release, runtime, snapshot, (_, _, _) => Task.CompletedTask,
                VerifyPython, ct, validateRecovery: VerifyPython);
            Check(completed.Status == "complete" && await Git("rev-parse", "HEAD") == target, "local update " + target);
        }
        await updater.RollbackAsync(config, ct, VerifyPython);
        Check(await Git("rev-parse", "HEAD") == previous && updater.Previous(config) is { Status: "rolled-back", CoreVerified: true },
            phase == "recover" ? "recovered after process death " + previous : "manual rollback " + previous);
    }
}
