using Anima.Launcher.Core;

internal static partial class Acceptance
{
    // All Git objects are local. No upstream is contacted. Only the sacrificial copy is changed.
    private static async Task NodeRecovery(LauncherConfig config, string state, RuntimeManifest runtime, string git, CancellationToken ct)
    {
        var node = Path.Combine(config.ComfyRoot, "custom_nodes", "AtelierAcceptanceFixture");
        var fixture = Directory.CreateDirectory(Path.Combine(state, "node-source")).FullName;
        if (Directory.Exists(node)) throw new IOException("Node acceptance requires a new copy.");
        async Task<string> Git(string root, params string[] args) => (await Commands.Run(git, args, root, null, ct)).Trim();
        await InitGit(fixture, git, ct);
        var entry = Path.Combine(fixture, "__init__.py");
        File.WriteAllText(entry, "NODE_CLASS_MAPPINGS = {}\n");
        await Git(fixture, "add", "__init__.py");
        await Git(fixture, "commit", "-m", "Offline node baseline");
        var before = await Git(fixture, "rev-parse", "HEAD");
        File.WriteAllText(entry, "raise RuntimeError('atelier acceptance import failure')\n");
        await Git(fixture, "commit", "-am", "Inject a failing node");
        var target = await Git(fixture, "rev-parse", "HEAD");
        await Git(config.ComfyRoot, "clone", "--no-hardlinks", fixture, node);
        await Git(node, "checkout", "--detach", before);
        await Git(node, "remote", "set-url", "origin", "https://github.com/fixture/atelier-acceptance.git");
        var updater = new NodeUpdateCoordinator(state, git, Console.WriteLine,
            (repository, _) => Task.FromResult(new NodeRelease(repository.Id, repository.Url, "main", target)),
            async (item, token) => { await Commands.Run(git, ["fetch", fixture, item.TargetSha], item.Directory, null, token); },
            (_, snapshot, files, map, _) => Task.FromResult(snapshot with
            {
                Resolved = true, NodeRequirementsIdentity = ComfyDependencyResolver.NodeRequirementsIdentity(files, runtime.Sam2Commit, map)
            }));
        var plan = await updater.CheckAsync(config, runtime, ct);
        Check(plan.CanApply && plan.Entries.Single(item => item.CanUpdate).Directory == node, "isolated node plan: " + plan.Note);
        var user = Path.Combine(config.ComfyRoot, "user", "acceptance.json");
        var marker = Path.Combine(Path.GetDirectoryName(config.Python)!, "acceptance-probe.txt");
        File.WriteAllText(user, "{}");
        var changed = false;
        try
        {
            await updater.ApplyAsync(config, plan, (_, _, _) => Task.CompletedTask, async (cfg, token) =>
            {
                Check(await Git(node, "rev-parse", "HEAD") == target, "checked out failing node");
                File.WriteAllText(user, "changed");
                File.WriteAllText(marker, "temporary test state");
                changed = true;
                await Commands.Run(cfg.Python, ["-I", "-B", Path.Combine(node, "__init__.py")], node, null, token);
            }, ct);
            throw new Exception("The injected broken node unexpectedly succeeded.");
        }
        catch (IOException error) when (changed && error.InnerException is CommandFailureException &&
            error.InnerException.Message.Contains("atelier acceptance import failure", StringComparison.Ordinal)) { }
        Check(updater.Previous(config)?.Status == "rolled-back" && !File.Exists(marker) && File.ReadAllText(user) == "{}"
            && await Git(node, "rev-parse", "HEAD") == before && await Git(config.ComfyRoot, "rev-parse", "HEAD") == plan.CoreCommit,
            "failed node update restored Python, user settings and original commits");
        await Commands.Run(config.Python, ["-I", "-B", Path.Combine(node, "__init__.py")], node, null, ct);
        await VerifyPython(config, ct);
    }
}
