using System.Text;
using Anima.Launcher.Core;

internal static class ServiceLogConsumerTests
{
    public static async Task<int> Run(string work)
    {
        var state = Directory.CreateDirectory(Path.Combine(work, "service-log-consumers-" + Guid.NewGuid().ToString("N"))).FullName;
        var regular = Directory.CreateDirectory(Path.Combine(state, "logs")).FullName;
        var alternate = Directory.CreateDirectory(Path.Combine(state, "service-logs")).FullName;
        var fallback = Path.Combine(alternate, "ComfyUI.log");
        var node = Path.Combine(state, "custom_nodes", "Selected");
        var entry = new NodeUpdateEntry("Selected", node, "", "", "", "", true, "");
        var manager = new ServiceManager(state, _ => { });
        int passed = 0;
        void Check(bool result, string message)
        {
            if (!result) throw new Exception("FAIL: " + message);
            Console.WriteLine("PASS: " + message);
            passed++;
        }
        Check(manager.GetLogDirectories().SequenceEqual([regular]), "legacy state with no service receipt opens the original log directory");
        void Save(string role, string path) =>
            JsonFile.Write(Path.Combine(state, "last-" + role + "-log.json"), new ServiceLogSession(path, 0));
        Save("ComfyUI", fallback);
        Save("WebUI", Path.Combine(alternate, "WebUI.log"));
        Check(manager.GetLogDirectories().SequenceEqual([regular, alternate]), "two services in one alternate directory open it only once alongside the launcher directory");
        Directory.Delete(regular);
        Check(manager.GetLogDirectories().SequenceEqual([alternate]), "an unavailable original directory still opens the service logs");
        Save("ComfyUI", Path.Combine(state, "unknown", "ComfyUI.log"));
        Save("WebUI", Path.Combine(state, "unknown", "WebUI.log"));
        Check(manager.GetLogDirectories().Count == 0, "invalid service receipts cannot open unrelated directories");

        var failure = $"   0.2 seconds (IMPORT FAILED): {node}\n";
        await File.WriteAllTextAsync(fallback, failure, new UTF8Encoding(false));
        var session = new ServiceLogSession(fallback, new FileInfo(fallback).Length);
        await File.AppendAllTextAsync(fallback, failure.Replace("Selected", "Selected-Extras") + "Starting server\n");
        await NodeUpdateCoordinator.VerifyStartupLogAsync(session, [entry], default);
        Check(true, "an old failure and a new failure in a similarly named node cannot reject a successful startup");
        await File.AppendAllTextAsync(fallback, failure.Replace('\\', '/'));
        try
        {
            await NodeUpdateCoordinator.VerifyStartupLogAsync(session, [entry], default);
            throw new Exception("FAIL: missed selected node import failure");
        }
        catch (InvalidOperationException error)
        { Check(error.Message.Contains(entry.Name) && error.Message.Contains(fallback), "a new import failure reports the selected node and actual fallback log"); }

        using (var writer = new FileStream(fallback, FileMode.Open, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete,
                   4096, FileOptions.DeleteOnClose))
        {
            await NodeUpdateCoordinator.VerifyStartupLogAsync(session, [entry with { CanUpdate = false }], default);
            Check(true, "verification coexists with an active writer that also has delete access");
        }
        try
        {
            await NodeUpdateCoordinator.VerifyStartupLogAsync(session, [entry], default);
            throw new Exception("FAIL: missing log silently passed verification");
        }
        catch (FileNotFoundException) { Check(true, "a missing startup log cannot mark node updates verified"); }
        await File.WriteAllTextAsync(fallback, "changed");
        try
        {
            await NodeUpdateCoordinator.VerifyStartupLogAsync(session, [entry], default);
            throw new Exception("FAIL: truncated log silently passed verification");
        }
        catch (IOException) { Check(true, "a log truncated before the recorded startup offset cannot mark node updates verified"); }
        return passed;
    }
}
