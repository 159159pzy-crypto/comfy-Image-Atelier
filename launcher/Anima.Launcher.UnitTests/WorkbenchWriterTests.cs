using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class WorkbenchWriterTests : IDisposable
{
    private readonly DirectoryInfo fixture = Directory.CreateTempSubdirectory("paired-write-");
    private readonly string slot = Guid.NewGuid().ToString("N");
    private readonly string library = Guid.NewGuid().ToString("N");
    private readonly string creative = Guid.NewGuid().ToString("N");
    private readonly LauncherConfig config;
    private readonly string current;
    private readonly string managed;
    private string Activation => Path.Combine(managed, slot, "activated");
    private string RootLock => Path.Combine(config.DataDir, ".atelier.lock");
    private static CancellationToken Token => TestContext.Current.CancellationToken;

    public WorkbenchWriterTests()
    {
        config = new() { AppRoot = fixture.FullName, DataDir = Path.Combine(fixture.FullName, "data") };
        File.WriteAllText(Path.Combine(fixture.CreateSubdirectory("anima_webui").FullName, "data_pair.py"), "");
        managed = Path.Combine(config.DataDir, ".atelier-pairs");
        current = Directory.CreateDirectory(Path.Combine(managed, slot, "current")).FullName;
        File.WriteAllText(RootLock, "");
        File.WriteAllText(Path.Combine(current, ".history.sqlite3.atelier"), "v1:" + library);
        File.WriteAllText(Path.Combine(managed, slot, "verification.json"), "{}");
        File.WriteAllText(Activation, JsonSerializer.Serialize(new { slot }));
        Select("current");
    }

    private void Select(string active) => File.WriteAllText(Path.Combine(managed, "pair.json"),
        JsonSerializer.Serialize(new
        {
            format = 1, active, slot, library_id = library, creative_id = creative, verification = new string('a', 64),
            had_history = false, legacy = new { }
        }));

    private string Translations()
    {
        var csv = Path.Combine(fixture.FullName, "tags.csv");
        File.WriteAllText(csv, "tag,zh\nclear_sky,晴空\n");
        return csv;
    }

    [Theory]
    [InlineData("rollback")]
    [InlineData("interrupted")]
    [InlineData("wrong-ticket")]
    [InlineData("missing-lock")]
    [InlineData("truncated-pointer")]
    [InlineData("duplicate-active")]
    [InlineData("unknown-legacy-file")]
    [InlineData("invalid-inactive-digest")]
    public async Task CachedWritersCannotChangeAnInactiveOrUncommittedCopy(string reason)
    {
        var editor = PromptEditorStore.ForWorkbench(config);
        using var assistant = new PromptAssistantClient(config);
        switch (reason)
        {
            case "rollback": Select("legacy"); break;
            case "missing-lock": File.Delete(RootLock); break;
            case "duplicate-active":
            case "unknown-legacy-file":
            case "invalid-inactive-digest":
                var pointer = Path.Combine(managed, "pair.json");
                var state = File.ReadAllText(pointer);
                var broken = reason switch
                {
                    "duplicate-active" => "{\"active\":\"legacy\"," + state[1..],
                    "unknown-legacy-file" => state.Replace("\"legacy\":{}", "\"legacy\":{\"other\":\"" + new string('a', 64) + "\"}"),
                    _ => "{\"inactive_digest\":\"invalid\"," + state[1..],
                };
                Assert.NotEqual(state, broken);
                File.WriteAllText(pointer, broken);
                break;
            case "truncated-pointer":
                File.WriteAllText(Path.Combine(managed, "pair.json"), JsonSerializer.Serialize(
                    new { format = 1, active = "current", slot, library_id = library }));
                break;
            case "interrupted":
                File.Delete(Activation);
                File.WriteAllText(Path.Combine(managed, "preparing.json"), JsonSerializer.Serialize(new { format = 1, slot }));
                break;
            case "wrong-ticket":
                File.WriteAllText(Activation, JsonSerializer.Serialize(new { slot = Guid.NewGuid().ToString("N") }));
                break;
        }
        // The file picker and CSV parser may outlive the active version.
        Assert.Throws<InvalidDataException>(() => editor.Import(Translations(), "translations"));
        Assert.Throws<InvalidDataException>(() => editor.Save(new()));
        Assert.Throws<InvalidDataException>(() => editor.RestoreDefaults());
        Assert.Throws<InvalidDataException>(() => editor.Remove("missing"));
        await Assert.ThrowsAsync<InvalidDataException>(() => assistant.SaveTemplate(null, "test", "sample", "", Token));
        Assert.False(Directory.Exists(Path.Combine(current, "prompt-editor")));
        Assert.False(Directory.Exists(Path.Combine(current, "ai")));
        Assert.Equal(reason != "missing-lock", File.Exists(RootLock));
    }

    [Fact]
    public async Task ReadingAndSavingUnpairedPreferencesNeverLeavesANewServiceLockOrReplacesExistingFiles()
    {
        if (!OperatingSystem.IsWindows()) return;
        var old = config.Clone();
        old.DataDir = Path.Combine(fixture.FullName, "unpaired");
        old.AppRoot = fixture.CreateSubdirectory("old").FullName;
        var editor = PromptEditorStore.ForWorkbench(old);
        using var assistant = new PromptAssistantClient(old);
        Assert.Equal(new PromptEditorSettings(), editor.ReadSettings());
        Assert.Empty(await assistant.Templates(Token));
        Assert.False(Directory.Exists(old.DataDir));

        var serviceLock = Path.Combine(old.DataDir, ".atelier.lock");
        editor.Save(new() { MaxResults = 6 });
        Assert.False(File.Exists(serviceLock));
        await assistant.SaveTemplate(null, "test", "sample", "", Token);
        Assert.False(File.Exists(serviceLock));

        File.WriteAllText(serviceLock, "retain");
        var foreign = Path.Combine(old.DataDir, "ai", "config.json.lock");
        File.WriteAllText(foreign, "unrecognized");
        await Assert.ThrowsAnyAsync<IOException>(() => assistant.SaveTemplate(null, "second", "more", "", Token));
        Assert.Equal("unrecognized", File.ReadAllText(foreign));
        editor.Save(new() { MaxResults = 7 });
        Assert.Equal(7, editor.ReadSettings().MaxResults);
        Assert.Equal("retain", File.ReadAllText(serviceLock));
        Assert.Single(await assistant.Templates(Token));
    }

    [Fact]
    public async Task DesktopWritesRequireTheHandoverByteButNotTheServiceByte()
    {
        if (!OperatingSystem.IsWindows()) return;
        var editor = PromptEditorStore.ForWorkbench(config);
        using var assistant = new PromptAssistantClient(config);
        using var service = new FileStream(RootLock, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite);
        service.Lock(0, 1);
        service.Lock(1, 1);
        Assert.Equal(new PromptEditorSettings(), editor.ReadSettings());
        Assert.Empty(await assistant.Templates(Token));
        Assert.Throws<IOException>(() => editor.Save(new()));
        await Assert.ThrowsAsync<IOException>(() => assistant.SaveTemplate(null, "test", "sample", "", Token));
        Assert.False(Directory.Exists(Path.Combine(current, "prompt-editor")));
        Assert.False(Directory.Exists(Path.Combine(current, "ai")));
        service.Unlock(1, 1);
        var imported = editor.Import(Translations(), "translations");
        Assert.Equal(imported, Assert.Single(editor.Dictionaries()));
        await assistant.SaveTemplate(null, "test", "sample", "", Token);
        Assert.Equal("sample", Assert.Single(await assistant.Templates(Token)).Content);
        service.Lock(1, 1);
        Assert.Equal(0, service.Length);
    }

    public void Dispose() => fixture.Delete(recursive: true);
}
