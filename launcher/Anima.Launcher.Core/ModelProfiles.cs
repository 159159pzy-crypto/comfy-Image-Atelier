using System.Text.Json;
using System.Text.Json.Serialization;

namespace Anima.Launcher.Core;

public sealed record ModelResourceIds(string Model, string Clip, string Vae);
public sealed record ModelProfileCapabilities(string[] Aliases, string[] Random, string[] Single);

public sealed record ModelProfileDefinition(string Id, string Label, string ModelName, string ClipName, string VaeName,
    string ClipType, string Seedvr2Model, string Seedvr2Vae)
{
    // Old plans hash the serialized snapshot. Do not inject new fields when reading them.
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public ModelResourceIds? ResourceIds { get; init; }
}

public sealed record ModelProfilesManifest(int SchemaVersion, string DefaultProfile, ModelProfileDefinition[] Profiles)
{
    // Capabilities belong to the current workbench contract, not to a frozen download.
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public Dictionary<string, ModelProfileCapabilities>? Capabilities { get; init; }

    internal static ModelProfilesManifest Bundled { get; } = LoadBundled();

    private static ModelProfilesManifest LoadBundled()
    {
        using var stream = typeof(ModelProfilesManifest).Assembly.GetManifestResourceStream("Anima.Launcher.Core.model-profiles.json")
            ?? throw new InvalidDataException("启动器缺少模型档案。");
        return JsonSerializer.Deserialize<ModelProfilesManifest>(stream, JsonFile.Options)
            ?? throw new InvalidDataException("无法读取内置模型档案。");
    }

    public ModelProfileDefinition Get(string id)
    {
        if (SchemaVersion != 1) throw new InvalidDataException("不支持的模型档案版本。");
        var key = id?.Trim().ToLowerInvariant();
        if (!string.IsNullOrEmpty(key))
        {
            var matches = Profiles.Where(profile => profile.Id == key
                || Capabilities?.GetValueOrDefault(profile.Id)?.Aliases.Contains(key) == true).Take(2).ToArray();
            if (matches.Length == 1) return matches[0];
        }
        throw new InvalidDataException("模型档案未知或不唯一，请检查 selectedProfile 或使用匹配的启动器。");
    }

    public void CheckWorkbench(JsonElement configuration, string id)
    {
        var profile = Get(id);
        // Unversioned workbenches and frozen v1 plans predate the capabilities projection.
        if (!configuration.TryGetProperty("model_profile_version", out var version)) return;
        if (version.ValueKind != JsonValueKind.Number || !version.TryGetInt32(out var number) || number != SchemaVersion)
            throw new InvalidDataException("工作台与启动器的模型档案版本不一致，请使用配套版本。");
        if (Capabilities is null) return;

        static bool Matches(JsonElement capabilities, string field, string[] expected) =>
            capabilities.TryGetProperty(field, out var list) && list.ValueKind == JsonValueKind.Array
            && list.EnumerateArray().Select(item => item.ValueKind == JsonValueKind.String ? item.GetString() : null)
                .SequenceEqual(expected);
        if (!Capabilities.TryGetValue(profile.Id, out var expected)
            || !configuration.TryGetProperty("model_profiles", out var profiles) || profiles.ValueKind != JsonValueKind.Object
            || !profiles.TryGetProperty(profile.Id, out var entry) || entry.ValueKind != JsonValueKind.Object
            || !entry.TryGetProperty("id", out var name) || name.ValueKind != JsonValueKind.String || name.GetString() != profile.Id
            || !entry.TryGetProperty("capabilities", out var modes) || modes.ValueKind != JsonValueKind.Object
            || !Matches(modes, "aliases", expected.Aliases) || !Matches(modes, "random", expected.Random)
            || !Matches(modes, "single", expected.Single))
            throw new InvalidDataException($"工作台与启动器的 {profile.Label} 模型档案能力不一致，请使用配套版本。");
    }

    public ModelItem[] RequiredModels(ModelManifest models, string id)
    {
        var profile = Get(id);
        var ids = profile.ResourceIds;
        ModelItem Required(string category, string name, string? resourceId)
        {
            // Existing plans without IDs remain bound to their frozen category and name.
            var matches = models.Models.Where(model => ids is null
                ? model.Category == category && model.RelativePath == name : model.Id == resourceId).Take(2).ToArray();
            if (matches.Length != 1 || matches[0].Category != category || matches[0].RelativePath != name)
                throw new InvalidDataException($"模型清单缺少或无法唯一匹配 {profile.Label} 的 {name}");
            return matches[0];
        }
        return [Required("diffusion_models", profile.ModelName, ids?.Model),
            Required("text_encoders", profile.ClipName, ids?.Clip), Required("vae", profile.VaeName, ids?.Vae)];
    }
}
