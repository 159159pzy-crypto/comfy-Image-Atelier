using System.Diagnostics;
using System.Text.Json;
using Anima.Launcher.Core;

internal static class ProcessRecoveryTests
{
    public static int Run(string work)
    {
        // Only observe this fixture's own identity. Never send a service request or stop a process.
        using var current = Process.GetCurrentProcess();
        var web = new OwnedProcess(current.Id, current.StartTime.ToUniversalTime().Ticks,
            current.MainModule!.FileName, "WebUI", "fixture-token");
        var backend = web with { Role = "ComfyUI", ShutdownToken = null };
        var passed = 0;
        string Row(OwnedProcess item) => JsonSerializer.Serialize(item, JsonFile.Options);

        void Check(string name, string rows, OwnedProcess? expected = null)
        {
            var state = Directory.CreateDirectory(Path.Combine(work, "owner-recovery", name)).FullName;
            var path = Path.Combine(state, "processes.json");
            var json = "[" + rows + "]";
            File.WriteAllText(path, json);
            var manager = new ServiceManager(state, _ => { });
            manager.RecoverOwned();
            var recovered = manager.RunningOwned();
            if (expected is null ? recovered.Length != 0 : recovered.Length != 1 || recovered[0] != expected)
                throw new IOException($"Unexpected process ownership after {name}: {string.Join(", ", recovered.Select(r => r.Role))}");
            var evidence = Directory.GetFiles(state, "processes.json*").Single();
            if (File.ReadAllText(evidence) != json) throw new IOException($"Recovery lost the original record after {name}");
            Console.WriteLine($"PASS: {name}");
            passed++;
        }

        Check("duplicate-role", Row(backend).Insert(1, "\"role\":\"WebUI\","));
        Check("duplicate-role-case", Row(backend).Insert(1, "\"ROLE\":\"WebUI\","));
        Check("duplicate-token-case", Row(web).Insert(1, "\"ShutdownToken\":\"another\","));
        Check("role-conflict-backend-first", Row(backend) + "," + Row(web));
        Check("role-conflict-web-first", Row(web) + "," + Row(backend));
        Check("backend-with-workbench-token", Row(web with { Role = "ComfyUI" }));
        Check("token-conflict", Row(web) + "," + Row(web with { ShutdownToken = "replacement" }));
        Check("executable-conflict", Row(backend) + "," + Row(backend with { Executable = "other.exe" }));
        var binding = new LaunchOnlyBinding(work, 8188, 8190, work, work, ["main.py"]);
        Check("wrong-role-for-binding", Row(web with { LaunchOnly = binding }));
        Check("launch-only-erased", Row(backend) + "," + Row(backend with { LaunchOnly = binding }));
        Check("launch-only-fields-conflict", Row(backend with { LaunchOnly = binding }) + ","
            + Row(backend with { LaunchOnly = binding with { Arguments = ["different.py"] } }));

        string Legacy(string role) => JsonSerializer.Serialize(new { web.Pid, web.StartTimeUtcTicks, web.Executable, Role = role });
        Check("legacy-backend", Legacy("ComfyUI"), backend);
        Check("legacy-web", Legacy("WebUI"), web with { ShutdownToken = null });
        Check("equivalent-rows", Row(web) + "," + Row(web), web);
        var stale = web with { StartTimeUtcTicks = web.StartTimeUtcTicks - 1 };
        Check("other-corrupt-or-stale-rows", "null,{}," + Row(stale) + "," + Row(stale with { Role = "ComfyUI" })
            + "," + Row(web), web);
        return passed;
    }
}
