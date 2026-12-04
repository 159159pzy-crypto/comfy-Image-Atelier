using System.Text;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class PromptEditorTests
{
    public static int Run(string work)
    {
        var count = 0;
        void Check(bool ok, string name) { if (!ok) throw new Exception(name); count++; }
        var data = Path.Combine(work, "editor-data");
        var store = new PromptEditorStore(data);
        var settings = store.ReadSettings();
        Check(settings == new PromptEditorSettings() && settings.Models == new PromptEditorModels()
            && settings.MaxResults == 5 && settings.Models.MossImage && !settings.Models.Krea2, "offline defaults");
        Check(!Directory.Exists(data), "reading defaults needs no writes");
        var changed = settings with { MaxResults = 12, Models = new() { Anima = false, Krea2 = true }, WeightStep = 0.25m };
        store.Save(changed);
        Check(new PromptEditorStore(data).ReadSettings() == changed, "preferences survive restart");
        var dir = Path.Combine(data, "prompt-editor");
        using var saved = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(dir, "settings.json")));
        Check(saved.RootElement.GetProperty("models").GetProperty("moss_image").GetBoolean()
            && saved.RootElement.GetProperty("weight_step").GetDecimal() == 0.25m, "workbench JSON spelling");

        var tags = Path.Combine(work, "my-tags.csv");
        File.WriteAllText(tags, "blue_sky,0,224,\"azure_sky,clear_sky\"\nmoonlight,0,80,\n", new UTF8Encoding(true));
        var first = store.Import(tags, "tags");
        using var rows = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(dir, first.File)));
        Check(first.Count == 2 && rows.RootElement[0].GetProperty("aliases")[1].GetString() == "clear_sky"
            && rows.RootElement[0].GetProperty("category").GetInt32() == 0, "legacy tagcomplete CSV, BOM, quoted aliases");
        var translations = Path.Combine(work, "translations.csv");
        File.WriteAllText(translations, "tag,zh\nclear_sky,晴空\n");
        var second = store.Import(translations, "translations");
        Check(store.Dictionaries().Select(d => d.Id).SequenceEqual([first.Id, second.Id]), "overlay order");
        using var translated = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(dir, second.File)));
        Check(!translated.RootElement[0].TryGetProperty("category", out _)
            && translated.RootElement[0].GetProperty("zh").GetString() == "晴空", "translation overlay owns only its supplied fields");
        File.WriteAllText(translations, "tag,zh\ncloud,云\nlake,\"水湖\n");
        var listBefore = File.ReadAllBytes(Path.Combine(dir, "dictionaries.json"));
        try { store.Import(translations, "translations"); throw new Exception("invalid file was accepted"); }
        catch (InvalidDataException ex) { Check(ex.Message.Contains("第 3 行"), "invalid CSV reports source line"); }
        Check(File.ReadAllBytes(Path.Combine(dir, "dictionaries.json")).SequenceEqual(listBefore)
            && Directory.GetFiles(Path.Combine(dir, "custom")).Length == 2, "late malformed row leaves active version untouched");
        var namedTags = Path.Combine(work, "named-tags.csv");
        var shortTags = Path.Combine(work, "short-tags.csv");
        File.WriteAllText(shortTags, "moonlight,0\nsky,0,4,sky|pattern\n");
        var twoColumns = store.Import(shortTags, "tags");
        using var shortRows = JsonDocument.Parse(File.ReadAllBytes(Path.Combine(dir, twoColumns.File)));
        Check(twoColumns.Count == 2 && shortRows.RootElement[1].GetProperty("aliases")[0].GetString() == "sky|pattern",
            "optional trailing TagComplete columns and literal alias punctuation");
        store.Remove(twoColumns.Id);
        File.WriteAllText(namedTags, "name,category,post_count,cn_name\nblue_sky,0,41,蓝天\n");
        var third = store.Import(namedTags, "tags");
        Check(third.Count == 1 && store.Dictionaries().Count == 3, "header columns");
        store.Remove(third.Id);
        Check(store.Dictionaries().Last() == second && !File.Exists(Path.Combine(dir, third.File))
            && File.Exists(namedTags), "removal preserves source CSV and earlier overlays");
        // Simulate termination between committing the dictionary list and the settings file.
        File.WriteAllText(Path.Combine(dir, ".reset-pending"), "true");
        Check(store.Dictionaries().Count == 0 && store.ReadSettings() == new PromptEditorSettings(), "interrupted reset is read consistently");
        store.Save(changed);
        Check(store.Dictionaries().Count == 0 && store.ReadSettings() == changed && !File.Exists(Path.Combine(dir, ".reset-pending")),
            "next writer completes interrupted reset before saving");
        store.Import(tags, "tags");
        store.RestoreDefaults();
        Check(store.ReadSettings() == settings && store.Dictionaries().Count == 0 && File.Exists(tags) && File.Exists(translations),
            "reset covers settings and the active dictionaries, preserving original files");
        return count;
    }
}
