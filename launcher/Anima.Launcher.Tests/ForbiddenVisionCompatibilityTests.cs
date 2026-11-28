using System.Net;
using System.Net.Sockets;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class ForbiddenVisionCompatibilityTests
{
    internal static void WriteSource(string root, string version = "original")
    {
        Directory.CreateDirectory(Path.Combine(root, "src"));
        File.WriteAllText(Path.Combine(root, "__init__.py"), """
import os
def initialize_forbidden_vision():
    manager = ForbiddenVisionModelManager.get_instance()
    validation_status = manager.validate_model_availability()
    if not all(validation_status.values()):
        manager.initialize_default_models()
        validation_status = manager.validate_model_availability()
    return validation_status

""" + "# " + version + "\n");
        File.WriteAllText(Path.Combine(root, "src", "model_manager.py"), """
import os
class ForbiddenVisionModelManager:
    MODELS_CONFIG = {'face_detect': {'filename': 'face.pt'}}
    def _download_model(self, model_key):
        config = self.MODELS_CONFIG[model_key]
        return hf_hub_download(model_key)

""" + "# " + version + "\n");
    }

    public static async Task<int> Run(string work, RuntimeManifest runtime)
    {
        var count = 0;
        void Check(bool result, string label)
        { if (!result) throw new Exception("FAIL: " + label); count++; Console.WriteLine("PASS: " + label); }
        async Task Reject(Func<Task> action, string label)
        {
            try { await action(); }
            catch (InvalidOperationException) { Check(true, label); return; }
            catch (InvalidDataException) { Check(true, label); return; }
            catch (IOException) { Check(true, label); return; }
            throw new Exception("Expected rejection: " + label);
        }
        var git = Commands.Find("git.exe") ?? Commands.Find("git") ?? throw new Exception("Git required");
        var python = Commands.Find("python.exe") ?? Commands.Find("python") ?? throw new Exception("Python required");
        async Task<string> Git(string root, params string[] args) => (await Commands.Run(git, args, root, null, default)).Trim();
        async Task Init(string root)
        {
            Directory.CreateDirectory(root);
            await Git(root, "init", "-b", "main");
            await Git(root, "config", "user.name", "Forbidden Vision fixture");
            await Git(root, "config", "user.email", "fixture@example.invalid");
            await Git(root, "config", "core.autocrlf", "false");
        }
        async Task<string> Commit(string root, string label)
        { await Git(root, "add", "."); await Git(root, "commit", "-m", label); return await Git(root, "rev-parse", "HEAD"); }
        var directory = Path.Combine(work, "forbidden-compatibility");
        var source = Path.Combine(directory, "source");
        await Init(source);
        WriteSource(source);
        var initializer = Path.Combine(source, "__init__.py");
        File.WriteAllText(initializer, File.ReadAllText(initializer).ReplaceLineEndings("\n") + "# upstream CRLF\r\n");
        var managerSource = Path.Combine(source, "src", "model_manager.py");
        File.WriteAllText(managerSource, File.ReadAllText(managerSource).ReplaceLineEndings("\n"));
        var before = await Commit(source, "original source");
        WriteSource(source, "compatible upstream update");
        var target = await Commit(source, "compatible updated source");
        WriteSource(source, "unsupported API");
        File.WriteAllText(managerSource, File.ReadAllText(managerSource).Replace("self, model_key", "self, model_key, token"));
        var unsupported = await Commit(source, "unsupported API");

        var comfy = Path.Combine(directory, "ComfyUI");
        await Init(comfy);
        File.WriteAllText(Path.Combine(comfy, "main.py"), "# fixture\n");
        File.WriteAllText(Path.Combine(comfy, "requirements.txt"), "");
        File.WriteAllText(Path.Combine(comfy, "manager_requirements.txt"), "");
        File.WriteAllText(Path.Combine(comfy, ".gitignore"), ".venv/\ncustom_nodes/\n.anima-*\nuser/\n");
        var core = await Commit(comfy, "fixed core");
        await Commands.Run(python, ["-m", "venv", "--without-pip", Path.Combine(comfy, ".venv")], directory, null, default);
        var custom = Path.Combine(comfy, "custom_nodes");
        Directory.CreateDirectory(custom);
        var node = Path.Combine(custom, "自定义脸部插件");
        var declared = runtime.Nodes.Single(item => item.Id == ForbiddenVisionCompatibility.NodeId);
        var manifest = runtime with { Nodes = [declared] };
        await Git(custom, "clone", "--no-hardlinks", source, node);
        await Git(node, "config", "core.autocrlf", "true");
        await Git(node, "checkout", "--detach", before);
        await Git(node, "remote", "set-url", "origin", declared.Url);
        using var first = new TcpListener(IPAddress.Loopback, 0);
        using var second = new TcpListener(IPAddress.Loopback, 0);
        first.Start(); second.Start();
        var config = new LauncherConfig
        {
            ComfyRoot = comfy, Python = Path.Combine(comfy, ".venv", "Scripts", "python.exe"), RuntimeRoot = Path.Combine(directory, "runtime"),
            ComfyPort = ((IPEndPoint)first.LocalEndpoint).Port, WebPort = ((IPEndPoint)second.LocalEndpoint).Port
        };
        first.Stop(); second.Stop();
        var state = Path.Combine(directory, "state");
        var canonical = Path.Combine(custom, declared.Id);
        var discovered = Installer.PlanNodes(comfy, manifest).Single();
        Check(discovered.Directory == node && discovered.PreserveExisting && !Directory.Exists(canonical)
            && (await Inventory.Nodes(comfy, manifest, null, default)).Single().Path == node,
            "inventory, install plan, dependency and backup targets reuse the same renamed existing face node");
        Check(!await ForbiddenVisionCompatibility.IsPatchedAsync(config, node, default)
            && !Directory.Exists(Path.Combine(node, ".anima-managed-models-v1")),
            "preview distinguishes patchable source without creating receipts or changing source");
        var external = config.Clone();
        external.ExternalEnvironmentMode = "repair";
        var repair = new InstallationPlan(JsonSerializer.Serialize(external, JsonFile.Options), comfy, config.RuntimeRoot,
            config.SelectedProfile, false, 0, 0, 0, [])
        {
            ResolvedRuntime = manifest, NodeVersionsResolved = true, ExternalRepairBackupId = Guid.NewGuid().ToString("N")
        };
        var manager = Path.Combine(node, "src", "model_manager.py");
        var originalManager = File.ReadAllText(manager);
        File.WriteAllText(manager, originalManager.Replace("self, model_key", "self, model_key, token"));
        using var downloader = new Downloads();
        try
        {
            await new Installer(state, manifest, downloader, _ => { }, null).Install(repair, default);
            throw new Exception("expected unsupported imported source to block installation");
        }
        catch (InvalidOperationException error) when (error.Message.Contains(node) && error.Message.Contains("signature"))
        {
            Check(!File.Exists(Path.Combine(custom, "skip_download_model")) && !File.Exists(Path.Combine(comfy, ".anima-constraints.txt"))
                && !Directory.Exists(Path.Combine(config.RuntimeRoot, "external-repair-backups")),
                "execution rechecks incompatible imported source before changing Python, creating guards, or backing up");
        }
        File.WriteAllText(manager, originalManager);
        var externalBackup = await ExternalRepairBackup.EnsureAsync(repair, [discovered], [], _ => { }, default);
        Check(File.ReadAllText(Path.Combine(externalBackup, "nodes", declared.Id, "src", "model_manager.py")) == originalManager
            && File.ReadAllText(Path.Combine(externalBackup, "恢复说明.txt")).Contains(node),
            "repair backs up the real renamed plugin and records its original path for restoration");
        var hidden = Path.Combine(custom, "ComfyUI-Forbidden-Vision.disabled");
        WriteSource(hidden);
        Check(ForbiddenVisionCompatibility.ResolveDirectory(comfy) == node, "a disabled plugin does not cause a duplicate");
        var otherFace = Path.Combine(custom, "ComfyUI-Forbidden-Vision-main");
        WriteSource(otherFace);
        await Reject(() => Task.FromResult(Installer.PlanNodes(comfy, manifest)), "two face copies block before creating a third one");
        Directory.Move(otherFace, otherFace + ".disabled");
        await ForbiddenVisionCompatibility.CheckOrApply(config, state, node, true, default);
        File.WriteAllText(Path.Combine(node, "user-settings.json"), "preserved user settings");
        var oldReceipt = File.ReadAllText(Path.Combine(node, ".anima-managed-models-v1", "receipt.json"));
        var oldSource = File.ReadAllText(Path.Combine(node, "__init__.py"));
        var resolved = target;
        var coordinator = new NodeUpdateCoordinator(state, git, null,
            (repository, _) => Task.FromResult(new NodeRelease(repository.Id, repository.Url, "main", resolved)),
            async (entry, token) => { await Commands.Run(git, ["fetch", source, entry.TargetSha], entry.Directory, null, token); },
            (_, snapshot, files, map, _) => Task.FromResult(snapshot with { Resolved = true, PythonIdentity = "fixture", Constraints = [],
                NodeRequirementsIdentity = ComfyDependencyResolver.NodeRequirementsIdentity(files, runtime.Sam2Commit, map) }));
        var plan = await coordinator.CheckAsync(config, manifest, default);
        Check(plan.Entries.Single().CanUpdate, "managed Forbidden Vision changes remain eligible with upstream CRLF and Git checkout conversion: " + plan.Entries.Single().Reason);
        plan = await coordinator.PrepareAsync(config, plan, manifest, default);
        var staged = plan.Entries.Single().StagedDirectory;
        await ForbiddenVisionCompatibility.CheckOrApply(config, state, staged, false, default);
        var newReceipt = File.ReadAllText(Path.Combine(staged, ".anima-managed-models-v1", "receipt.json"));
        Check(newReceipt != oldReceipt, "new upstream source receives its own validated compatibility receipt before mutation");
        async Task CheckRestored()
        {
            await ForbiddenVisionCompatibility.CheckOrApply(config, state, node, false, default);
            Check(await Git(node, "rev-parse", "HEAD") == before && File.ReadAllText(Path.Combine(node, "__init__.py")) == oldSource
                && File.ReadAllText(Path.Combine(node, ".anima-managed-models-v1", "receipt.json")) == oldReceipt,
                "rollback restores original commit, patched source, and original compatibility receipt together");
        }
        await Reject(() => coordinator.ApplyAsync(config, plan, (_, _, _) => Task.CompletedTask,
            (_, _) => throw new InvalidOperationException("injected health failure"), default), "health failure rolls back a prepared Forbidden Vision update");
        await CheckRestored();
        var backup = await coordinator.ApplyAsync(config, plan, (_, _, _) => Task.CompletedTask, (_, _) => Task.CompletedTask, default);
        Check(backup.Status == "complete" && await Git(node, "rev-parse", "HEAD") == target
            && File.ReadAllText(Path.Combine(node, ".anima-managed-models-v1", "receipt.json")) == newReceipt
            && File.ReadAllText(Path.Combine(node, "user-settings.json")) == "preserved user settings",
            "updating replaces only validated managed receipts and preserves user files without collisions");
        await coordinator.RollbackAsync(config, default);
        await CheckRestored();
        resolved = unsupported;
        var incompatiblePlan = await coordinator.CheckAsync(config, manifest, default);
        await Reject(() => coordinator.PrepareAsync(config, incompatiblePlan, manifest, default),
            "unsupported future source contract is rejected in staging before active node or Python changes");
        await CheckRestored();
        Check(await Git(comfy, "rev-parse", "HEAD") == core, "compatibility updates and rollback preserve ComfyUI itself");
        Check(!ForbiddenVisionCompatibility.IsManagedArtifact(".anima-managed-models-v1/user-note.txt"), "unrecognized files beside receipts remain user-owned");
        var unrelated = Path.Combine(custom, "unrelated");
        await Init(unrelated);
        File.WriteAllText(Path.Combine(unrelated, "README.md"), "unrelated");
        var unrelatedHead = await Commit(unrelated, "unrelated");
        await Git(unrelated, "remote", "add", "origin", "https://github.com/example/unrelated.git");
        var duplicates = new NodeUpdateCoordinator(state, git, null,
            (repository, _) => Task.FromResult(new NodeRelease(repository.Id, repository.Url, "main", unrelatedHead)));
        Directory.Move(otherFace + ".disabled", otherFace);
        var duplicatePlan = await duplicates.CheckAsync(config, manifest, default);
        Check(duplicatePlan.Entries.Count(entry => entry.Reason.Contains("多个 Forbidden Vision")
            && entry.Reason.Contains(node) && entry.Reason.Contains(otherFace)) == 2
            && duplicatePlan.Entries.Single(entry => entry.Directory == unrelated).BeforeSha == unrelatedHead,
            "duplicate face entries list both paths and leave unrelated node update checks available");
        Directory.Move(otherFace, otherFace + ".disabled");
        Directory.Move(node, node + ".disabled");
        var partialRoot = Path.Combine(directory, "partial-ComfyUI");
        var partial = Path.Combine(partialRoot, "custom_nodes", declared.Id);
        Directory.CreateDirectory(partial);
        File.WriteAllText(Path.Combine(partial, "user-file.txt"), "keep");
        await Reject(() => Task.FromResult(Installer.PlanNodes(partialRoot, manifest)), "a partial known face installation blocks cloning and repair");
        Check(File.ReadAllText(Path.Combine(partial, "user-file.txt")) == "keep", "incomplete user-owned source stays intact");
        await Git(custom, "clone", "--no-hardlinks", source, canonical);
        await Git(canonical, "checkout", "--detach", before);
        await Git(canonical, "remote", "set-url", "origin", declared.Url);
        File.AppendAllText(Path.Combine(canonical, "__init__.py"), "\n# user's customization before setup\n");
        await ForbiddenVisionCompatibility.CheckOrApply(config, state, canonical, true, default);
        var customSource = await duplicates.CheckAsync(config, manifest, default);
        Check(customSource.Entries.Single(entry => entry.Directory == canonical) is { CanUpdate: false } blocked
            && blocked.Reason.Contains("本地源码修改") && File.ReadAllText(Path.Combine(canonical, "__init__.py")).Contains("user's customization"),
            "a valid patch receipt never hides personal edits made before setup from the Git update check");
        return count;
    }
}
