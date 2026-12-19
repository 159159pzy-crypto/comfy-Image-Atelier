using System.IO.Compression;
using System.Security.Cryptography;
using Anima.Launcher.Core;

internal static class StagingRecoveryTests
{
    public static async Task<int> Run(string work)
    {
        var root = Directory.CreateDirectory(Path.Combine(work, "staging")).FullName;
        var archive = Path.Combine(root, "fixture.zip");
        using (var zip = ZipFile.Open(archive, ZipArchiveMode.Create))
        using (var writer = new StreamWriter(zip.CreateEntry("run.py").Open())) writer.Write("verified text fixture");
        var hash = Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(archive))).ToLowerInvariant();
        var tool = new Artifact("fixture", "https://example.invalid", new FileInfo(archive).Length, hash, "run.py");
        var app = Path.Combine(root, "app-" + hash[..16]);
        var target = ToolInstallation.DirectoryFor(root, tool);
        foreach (var path in new[] { app, target })
        {
            var stale = Path.GetFullPath(path + ".extracting");
            if (!stale.StartsWith(root + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase) || Path.Exists(stale))
                throw new IOException("Expected a new private staging fixture.");
            Directory.CreateDirectory(stale);
            File.WriteAllText(Path.Combine(stale, "run.py"), "old copy");
            File.WriteAllText(Path.Combine(stale, "notes.txt"), "private notes");
        }
        var broken = Path.Combine(root, "broken.zip");
        File.WriteAllText(broken, "interrupted download");
        try
        {
            BundledResourceRepair.EnsureWorkbench(broken, app, Path.Combine(root, "backups"), _ => { });
            throw new IOException("An incomplete archive was accepted.");
        }
        catch (InvalidDataException) when (!Directory.Exists(app)) { }
        BundledResourceRepair.EnsureWorkbench(archive, app, Path.Combine(root, "backups"), _ => { });
        await ToolInstallation.InstallVerifiedArchive(root, tool, archive, default);
        if (!ToolInstallation.IsReady(root, tool)) throw new IOException("Published tool is incomplete.");
        var lost = new List<string>();
        foreach (var path in new[] { app, target })
        {
            if (File.ReadAllText(Path.Combine(path, "run.py")) != "verified text fixture"
                || File.Exists(Path.Combine(path, "notes.txt"))) throw new IOException("An unowned file entered a published tree.");
            var stale = path + ".extracting";
            if (!File.Exists(Path.Combine(stale, "notes.txt")) || File.ReadAllText(Path.Combine(stale, "notes.txt")) != "private notes"
                || File.ReadAllText(Path.Combine(stale, "run.py")) != "old copy")
                lost.Add(path == app ? "workbench" : "tool");
        }
        if (lost.Count > 0) throw new IOException("Replaced unrelated staging data: " + string.Join(", ", lost));
        return 3;
    }
}
