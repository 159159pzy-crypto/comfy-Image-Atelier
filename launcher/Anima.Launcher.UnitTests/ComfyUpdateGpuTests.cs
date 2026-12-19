using System.IO.Compression;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class ComfyUpdateGpuTests : IDisposable
{
    private readonly DirectoryInfo root = Directory.CreateTempSubdirectory("gpu-plan-");
    private static CancellationToken Token => TestContext.Current.CancellationToken;

    public void Dispose() => root.Delete(true);

    private async Task<LauncherConfig> CreateEnvironmentAsync()
    {
        var python = Commands.Find("python.exe") ?? throw new IOException("Missing Python");
        await Commands.Run(python, ["-I", "-B", "-m", "venv", ".venv"], root.FullName, null, Token);
        return new LauncherConfig
        {
            ComfyRoot = root.FullName, Python = Path.Combine(root.FullName, ".venv", "Scripts", "python.exe"),
            ExternalEnvironmentMode = "repair"
        };
    }

    private Task<ComfyDependencySnapshot> ResolveAsync(LauncherConfig config, ComfyDependencySnapshot? saved = null, bool update = true)
    {
        var seed = saved ?? new ComfyDependencySnapshot(new string('a', 40), "torch\n", "",
            ["torch==2.13.0+cu130", "torchvision==0.28.0+cu130", "torchaudio==2.11.0+cu130"]);
        return ComfyDependencyResolver.ResolveAsync(config, seed, Path.Combine(root.FullName, "cache"), Token,
            environment: new Dictionary<string, string> { ["PIP_NO_INDEX"] = "1", ["PIP_FIND_LINKS"] = root.FullName },
            includeWorkbench: true, requireInstalledTorch: update);
    }

    [Fact]
    public async Task UpdateCannotSeedAnExistingEnvironmentFromTheNewInstallationGpuLock()
    {
        var config = await CreateEnvironmentAsync();
        // An importable module can survive loss of its package metadata.
        var module = root.CreateSubdirectory(Path.Combine(".venv", "Lib", "site-packages", "torch"));
        var source = Path.Combine(module.FullName, "__init__.py");
        File.WriteAllText(source, "__version__ = '2.11.0+cu128'\n");
        // Give offline pip a newer candidate so selection of the older one proves
        // the resolver consumed the fresh-install pin.
        foreach (var version in new[] { "2.13.0+cu130", "2.14.0" })
        {
            using var archive = ZipFile.Open(Path.Combine(root.FullName, $"torch-{version}-py3-none-any.whl"), ZipArchiveMode.Create);
            void Write(string name, string text)
            {
                using var stream = new StreamWriter(archive.CreateEntry($"torch-{version}.dist-info/" + name).Open());
                stream.Write(text);
            }
            Write("METADATA", $"Metadata-Version: 2.1\nName: torch\nVersion: {version}\n\n");
            Write("WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n");
            Write("RECORD", "");
        }
        var before = await DependencyPlans.InventoryAsync(config, Token);
        var constraints = Path.Combine(root.FullName, ".anima-constraints.txt");
        File.WriteAllText(constraints, "torch==2.11.0+cu128\n");
        async Task Reject(ComfyDependencySnapshot? saved = null)
        {
            var error = await Assert.ThrowsAsync<InvalidOperationException>(() => ResolveAsync(config, saved));
            Assert.Contains("PyTorch", error.Message);
        }
        await Reject();
        var cache = Path.Combine(root.FullName, "cache", "dependency-plans");
        Assert.False(Directory.Exists(cache));

        // Recreate a prior launcher's accepted plan. Neither an on-disk hit nor a
        // previously resolved update payload may authorize adding Torch on resume.
        var legacy = await ResolveAsync(config, update: false);
        Assert.Contains("torch==2.13.0+cu130", legacy.Constraints);
        Assert.Equal("2.13.0+cu130", Assert.Single(legacy.Packages).Version);
        DependencyPlans.ValidateEnvironment(legacy, before);
        var plan = Assert.Single(Directory.EnumerateFiles(cache, "resolved.json", SearchOption.AllDirectories));
        var original = File.ReadAllText(plan);
        await Reject();
        await Reject(legacy);
        Assert.Equal(original, File.ReadAllText(plan));
        Assert.Equal("torch==2.11.0+cu128\n", File.ReadAllText(constraints));
        Assert.Equal("__version__ = '2.11.0+cu128'\n", File.ReadAllText(source));
        Assert.Equal(before, await DependencyPlans.InventoryAsync(config, Token));
    }

    [Fact]
    public async Task InstallingALocalWheelKeepsCallerTargetDirectoriesEmpty()
    {
        var config = await CreateEnvironmentAsync();
        var unrelated = root.CreateSubdirectory("unrelated");
        var wheel = Path.Combine(root.FullName, "atelier_destination_check-1.0-py3-none-any.whl");
        const string info = "atelier_destination_check-1.0.dist-info/";
        using (var archive = ZipFile.Open(wheel, ZipArchiveMode.Create))
        {
            void Add(string path, string content)
            {
                using var file = new StreamWriter(archive.CreateEntry(path).Open());
                file.Write(content);
            }
            Add(info + "METADATA", "Metadata-Version: 2.1\nName: atelier-destination-check\nVersion: 1.0\n\n");
            Add(info + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n");
            Add("atelier_destination_check.py", "marker = 42\n");
            Add(info + "RECORD", $"atelier_destination_check.py,,\n{info}METADATA,,\n{info}WHEEL,,\n{info}RECORD,,\n");
        }
        await Commands.Run(config.Python, ["-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", wheel],
            root.FullName, null, Token, new Dictionary<string, string> { ["PIP_TARGET"] = unrelated.FullName });
        Assert.Empty(unrelated.EnumerateFileSystemInfos());
        Assert.True(File.Exists(Path.Combine(root.FullName, ".venv", "Lib", "site-packages", "atelier_destination_check.py")));
    }

    [Fact]
    public async Task ResumeRejectsGpuChangesBeforeInstallingPackagesOrReusingTheLock()
    {
        var config = await CreateEnvironmentAsync();
        var metadata = root.CreateSubdirectory(Path.Combine(".venv", "Lib", "site-packages", "torch-2.11.0+cu128.dist-info"));
        File.WriteAllText(Path.Combine(metadata.FullName, "METADATA"),
            "Metadata-Version: 2.1\nName: torch\nVersion: 2.11.0+cu128\n\n");
        var approved = await ResolveAsync(config);
        var cache = Assert.Single(Directory.EnumerateFiles(Path.Combine(root.FullName, "cache"), "resolved.json", SearchOption.AllDirectories));
        var changed = approved with { Constraints = ["torch==2.13.0+cu130"] };
        var replaced = approved with { Packages = [new DependencyPackage { Name = "torch", Version = "2.13.0+cu130" }] };
        foreach (var plan in new[] { changed, changed with { PlanVersion = 0 }, replaced, approved with { Constraints = [] } })
        {
            await Assert.ThrowsAsync<InvalidDataException>(() => ResolveAsync(config, plan));
            JsonFile.Write(cache, plan);
            var before = File.ReadAllText(cache);
            await Assert.ThrowsAsync<InvalidDataException>(() => ResolveAsync(config));
            Assert.Equal(before, File.ReadAllText(cache));
        }
        Assert.Throws<InvalidDataException>(() => DependencyPlans.ValidateEnvironment(replaced, approved.EnvironmentPackages));
        Assert.Contains("torch==2.11.0+cu128", await DependencyPlans.InventoryAsync(config, Token));
    }

    [Fact]
    public async Task UpdatePreservesInstalledTorchAndVisionWithoutRequiringAudio()
    {
        var config = await CreateEnvironmentAsync();
        foreach (var (name, version) in new[] { ("torch", "2.11.0+cu128"), ("torchvision", "0.26.0+cu128") })
        {
            var metadata = root.CreateSubdirectory(Path.Combine(".venv", "Lib", "site-packages", $"{name}-{version}.dist-info"));
            File.WriteAllText(Path.Combine(metadata.FullName, "METADATA"),
                $"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\n");
        }
        var result = await ResolveAsync(config);
        Assert.Contains("torch==2.11.0+cu128", result.Constraints);
        Assert.Contains("torchvision==0.26.0+cu128", result.Constraints);
        Assert.DoesNotContain(result.Constraints, pin => pin.StartsWith("torchaudio==", StringComparison.Ordinal));
        Assert.Empty(result.Packages);
        Assert.Equal(result.Constraints, (await ResolveAsync(config, result)).Constraints);
    }
}
