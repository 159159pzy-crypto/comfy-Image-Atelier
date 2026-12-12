using System.Net;
using System.Net.Sockets;
using Anima.Launcher.Core;
using Anima.Launcher.Domain;
using Anima.Launcher.Infrastructure;

namespace Anima.Launcher.UnitTests;

public sealed class LaunchPermissionTests : IDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-launch-");
    private static CancellationToken Token => TestContext.Current.CancellationToken;
    private string State => Path.Combine(sandbox.FullName, "state");
    public void Dispose() => sandbox.Delete(true);

    private LauncherConfig LocalConfig()
    {
        var root = Directory.CreateDirectory(Path.Combine(sandbox.FullName, "现有 ComfyUI")).FullName;
        var python = Path.Combine(root, "python.exe");
        foreach (var file in new[] { "main.py", "folder_paths.py", "python.exe" })
            File.WriteAllText(Path.Combine(root, file), "this fixture must never execute");
        Directory.CreateDirectory(Path.Combine(root, "comfy"));
        var flags = new[] { "--listen", "--port", "--disable-auto-launch", "--disable-all-custom-nodes",
            "--input-directory", "--output-directory", "--user-directory", "--temp-directory", "--database-url",
            "--whitelist-custom-nodes", "--extra-model-paths-config", "--cpu", "--enable-manager", "--enable-manager-legacy-ui" };
        File.WriteAllLines(Path.Combine(root, "comfy", "cli_args.py"), flags.Select(f => $"parser.add_argument('{f}')"));
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        return new LauncherConfig
        {
            ComfyRoot = root, Python = python, RuntimeRoot = ExternalWorkbench.RuntimeRoot(State, root),
            ExternalEnvironmentMode = "readOnly", DataDir = Path.Combine(State, "data"),
            ComfyPort = ((IPEndPoint)listener.LocalEndpoint).Port, ComfyArguments = ["--cpu"]
        };
    }

    [Fact]
    public async Task OfflineReviewRequiresConsentAndDoesNotExecuteOrMutateComfy()
    {
        var config = LocalConfig();
        config.ComfyArguments.Add("--enable-manager");
        using var catalog = new LauncherCatalog(State);
        await catalog.InitializeAsync(Token);
        var services = new ServiceManager(State, _ => { }, launchPermissions: catalog);
        var manifest = new RuntimeManifest(1, "2.0.0", "", new("ComfyUI", "", "", []), "", "", "", "", "", [], [], [], [], "");
        Assert.False(await services.IsLaunchGrantedAsync(config, Token));
        await Assert.ThrowsAsync<IOException>(() => services.ConnectOrStartAsync(config, manifest, Token));
        await Assert.ThrowsAsync<IOException>(() => services.ReviewConnectionAsync(config, manifest, Token));
        var request = Assert.IsType<LaunchRequest>(await services.PendingLaunchRequestAsync(config, Token));
        Assert.DoesNotContain("--enable-manager", request.Arguments);
        await services.GrantLaunchAsync(config, request, Token);
        Assert.Null(await services.PendingLaunchRequestAsync(config, Token));
        var plan = await services.ReviewConnectionAsync(config, manifest, Token);
        Assert.Equal("external-connection", plan.Purpose);
        Assert.True(plan.CreateConfig().ReadOnlyConnection);
        Assert.Equal(config.ComfyArguments, plan.CreateConfig().ComfyArguments);
        Assert.True(await services.IsLaunchGrantedAsync(config, Token));
        Assert.Throws<InvalidOperationException>(config.RequireEnvironmentWrite);
        await Assert.ThrowsAsync<InvalidOperationException>(() => services.ProbeComfyUpdateAsync(config, Token));
        Assert.False(ResourceInspectionExtension.Ensure(config, false).Changed);
        Assert.False(Directory.Exists(config.RuntimeRoot));
        Assert.Empty(services.RunningOwned());
        Assert.False(File.Exists(Path.Combine(State, "launcher.json")));
        await services.RevokeLaunchAsync(config, Token);
        Assert.False(await services.IsLaunchGrantedAsync(config, Token));
        await Assert.ThrowsAsync<IOException>(() => services.ConnectOrStartAsync(config, manifest, Token));
    }

    [Fact]
    public async Task AnOccupiedPortDoesNotPromptForLaunchOrGrantAccess()
    {
        var cfg = LocalConfig();
        using var port = new TcpListener(IPAddress.Loopback, 0);
        port.Start();
        cfg.ComfyPort = ((IPEndPoint)port.LocalEndpoint).Port;
        using var catalog = new LauncherCatalog(State);
        await catalog.InitializeAsync(Token);
        var services = new ServiceManager(State, _ => { }, launchPermissions: catalog);
        Assert.Null(await services.PendingLaunchRequestAsync(cfg, Token));
        Assert.False(await services.IsLaunchGrantedAsync(cfg, Token));
        Assert.Empty(services.RunningOwned());
    }

    [Theory]
    [InlineData("--enable-manager")]
    [InlineData("--enable-manager-legacy-ui")]
    [InlineData("--disable-manager-ui")]
    public void LaunchOnlyOmitsManagerSettingsWithoutChangingSavedOrManagedOptions(string option)
    {
        var cfg = LocalConfig();
        var baseline = ServiceManager.CreateLaunchRequest(cfg);
        cfg.ComfyArguments.Insert(0, option);
        cfg.LaunchArgumentsConfigured = true;
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.Equal(baseline.Identity, request.Identity);
        Assert.Equal(baseline.Arguments.ToArray(), request.Arguments.ToArray());
        Assert.DoesNotContain(option, request.Preview);
        Assert.Contains("禁用 Manager", request.Preview);
        Assert.Contains("--cpu", request.Arguments);
        Assert.Equal([option, "--cpu"], cfg.ComfyArguments);
        cfg.ExternalEnvironmentMode = "repair";
        Assert.Contains(option, ComfyLaunchArguments.Build(cfg));
    }

    [Fact]
    public async Task OnlyEffectiveOptionsNeedInstalledParserSupport()
    {
        var cfg = LocalConfig();
        var parser = Path.Combine(cfg.ComfyRoot, "comfy", "cli_args.py");
        File.WriteAllLines(parser, File.ReadAllLines(parser).Where(line => !line.Contains("manager")));
        cfg.ComfyArguments = ["--enable-manager", "--cpu", "--enable-manager-legacy-ui"];
        Assert.False(await ServiceManager.CheckComfyReuseAsync(cfg, Token));
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.DoesNotContain("--enable-manager", request.Preview);
        Assert.Contains("--cpu", request.Arguments);
        cfg.ComfyArguments = ["--enable-manager", "--lowvram"];
        Assert.Throws<InvalidDataException>(() => ServiceManager.CreateLaunchRequest(cfg));
        cfg.ExternalEnvironmentMode = "repair";
        cfg.ComfyArguments = ["--enable-manager"];
        Assert.Throws<InvalidDataException>(() => ComfyLaunchArguments.Build(cfg));
    }

    [Theory]
    [InlineData("--enable-mana")]
    [InlineData("--enable-manager=true")]
    [InlineData("--disable-manager-ui=0")]
    [InlineData("--whitelist-custom-nodes=ComfyUI-Manager")]
    [InlineData("--database-url=sqlite:///user.db")]
    public void LaunchOnlyStillRejectsMalformedOrUnsafeOptions(string option)
    {
        var cfg = LocalConfig();
        cfg.ComfyArguments = ["--enable-manager-legacy-ui", option];
        Assert.Throws<InvalidDataException>(() => ServiceManager.CreateLaunchRequest(cfg));
    }

    [Fact]
    public async Task GrantBoundToReviewedIdentityAndArguments()
    {
        var cfg = LocalConfig();
        using var catalog = new LauncherCatalog(State);
        await catalog.InitializeAsync(Token);
        var services = new ServiceManager(State, _ => { }, launchPermissions: catalog);
        var request = ServiceManager.CreateLaunchRequest(cfg);
        await services.GrantLaunchAsync(cfg, request, Token);
        var changed = cfg.Clone();
        changed.ComfyArguments = [];
        Assert.False(await services.IsLaunchGrantedAsync(changed, Token));
        await Assert.ThrowsAsync<InvalidOperationException>(() => services.GrantLaunchAsync(changed, request, Token));
        changed = cfg.Clone();
        changed.ComfyPort++;
        Assert.False(await services.IsLaunchGrantedAsync(changed, Token));
        changed = cfg.Clone();
        changed.ExternalEnvironmentMode = "repair";
        Assert.False(await services.IsLaunchGrantedAsync(changed, Token));
        Assert.Throws<InvalidOperationException>(() => ServiceManager.CreateLaunchRequest(changed));
        File.AppendAllText(Path.Combine(cfg.ComfyRoot, "main.py"), "changed");
        Assert.False(await services.IsLaunchGrantedAsync(cfg, Token));
        await Assert.ThrowsAsync<InvalidOperationException>(() => services.GrantLaunchAsync(cfg, request, Token));
        var current = ServiceManager.CreateLaunchRequest(cfg);
        await services.GrantLaunchAsync(cfg, current, Token);
        File.AppendAllText(cfg.Python, "changed");
        Assert.False(await services.IsLaunchGrantedAsync(cfg, Token));
    }

    [Theory]
    [InlineData("--enable-manager")]
    [InlineData("--enable-manager-legacy-ui")]
    [InlineData("--enable-mana")]
    [InlineData("--whitelist-custom-nodes=ComfyUI-Manager")]
    [InlineData("--listen=0.0.0.0")]
    [InlineData("--database-url=sqlite:///user.db")]
    [InlineData("--reserve-vram=NaN")]
    public void DeniesUnexpectedOptions(string option) =>
        Assert.Throws<InvalidDataException>(() => LaunchOnlyPolicy.ValidateOptions([option]));

    [Fact]
    public async Task AChangedNodeCannotReuseAnOlderGrant()
    {
        var cfg = LocalConfig();
        var directory = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", "ComfyUI-KJNodes")).FullName;
        var entry = Path.Combine(directory, "__init__.py");
        File.WriteAllText(entry, "trusted fixture");
        using var catalog = new LauncherCatalog(State);
        await catalog.InitializeAsync(Token);
        var services = new ServiceManager(State, _ => { }, launchPermissions: catalog);
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.Contains("ComfyUI-KJNodes", request.Arguments);
        await services.GrantLaunchAsync(cfg, request, Token);
        File.WriteAllText(entry, "different version");
        Assert.False(await services.IsLaunchGrantedAsync(cfg, Token));
        await Assert.ThrowsAsync<InvalidOperationException>(() => services.GrantLaunchAsync(cfg, request, Token));
        File.WriteAllText(entry, "trusted fixture");
        File.WriteAllText(Path.Combine(directory, "prestartup_script.py"), "unreviewed hook");
        Assert.False(await services.IsLaunchGrantedAsync(cfg, Token));
        Assert.Contains("ComfyUI-KJNodes", ServiceManager.CreateLaunchRequest(cfg).SkippedNodes);
    }

    [Fact]
    public void AdditionalCustomNodeRootsCannotLoadUnreviewedNamesakes()
    {
        var cfg = LocalConfig();
        var node = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", "Comfyui-Anima-Tools")).FullName;
        File.WriteAllText(Path.Combine(node, "__init__.py"), "fixture");
        var extra = Path.Combine(cfg.ComfyRoot, "extra_model_paths.yaml");
        File.WriteAllText(extra, "shared:\n  checkpoints: other_models\n");
        var original = ServiceManager.CreateLaunchRequest(cfg);
        Assert.Contains("Comfyui-Anima-Tools", original.Arguments);
        File.AppendAllText(extra, "  'custom_nodes': other_nodes\n");
        var restricted = ServiceManager.CreateLaunchRequest(cfg);
        Assert.NotEqual(original.Identity, restricted.Identity);
        Assert.DoesNotContain("--whitelist-custom-nodes", restricted.Arguments);
        Assert.Contains("Comfyui-Anima-Tools", restricted.SkippedNodes);
        Assert.Contains("仅加载内置节点", restricted.Preview);
    }

    [Fact]
    public void ApprovedLaunchHasIsolatedDataAndDisablesPackageDownloads()
    {
        var cfg = LocalConfig();
        var request = ServiceManager.CreateLaunchRequest(cfg);
        var env = ComfyUI.ExternalLaunch.PrepareRuntime(request);
        Assert.Equal("1", env["PIP_NO_INDEX"]);
        Assert.Equal("1", env["UV_OFFLINE"]);
        Assert.Equal("1", env["PYTHONDONTWRITEBYTECODE"]);
        Assert.Empty(env["PYTHONPATH"]);
        foreach (var name in new[] { "input", "output", "user", "temp" })
        {
            var path = request.Arguments[request.Arguments.IndexOf("--" + name + "-directory") + 1];
            Assert.Equal(Path.Combine(request.RuntimeDirectory, name), path);
            Assert.True(Directory.Exists(path));
            Assert.False(Directory.Exists(Path.Combine(cfg.ComfyRoot, name)));
        }
    }

    [Theory]
    [InlineData("rgthree")]
    [InlineData("rgthree-comfy")]
    public void StartupMustNotTriggerLegacyExtensionCleanup(string legacyName)
    {
        var cfg = LocalConfig();
        var node = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", "rgthree-comfy")).FullName;
        File.WriteAllText(Path.Combine(node, "__init__.py"), "fixture");
        var before = ServiceManager.CreateLaunchRequest(cfg);
        Assert.Contains("rgthree-comfy", before.Arguments);
        var legacy = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "web", "extensions", legacyName)).FullName;
        var userFile = Path.Combine(legacy, "custom.js");
        File.WriteAllText(userFile, "local changes");
        var after = ServiceManager.CreateLaunchRequest(cfg);
        Assert.DoesNotContain("rgthree-comfy", after.Arguments);
        Assert.Contains("rgthree-comfy", after.SkippedNodes);
        Assert.NotEqual(before.Identity, after.Identity);
        Assert.Equal("local changes", File.ReadAllText(userFile));
    }

    [Fact]
    public void PromptAssistantThatOverwritesFrontendSourceIsSkipped()
    {
        var cfg = LocalConfig();
        var node = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", "prompt-assistant")).FullName;
        var entry = Path.Combine(node, "__init__.py");
        File.WriteAllText(entry, "inject_version_to_frontend()\n");
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.DoesNotContain("prompt-assistant", request.Arguments);
        Assert.Contains("prompt-assistant", request.SkippedNodes);
        Assert.Contains("自动下载、改写或删除文件", request.Preview);
        Assert.False(Directory.Exists(Path.Combine(node, "js")));
        Assert.Equal("inject_version_to_frontend()\n", File.ReadAllText(entry));
    }

    [Fact]
    public void LoraManagerRunsOnlyFromVerifiedPrivateCodeWithoutLocalSettings()
    {
        var cfg = LocalConfig();
        var node = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", "ComfyUI-Lora-Manager")).FullName;
        var module = Directory.CreateDirectory(Path.Combine(node, "py", "nodes")).FullName;
        File.WriteAllText(Path.Combine(node, "__init__.py"), "fixture");
        File.WriteAllText(Path.Combine(module, "lora_loader.py"), "loader code");
        File.WriteAllText(Path.Combine(node, "settings.json"), "private settings");
        File.WriteAllText(Path.Combine(node, "settings.json.example"), "local template");
        File.WriteAllText(Path.Combine(module, ".env"), "fixture secret");
        File.WriteAllText(Path.Combine(module, "metadata.db"), "fixture cache");
        var locale = Directory.CreateDirectory(Path.Combine(node, "locales")).FullName;
        File.WriteAllText(Path.Combine(locale, "auth.json"), "private");
        File.WriteAllText(Path.Combine(locale, "zh-CN.json"), "{}");
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.NotNull(request.LoraCopy);
        Assert.DoesNotContain("ComfyUI-Lora-Manager", request.Arguments);
        Assert.Contains(request.LoraCopy.Alias, request.Arguments);
        Assert.False(Directory.Exists(request.RuntimeDirectory));
        var environment = ComfyUI.ExternalLaunch.PrepareRuntime(request);
        Assert.Equal("1", environment["LORA_MANAGER_PORTABLE"]);
        Assert.Empty(environment["CIVITAI_API_KEY"]);
        Assert.Empty(environment["LLM_API_KEY"]);
        var yaml = request.Arguments[request.Arguments.IndexOf("--extra-model-paths-config") + 1];
        Assert.StartsWith(request.RuntimeDirectory, yaml);
        Assert.Equal("atelier_launcher:\n  custom_nodes: nodes\n", File.ReadAllText(yaml));
        var mirror = Path.Combine(Path.GetDirectoryName(yaml)!, "nodes", request.LoraCopy.Alias);
        Assert.Equal("loader code", File.ReadAllText(Path.Combine(mirror, "py", "nodes", "lora_loader.py")));
        Assert.Equal("{}", File.ReadAllText(Path.Combine(mirror, "locales", "zh-CN.json")));
        Assert.Equal(3, Directory.EnumerateFiles(mirror, "*", SearchOption.AllDirectories).Count());
        File.WriteAllText(Path.Combine(mirror, "settings.json"), "runtime settings");
        ComfyUI.ExternalLaunch.PrepareRuntime(request);
        Assert.Equal("private settings", File.ReadAllText(Path.Combine(node, "settings.json")));
        Assert.Equal("runtime settings", File.ReadAllText(Path.Combine(mirror, "settings.json")));
        File.WriteAllText(Path.Combine(mirror, "prestartup_script.py"), "unreviewed");
        Assert.Throws<IOException>(() => ComfyUI.ExternalLaunch.PrepareRuntime(request));
        File.WriteAllText(Path.Combine(module, "lora_loader.py"), "changed loader");
        Assert.NotEqual(request.Identity, ServiceManager.CreateLaunchRequest(cfg).Identity);
    }

    [Fact]
    public void SkipsManagersAndPrestartupButRetainsRecognizedNodes()
    {
        var cfg = LocalConfig();
        foreach (var name in new[] { "ComfyUI-Manager", "ComfyUI-Lora-Manager", "ComfyUI-KJNodes", "Comfyui-Anima-Tools",
            "rgthree-comfy", "forbidden-vision", "unlisted" })
        {
            var node = Directory.CreateDirectory(Path.Combine(cfg.ComfyRoot, "custom_nodes", name)).FullName;
            File.WriteAllText(Path.Combine(node, "__init__.py"), "");
            if (name is "ComfyUI-KJNodes" or "rgthree-comfy") File.WriteAllText(Path.Combine(node, "prestartup_script.py"), "unreviewed");
        }
        var request = ServiceManager.CreateLaunchRequest(cfg);
        Assert.Contains("--disable-all-custom-nodes", request.Arguments);
        Assert.Contains("--whitelist-custom-nodes", request.Arguments);
        Assert.NotNull(request.LoraCopy);
        Assert.Contains(request.LoraCopy.Alias, request.Arguments);
        Assert.Contains("ComfyUI-Lora-Manager", request.SkippedNodes);
        Assert.DoesNotContain("ComfyUI-Lora-Manager", request.Arguments);
        Assert.Contains("Comfyui-Anima-Tools", request.Arguments);
        foreach (var name in new[] { "ComfyUI-Manager", "ComfyUI-KJNodes", "rgthree-comfy", "forbidden-vision", "unlisted" })
        {
            Assert.Contains(name, request.SkippedNodes);
            Assert.DoesNotContain(name, request.Arguments);
        }
        Assert.Contains("127.0.0.1", request.Arguments);
        Assert.StartsWith(cfg.RuntimeRoot, request.RuntimeDirectory);
        Assert.False(Directory.Exists(cfg.RuntimeRoot));
    }
}
