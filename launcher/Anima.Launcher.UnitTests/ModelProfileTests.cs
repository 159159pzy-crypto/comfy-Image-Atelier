using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class ModelProfileTests
{
    private static readonly string Root = File.ReadAllLines(Path.Combine(AppContext.BaseDirectory, "launcher-fixture.txt"))[1];
    private static readonly ModelProfilesManifest Profiles = JsonFile.Read<ModelProfilesManifest>(
        Path.Combine(Root, "launcher", "manifests", "model-profiles.json"));
    private static readonly ModelManifest Models = JsonFile.Read<ModelManifest>(
        Path.Combine(Root, "launcher", "manifests", "model-manifest.json"));

    [Fact]
    public void V1ConfigurationAndTheWorkbenchAgreeOnAliasesAndCapabilities()
    {
        var samples = JsonFile.Read<JsonElement>(Path.Combine(Root, "tests", "fixtures", "model-profile-v1.json"));
        Assert.Equal(samples.GetProperty("version").GetInt32(), Profiles.SchemaVersion);
        Assert.Equal(samples.GetProperty("default").GetString(), Profiles.DefaultProfile);
        Assert.Equal(Profiles.DefaultProfile, ConfigurationRecovery.Recover("{}", out _).SelectedProfile);
        foreach (var alias in samples.GetProperty("valid").EnumerateObject())
        {
            Assert.Equal(alias.Value.GetString(), Profiles.Get(alias.Name).Id);
            var input = JsonSerializer.Serialize(new { schemaVersion = 1, selectedProfile = alias.Name });
            var config = ConfigurationRecovery.Recover(input, out var rejected);
            Assert.Empty(rejected);
            Assert.Equal(alias.Value.GetString(), config.SelectedProfile);
        }
        foreach (var invalid in samples.GetProperty("invalid").EnumerateArray())
        {
            var input = JsonSerializer.Serialize(new { selectedProfile = invalid, startOnLaunch = true });
            Assert.Throws<InvalidDataException>(() => ConfigurationRecovery.Recover(input, out _));
        }
        foreach (var item in samples.GetProperty("modes").EnumerateObject())
        {
            var modes = Profiles.Capabilities![item.Name];
            Assert.Equal(item.Value.GetProperty("random").Deserialize<string[]>(), modes.Random);
            Assert.Equal(item.Value.GetProperty("single").Deserialize<string[]>(), modes.Single);
        }
        Assert.Throws<InvalidDataException>(() => (Profiles with { SchemaVersion = 99 }).Get("anima"));
    }

    [Fact]
    public void WorkbenchDiagnosticsCompareAnnouncedCapabilitiesAndAcceptLegacyServers()
    {
        var modes = Profiles.Capabilities!["moss_image"];
        static JsonElement Config(int version, ModelProfileCapabilities capabilities) => JsonSerializer.SerializeToElement(
            new { model_profile_version = version, model_profiles = new { moss_image = new { id = "moss_image", capabilities } } },
            JsonFile.Options);
        Profiles.CheckWorkbench(JsonSerializer.SerializeToElement(new { }), "moss");
        Profiles.CheckWorkbench(Config(Profiles.SchemaVersion, modes), "moss");
        Assert.Throws<InvalidDataException>(() => Profiles.CheckWorkbench(Config(9, modes), "moss"));
        Assert.Throws<InvalidDataException>(() => Profiles.CheckWorkbench(Config(1, modes), "anima"));
        Assert.Throws<InvalidDataException>(() => Profiles.CheckWorkbench(Config(1, modes with { Random = ["anima_tags"] }), "moss"));
        Assert.Throws<InvalidDataException>(() => Profiles.CheckWorkbench(Config(1, modes with { Single = ["img2img"] }), "moss"));
    }

    [Fact]
    public void RequiredFilesUseStableIdsAndCannotBeReboundByName()
    {
        foreach (var profile in Profiles.Profiles)
        {
            var required = Profiles.RequiredModels(Models, profile.Id);
            var ids = profile.ResourceIds!;
            Assert.Equal(new[] { ids.Model, ids.Clip, ids.Vae }, required.Select(item => item.Id));
            Assert.All(required, model => Assert.True(model.CanDownload));
            var renamed = required[0] with { Id = "reused-name" };
            var substituted = new ModelManifest(1, [renamed, .. required.Skip(1)]);
            Assert.Throws<InvalidDataException>(() => Profiles.RequiredModels(substituted, profile.Id));
        }
    }

    [Fact]
    public void FrozenV1ReceiptsKeepTheirOriginalFilenamesAndJsonShape()
    {
        var current = Profiles.Get("moss");
        var legacy = new ModelProfileDefinition(current.Id, current.Label, "legacy.safetensors", current.ClipName,
            current.VaeName, current.ClipType, current.Seedvr2Model, current.Seedvr2Vae);
        var frozen = Profiles.RequiredModels(Models, current.Id);
        frozen[0] = frozen[0] with { RelativePath = legacy.ModelName, Id = "pre-upgrade" };
        var config = new LauncherConfig { SelectedProfile = current.Id };
        var plan = new InstallationPlan(JsonSerializer.Serialize(config, JsonFile.Options), "root", "runtime",
            current.Id, true, 0, 0, 0, []) { FrozenProfile = legacy, FrozenModels = frozen };
        var json = JsonSerializer.Serialize(plan, JsonFile.Options);
        Assert.DoesNotContain("resourceIds", json);
        var restored = JsonSerializer.Deserialize<InstallationPlan>(json, JsonFile.Options)!;
        Assert.Equal(json, JsonSerializer.Serialize(restored, JsonFile.Options));
        Assert.Contains("MOSS-Image", restored.Describe());
        var oldManifest = new ModelProfilesManifest(1, current.Id, [restored.FrozenProfile!]);
        var assets = oldManifest.RequiredModels(new ModelManifest(1, restored.FrozenModels), current.Id);
        Assert.Equal("pre-upgrade", assets[0].Id);
        Assert.Equal("legacy.safetensors", assets[0].RelativePath);
        Assert.Equal("moss-sft", Profiles.RequiredModels(Models, current.Id)[0].Id);
    }
}
