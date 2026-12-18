using System.Text.Json;
using System.Text.Json.Serialization;

namespace Anima.Launcher.Core;

public sealed record PromptEditorModels
{
    public bool Anima { get; init; } = true;
    public bool MossImage { get; init; } = true;
    [JsonPropertyName("krea2")] public bool Krea2 { get; init; }
}

public sealed record PromptEditorSettings
{
    public bool Enabled { get; init; } = true;
    public PromptEditorModels Models { get; init; } = new();
    public bool ShowChinese { get; init; } = true;
    public bool SearchAliases { get; init; } = true;
    public int MaxResults { get; init; } = 5;
    public bool WeightShortcuts { get; init; } = true;
    public decimal WeightStep { get; init; } = 0.1m;

    public void Validate()
    {
        if (Models is null) throw new InvalidDataException("请指定各模型的编辑增强开关。");
        if (MaxResults is < 1 or > 30) throw new InvalidDataException("候选数量需为 1 到 30 的整数。");
        if (WeightStep is < 0.01m or > 1m) throw new InvalidDataException("权重步长需介于 0.01 和 1 之间。");
    }
}

public sealed record PromptDictionaryEntry(string Id, string Name, string File, string Kind, int Count)
{
    [JsonIgnore] public string Label => $"{Name} · {(Kind == "translations" ? "翻译" : "标签")} · {Count:N0} 条";
}

public sealed record PromptEditorSource(string Name, string Url, string Revision, string License);
public sealed record BuiltinPromptDictionary(string Version, int EntryCount, PromptEditorSource[] Sources);

public sealed class PromptEditorStore
{
    private sealed record Manifest(int SchemaVersion, List<PromptDictionaryEntry> Dictionaries);
    private static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull,
        Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };
    private readonly string directory;
    private string SettingsPath => Path.Combine(directory, "settings.json");
    private string DictionaryPath => Path.Combine(directory, "dictionaries.json");
    private string ResetMarker => Path.Combine(directory, ".reset-pending");

    public static PromptEditorStore ForWorkbench(LauncherConfig config)
    {
        ExternalWorkbench.ValidateDataDirectory(config);
        return new(WorkbenchDataPair.ActiveDirectory(config));
    }

    public PromptEditorStore(string dataDirectory)
    {
        if (string.IsNullOrWhiteSpace(dataDirectory)) throw new ArgumentException("未设置工作台数据目录。");
        directory = Path.Combine(Path.GetFullPath(dataDirectory), "prompt-editor");
    }

    public static BuiltinPromptDictionary? ReadBuiltin(string appRoot)
    {
        var path = Path.Combine(appRoot, "anima_webui", "prompt_editor_assets", "manifest.json");
        return File.Exists(path) ? Read<BuiltinPromptDictionary>(path) : null;
    }

    public PromptEditorSettings ReadSettings()
    {
        if (File.Exists(ResetMarker) || !File.Exists(SettingsPath)) return new();
        var value = Read<PromptEditorSettings>(SettingsPath);
        value.Validate();
        return value;
    }

    public IReadOnlyList<PromptDictionaryEntry> Dictionaries()
    {
        if (File.Exists(ResetMarker) || !File.Exists(DictionaryPath)) return [];
        var manifest = Read<Manifest>(DictionaryPath);
        if (manifest.SchemaVersion != 1 || manifest.Dictionaries is null
            || manifest.Dictionaries.Any(d => d is null || !Guid.TryParseExact(d.Id, "N", out _)
                || d.File != $"custom/{d.Id}.json" || d.Kind is not ("tags" or "translations") || d.Count <= 0))
            throw new InvalidDataException("自定义字典清单格式无效。");
        return manifest.Dictionaries;
    }

    public void Save(PromptEditorSettings settings)
    {
        settings.Validate();
        using var writer = BeginWrite();
        Write(SettingsPath, settings);
    }

    public PromptDictionaryEntry Import(string sourcePath, string kind)
    {
        var rows = PromptEditorCsv.Read(sourcePath, kind);
        var id = Guid.NewGuid().ToString("N");
        var entry = new PromptDictionaryEntry(id, Path.GetFileName(sourcePath), $"custom/{id}.json", kind, rows.Count);
        using var writer = BeginWrite();
        var entries = Dictionaries().ToList();
        var custom = Path.Combine(directory, "custom");
        Directory.CreateDirectory(custom);
        RequireOwnedDirectory(custom);
        var path = Path.Combine(custom, id + ".json");
        Write(path, rows);
        try
        {
            entries.Add(entry);
            Write(DictionaryPath, new Manifest(1, entries));
        }
        catch { File.Delete(path); throw; }
        return entry;
    }

    public void Remove(string id)
    {
        using var writer = BeginWrite();
        var entries = Dictionaries().ToList();
        var selected = entries.SingleOrDefault(d => d.Id == id);
        if (selected is null) return;
        entries.Remove(selected);
        Write(DictionaryPath, new Manifest(1, entries));
        DeleteUnused(Path.Combine(directory, selected.File));
    }

    public void RestoreDefaults()
    {
        using var writer = BeginWrite();
        Write(ResetMarker, true);
        FinishReset();
    }

    private FileStream BeginWrite()
    {
        Directory.CreateDirectory(directory);
        RequireOwnedDirectory(directory);
        var custom = Path.Combine(directory, "custom");
        if (Directory.Exists(custom)) RequireOwnedDirectory(custom);
        var writer = new FileStream(Path.Combine(directory, ".writer-lock"), FileMode.OpenOrCreate,
            FileAccess.Write, FileShare.None);
        try
        {
            if (File.Exists(ResetMarker)) FinishReset();
            return writer;
        }
        catch { writer.Dispose(); throw; }
    }

    private static void RequireOwnedDirectory(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("字典目录是重解析点，请检查路径：" + path);
    }

    private void FinishReset()
    {
        // Readers treat the marker as defaults until both atomic replacements have committed.
        Write(SettingsPath, new PromptEditorSettings());
        Write(DictionaryPath, new Manifest(1, []));
        var custom = Path.Combine(directory, "custom");
        if (Directory.Exists(custom))
            foreach (var path in Directory.EnumerateFiles(custom, "*.json"))
                if (Guid.TryParseExact(Path.GetFileNameWithoutExtension(path), "N", out _)) DeleteUnused(path);
        File.Delete(ResetMarker);
    }

    private static void DeleteUnused(string path)
    {
        // An in-flight reader can still own a file on Windows. The active list already excludes it.
        try { File.Delete(path); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private static T Read<T>(string path)
    {
        using var input = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
        return JsonSerializer.Deserialize<T>(input, Json) ?? throw new InvalidDataException("文件内容为空：" + Path.GetFileName(path));
    }

    private static void Write<T>(string path, T value)
    {
        var temporary = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            using (var output = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                JsonSerializer.Serialize(output, value, Json);
                output.Flush(true);
            }
            File.Move(temporary, path, true);
        }
        finally { File.Delete(temporary); }
    }
}
