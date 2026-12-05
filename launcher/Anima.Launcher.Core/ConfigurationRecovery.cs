using System.Text.Json;
using System.Text.Json.Nodes;

namespace Anima.Launcher.Core;

public static class ConfigurationRecovery
{
    private static readonly HashSet<string> Settings = typeof(LauncherConfig).GetProperties()
        .Where(property => property.CanWrite && property.Name != nameof(LauncherConfig.SchemaVersion))
        .Select(property => property.Name).ToHashSet(StringComparer.OrdinalIgnoreCase);

    // Preserve independent valid settings while validating related fields as a unit.
    public static LauncherConfig Recover(string json, out string[] restoredDefaults)
    {
        var source = JsonNode.Parse(json, new JsonNodeOptions { PropertyNameCaseInsensitive = true }) as JsonObject
            ?? throw new InvalidDataException("配置文件须为 JSON 对象。");
        if (source.TryGetPropertyValue("schemaVersion", out var schema) && schema is JsonValue schemaValue
            && schemaValue.TryGetValue<int>(out var version) && version != 1)
            throw new NotSupportedException("此配置来自其他版本，请使用匹配的启动器。");
        var output = new JsonObject();
        var rejected = new List<string>();
        var groups = source.GroupBy(pair => pair.Key.ToLowerInvariant() switch
        {
            "networkmode" or "proxyaddress" => "network",
            "comfyport" or "webport" => "ports",
            _ => pair.Key.ToLowerInvariant(),
        });
        foreach (var group in groups)
        {
            try
            {
                foreach (var (key, value) in group)
                {
                    if (value is null && !key.Equals("externalEnvironmentMode", StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException("配置值为空。");
                    output[key] = value?.DeepClone();
                }
                output.Deserialize<LauncherConfig>(JsonFile.Options)!.Validate(validateArguments: false);
            }
            catch (Exception ex) when (ex is JsonException or InvalidDataException or ArgumentException or UriFormatException)
            {
                foreach (var (key, _) in group) { output.Remove(key); rejected.Add(key); }
                if (group.Key == "externalenvironmentmode") output["externalEnvironmentMode"] = "readOnly";
            }
        }
        if (!output.Any(pair => Settings.Contains(pair.Key))) throw new InvalidDataException("配置不包含可恢复的设置。");
        restoredDefaults = rejected.ToArray();
        var recovered = output.Deserialize<LauncherConfig>(JsonFile.Options)!;
        if (rejected.Any(key => new[] { "comfyRoot", "installRoot", "runtimeRoot", "python", "pythonExplicit", "managedComfy",
            "externalEnvironmentMode", "dataDir", "appRoot" }.Contains(key, StringComparer.OrdinalIgnoreCase)))
        {
            recovered.SetupComplete = false;
            recovered.StartOnLaunch = false;
            recovered.InstallPending = false;
            if (recovered.ComfyRoot.Length > 0 && !recovered.ManagedComfy) recovered.ExternalEnvironmentMode = "readOnly";
        }
        recovered.Validate(validateArguments: false);
        return recovered;
    }

    public static LauncherConfig Read(string path, out string? recoveredFrom, out string[] repairedFields)
    {
        string[] defaults = [];
        var config = JsonFile.ReadRecoverable<LauncherConfig>(path, Validate, out recoveredFrom,
            source => Recover(source, out defaults), Deserialize);
        repairedFields = defaults;
        return config;
    }

    public static void Write(string path, LauncherConfig config) => JsonFile.WriteRecoverable(path, config, Validate, deserialize: Deserialize);

    private static LauncherConfig Deserialize(string source)
    {
        using var document = JsonDocument.Parse(source);
        if (document.RootElement.ValueKind != JsonValueKind.Object)
            throw new InvalidDataException("配置文件须为 JSON 对象。");
        var config = document.RootElement.Deserialize<LauncherConfig>(JsonFile.Options)!;
        if (config.SchemaVersion != 1) throw new NotSupportedException("此配置来自其他版本，请使用匹配的启动器。");
        if (!document.RootElement.EnumerateObject().Any(property => Settings.Contains(property.Name)))
            throw new InvalidDataException("配置不包含可识别的设置。");
        return config;
    }

    private static void Validate(LauncherConfig config)
    {
        if (config.SchemaVersion != 1) throw new NotSupportedException("此配置来自其他版本，请使用匹配的启动器。");
        config.Validate(validateArguments: false);
    }
}
