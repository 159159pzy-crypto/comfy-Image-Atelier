using System.Collections.Concurrent;
using System.Text.Json;

namespace Anima.Launcher.Core;

public sealed record ServiceLogSession(string Path, long StartOffset);

public sealed partial class ServiceManager
{
    private readonly ConcurrentDictionary<string, ServiceLogSession> lastServiceLogs = new();
    private sealed record ServiceBootstrapResult(int Pid, string? Path, long StartOffset, string[] OpenErrors, string? StartError);

    // Resolve and open the log inside the bootstrap so the exact same writable handle
    // is inherited by both child streams. Only log operations participate in fallback.
    private const string ServiceBootstrap = """
import json, os, subprocess, sys

paths, argv, cwd = json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3]
result = {"pid": 0, "path": None, "startOffset": 0, "openErrors": [], "startError": None}
for index, path in enumerate(paths):
    stream = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if index < 3:
            try:
                size = os.stat(path).st_size
            except FileNotFoundError:
                size = 0
            if size > 10 * 1024 * 1024 and os.path.isfile(path):
                os.replace(path, path + ".previous")
        stream = open(path, "ab" if index < 3 else "xb", buffering=0)
        offset = stream.seek(0, os.SEEK_END)
    except OSError as error:
        if stream is not None:
            stream.close()
        result["openErrors"].append(path + " (" + str(error) + ")")
        continue
    result.update(path=path, startOffset=offset)
    with stream:
        try:
            child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, creationflags=0x08000000)
            result["pid"] = child.pid
        except OSError as error:
            result["startError"] = str(error)
    break
print(json.dumps(result, ensure_ascii=True))
""";

    private static string[] ServiceLogCandidates(string stateDirectory, string role)
    {
        if (role is not ("ComfyUI" or "WebUI")) throw new ArgumentException("未知服务：" + role, nameof(role));
        var root = Path.GetFullPath(stateDirectory);
        var logs = Path.Combine(root, "logs");
        var alternate = Path.Combine(root, "service-logs");
        var unique = role + "." + Guid.NewGuid().ToString("N") + ".log";
        return [Path.Combine(logs, role + ".log"), Path.Combine(logs, role + ".fallback.log"),
            Path.Combine(alternate, role + ".log"), Path.Combine(logs, unique), Path.Combine(alternate, unique)];
    }

    private static string ServiceLogRecordPath(string stateDirectory, string role) =>
        Path.Combine(stateDirectory, "last-" + role + "-log.json");

    public ServiceLogSession? GetLastServiceLog(string role) =>
        lastServiceLogs.TryGetValue(role, out var session) ? session : ReadLastServiceLog(stateDir, role);

    public IReadOnlyList<string> GetLogDirectories()
    {
        var directories = new List<string> { Path.Combine(stateDir, "logs") };
        foreach (var role in new[] { "ComfyUI", "WebUI" })
            if (GetLastServiceLog(role) is { } session)
                directories.Add(Path.GetDirectoryName(session.Path)!);
        return directories.Where(Directory.Exists).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
    }

    public static ServiceLogSession? ReadLastServiceLog(string stateDirectory, string role)
    {
        var paths = ServiceLogCandidates(stateDirectory, role);
        try
        {
            var session = JsonFile.Read<ServiceLogSession>(ServiceLogRecordPath(stateDirectory, role));
            if (session.StartOffset < 0 || string.IsNullOrWhiteSpace(session.Path) || !Path.IsPathFullyQualified(session.Path)) return null;
            var full = Path.GetFullPath(session.Path);
            if (paths.Take(3).Contains(full, StringComparer.OrdinalIgnoreCase)) return session;
            var parts = Path.GetFileName(full).Split('.');
            if (parts.Length == 3 && parts[0] == role && Guid.TryParseExact(parts[1], "N", out _) && parts[2] == "log"
                && paths.Skip(3).Any(path => string.Equals(Path.GetDirectoryName(full), Path.GetDirectoryName(path), StringComparison.OrdinalIgnoreCase))) return session;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException or ArgumentException or InvalidDataException) { }
        return null;
    }

    private void RecordServiceLog(string role, ServiceLogSession session)
    {
        lastServiceLogs[role] = session;
        var record = ServiceLogRecordPath(stateDir, role);
        var temporary = record + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            File.WriteAllText(temporary, JsonSerializer.Serialize(session, JsonFile.Options));
            File.Move(temporary, record, true);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            log($"无法保存 {role} 本次日志位置：{error.Message}。日志：{session.Path}");
        }
        finally
        {
            try { File.Delete(temporary); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        }
    }
}
