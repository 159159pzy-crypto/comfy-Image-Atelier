using System.Text.Json;
using Anima.Launcher.Core;

internal static class JsonFileTests
{
    private sealed record Entry(int SchemaVersion, int Number, string Content);

    public static async Task<int> Run(string work)
    {
        var directory = Path.Combine(work, "json-records");
        Directory.CreateDirectory(directory);
        var record = Path.Combine(directory, "checkpoint.json");
        var first = new Entry(1, 1, new string('a', 8192));
        var second = new Entry(1, 2, new string('b', 8192));
        var count = 0;
        void Check(bool condition, string message)
        {
            if (!condition) throw new Exception(message);
            Console.WriteLine("PASS: " + message);
            count++;
        }

        JsonFile.WriteRecoverable(record, first);
        JsonFile.WriteRecoverable(record, second);
        Check(JsonFile.Read<Entry>(record) == second && JsonFile.Read<Entry>(JsonFile.PreviousPath(record)) == first,
            "recoverable writes retain the previous committed record");

        if (OperatingSystem.IsWindows())
        {
            using var locked = File.Open(record, FileMode.Open, FileAccess.Read, FileShare.Read);
            try { JsonFile.WriteRecoverable(record, first); throw new Exception("Locked file was replaced."); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
            Check(JsonFile.Read<Entry>(record) == second && JsonFile.Read<Entry>(JsonFile.PreviousPath(record)) == first,
                "a blocked atomic replacement preserves both committed versions");
        }

        File.WriteAllText(record, "{truncated");
        var restored = JsonFile.ReadRecoverable<Entry>(record, null, out var rejected);
        Check(restored == first && JsonFile.Read<Entry>(record) == first && rejected is not null
            && File.ReadAllText(rejected) == "{truncated", "a corrupt record is preserved and restored from the valid previous version");

        var changes = Enumerable.Range(1, 12).Select(index => new Entry(1, index, new string((char)('a' + index), 4096))).ToArray();
        var readersOverlap = Task.Run(async () =>
        {
            for (var index = 0; index < 120; index++)
            {
                var found = JsonFile.Read<Entry>(record);
                if (found != first && !changes.Contains(found)) throw new Exception("Observed partial record.");
                await Task.Yield();
            }
        });
        await Task.WhenAll(changes.Select(change => Task.Run(() => JsonFile.WriteRecoverable(record, change))).Append(readersOverlap));
        Check(changes.Contains(JsonFile.Read<Entry>(record)) && changes.Contains(JsonFile.Read<Entry>(JsonFile.PreviousPath(record)))
            && !Directory.EnumerateFiles(directory, ".anima-json-*.tmp").Any(), "concurrent reads and writes expose only complete snapshots");

        var configPath = Path.Combine(directory, "launcher.json");
        var config = new LauncherConfig { ComfyRoot = @"F:\模型 目录\ComfyUI", Theme = "dark", ComfyPort = 18088 };
        ConfigurationRecovery.Write(configPath, config);
        config.Theme = "light";
        ConfigurationRecovery.Write(configPath, config);
        File.WriteAllText(configPath, "{}");
        var emptyRecovered = ConfigurationRecovery.Read(configPath, out var emptyCopy, out _);
        Check(emptyRecovered.ComfyRoot == config.ComfyRoot && emptyCopy is not null && File.ReadAllText(emptyCopy) == "{}",
            "an empty configuration restores the existing environment from the previous copy");
        const string partial = """{"comfyRoot":"F:/模型 目录/ComfyUI","theme":"dark","pipIndex":null,"comfyPort":18089}""";
        File.WriteAllText(configPath, partial);
        var current = ConfigurationRecovery.Read(configPath, out var corruptCopy, out var fields);
        Check(current.ComfyRoot == "F:/模型 目录/ComfyUI" && current.Theme == "dark" && current.ComfyPort == 18089
            && fields.SequenceEqual(new[] { "pipIndex" }) && corruptCopy is not null && File.ReadAllText(corruptCopy) == partial,
            "repairing an invalid configuration field keeps newer independent settings and the original bytes");

        var pathLost = ConfigurationRecovery.Recover("""{"comfyRoot":"F:/模型 目录/ComfyUI","managedComfy":true,"python":null,"setupComplete":true,"startOnLaunch":true}""", out _);
        Check(!pathLost.SetupComplete && !pathLost.StartOnLaunch && pathLost.ComfyRoot.Length != 0,
            "losing the interpreter setting requires review while preserving the environment path");

        const string future = """{"schemaVersion":100,"theme":"dark"}""";
        File.WriteAllText(configPath, future);
        try { _ = ConfigurationRecovery.Read(configPath, out _, out _); throw new Exception("Future schema was accepted."); }
        catch (NotSupportedException) { }
        Check(File.ReadAllText(configPath) == future, "a future configuration schema is kept intact for the compatible launcher");

        File.Delete(configPath);
        Check(ConfigurationRecovery.Read(configPath, out var missingCopy, out _).ComfyRoot == config.ComfyRoot
            && missingCopy == JsonFile.PreviousPath(configPath), "a missing active configuration can be restored from its committed previous copy");
        var beforeUpdate = JsonFile.CaptureCopies(configPath);
        ConfigurationRecovery.Write(configPath, new LauncherConfig { ComfyRoot = "candidate-only" });
        JsonFile.RestoreCopies(configPath, beforeUpdate.Current, beforeUpdate.Previous);
        Check(JsonFile.CaptureCopies(configPath) == beforeUpdate, "software rollback reinstates both exact original configuration records");
        JsonFile.RestoreCopies(configPath, null, null);
        Check(JsonFile.CaptureCopies(configPath) == (null, null)
            && Directory.EnumerateFiles(directory, "launcher.json*.rollback-*").Count() == 2,
            "rolling back to unconfigured retires both candidate copies so startup cannot restore them");
        const string encoded = """{"token":"secret 1","Authorization":"Bearer secret 2","proxy_password":"secret 3"}""";
        var shareable = new EnvironmentDiagnosisReport("test", "fixture", "受管环境", [new("TEST", "诊断", DiagnosticStatus.Warning,
            encoded + "\nAuthorization: Bearer secret4\n--api-key \"secret 5\"\nhttps://user:secret6@example.com/path?token=secret7", "")]).ToShareableText();
        Check(!shareable.Contains("secret", StringComparison.Ordinal) && shareable.Contains("example.com/path") && shareable.Contains("[TEST]"),
            "shareable diagnostics redact JSON, headers, CLI secrets and proxy credentials");
        return count;
    }
}
