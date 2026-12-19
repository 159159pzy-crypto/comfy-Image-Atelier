using System.Text.Json;
using System.Text.Json.Nodes;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

/// <summary>Exercise the same health decoder used for process reuse and ownership checks.</summary>
public sealed class WorkbenchHealthTests : IDisposable
{
    private readonly DirectoryInfo fixture = Directory.CreateTempSubdirectory("health-");
    private readonly string library = Guid.NewGuid().ToString("N");
    private readonly string creative = Guid.NewGuid().ToString("N");
    private readonly string slot = Guid.NewGuid().ToString("N");
    private readonly LauncherConfig config;
    private readonly string current;
    private readonly JsonObject health;

    public WorkbenchHealthTests()
    {
        config = new LauncherConfig
        {
            AppRoot = Path.Combine(fixture.FullName, "app"),
            DataDir = Path.Combine(fixture.FullName, "workspace"),
        };
        var code = Directory.CreateDirectory(Path.Combine(config.AppRoot, "anima_webui"));
        File.WriteAllText(Path.Combine(code.FullName, "generation_environment.py"), "");
        File.WriteAllText(Path.Combine(code.FullName, "data_pair.py"), "");
        var managed = Path.Combine(config.DataDir, ".atelier-pairs");
        current = Directory.CreateDirectory(Path.Combine(managed, slot, "current")).FullName;
        File.WriteAllText(Path.Combine(managed, "pair.json"), JsonSerializer.Serialize(new
        {
            format = 1, active = "current", slot, library_id = library, creative_id = creative,
        }));
        File.WriteAllText(Path.Combine(managed, slot, "activated"), JsonSerializer.Serialize(new { slot }));
        File.WriteAllText(Path.Combine(current, ".history.sqlite3.atelier"), $"v1:{library}");
        File.WriteAllBytes(Path.Combine(current, "creative.sqlite3"), [1]);
        File.WriteAllText(Path.Combine(current, ".creative.sqlite3.atelier"), $"v1:{library}:{creative}");
        health = JsonSerializer.SerializeToNode(new
        {
            app = "anima-random-studio", app_dir = config.AppRoot, data_dir = config.DataDir,
            comfy_url = config.ComfyUrl, active_data_dir = current, data_format = 1,
            pid = 555, python_executable = Path.Combine(fixture.FullName, "python.exe"),
            instance_id = Guid.NewGuid().ToString("N"), library_id = library, creative_id = creative,
            local_only = true, environment_id = (string?)null, idle_shutdown_supported = true,
            capabilities = new
            {
                local_read = true, local_write = true, creative_read = true, creative_write = true,
                environment_reachable = false, generate = false, idle_shutdown = true,
            },
        })!.AsObject();
    }

    private bool Matches() => ServiceManager.IsOurWebUi(JsonSerializer.SerializeToElement(health), config);

    [Fact]
    public void BusyAndIdleAreStatesOfTheSameInstance()
    {
        Assert.True(Matches());
        health["capabilities"]!["idle_shutdown"] = false;
        Assert.True(Matches());
        health["idle_shutdown_supported"] = false;
        Assert.True(Matches());
        health["capabilities"]!["idle_shutdown"] = true;
        Assert.False(Matches());
        health["capabilities"]!["idle_shutdown"] = false;
        health.Remove("idle_shutdown_supported");
        Assert.False(Matches());
    }

    [Fact]
    public void HistoryProofSupportsOlderServersButRejectsContradictoryCreativeIds()
    {
        health["creative_id"] = Guid.NewGuid().ToString("N");
        Assert.False(Matches());
        health.Remove("creative_id");
        Assert.True(Matches());
        health.Remove("library_id");
        Assert.False(Matches());
    }

    [Fact]
    public void HealthyHistoryIsSufficientWhenCreativeIsUnavailableAndReportedAsSuch()
    {
        health["creative_id"] = null;
        Assert.False(Matches());
        health["capabilities"]!["creative_read"] = false;
        Assert.False(Matches());
        health["capabilities"]!["creative_write"] = false;
        File.Delete(Path.Combine(current, ".creative.sqlite3.atelier"));
        Assert.True(Matches());
    }

    private void LoseHistory()
    {
        File.Delete(Path.Combine(current, ".history.sqlite3.atelier"));
        health["library_id"] = null;
        health["capabilities"]!["local_read"] = false;
        health["capabilities"]!["local_write"] = false;
    }

    [Fact]
    public void VerifiedCreativeLibraryRemainsRecognizableIfHistoryIsUnavailable()
    {
        LoseHistory();
        Assert.True(Matches());
        health["capabilities"]!["creative_write"] = false;
        health["capabilities"]!["idle_shutdown"] = false;
        Assert.True(Matches());
        File.WriteAllText(Path.Combine(current, ".history.sqlite3.atelier"), $"v1:{Guid.NewGuid():N}");
        Assert.True(Matches());
        health["library_id"] = library;
        Assert.False(Matches());
    }

    [Theory]
    [InlineData("library")]
    [InlineData("creative")]
    [InlineData("read")]
    [InlineData("write")]
    [InlineData("generate")]
    [InlineData("creative-read")]
    [InlineData("creative-id")]
    [InlineData("wrong-dir")]
    [InlineData("activation")]
    [InlineData("missing")]
    [InlineData("no-db")]
    [InlineData("different-slot")]
    [InlineData("pointer")]
    [InlineData("missing-history-field")]
    public void MissingHistoryDoesNotAuthorizeAnUnprovenInstance(string defect)
    {
        LoseHistory();
        var marker = Path.Combine(current, ".creative.sqlite3.atelier");
        switch (defect)
        {
            case "library": File.WriteAllText(marker, $"v1:{Guid.NewGuid():N}:{creative}"); break;
            case "creative": File.WriteAllText(marker, $"v1:{library}:{Guid.NewGuid():N}"); break;
            case "read": health["capabilities"]!["local_read"] = true; break;
            case "write": health["capabilities"]!["local_write"] = true; break;
            case "generate": health["capabilities"]!["generate"] = true; break;
            case "creative-read": health["capabilities"]!["creative_read"] = false; break;
            case "creative-id": health["creative_id"] = Guid.NewGuid().ToString("N"); break;
            case "wrong-dir": health["active_data_dir"] = config.DataDir; break;
            case "activation": File.WriteAllText(Path.Combine(Path.GetDirectoryName(current)!, "activated"), "{}"); break;
            case "missing": health.Remove("creative_id"); break;
            case "no-db": File.Delete(Path.Combine(current, "creative.sqlite3")); break;
            case "different-slot":
                File.WriteAllText(Path.Combine(Path.GetDirectoryName(current)!, "activated"),
                    JsonSerializer.Serialize(new { slot = Guid.NewGuid().ToString("N") }));
                break;
            case "pointer":
                File.WriteAllText(Path.Combine(config.DataDir, ".atelier-pairs", "pair.json"),
                    JsonSerializer.Serialize(new { format = 1, active = "current", slot, library_id = library,
                        creative_id = Guid.NewGuid().ToString("N") }));
                break;
            case "missing-history-field": health.Remove("library_id"); break;
        }
        Assert.False(Matches());
    }

    public void Dispose() => fixture.Delete(recursive: true);
}
