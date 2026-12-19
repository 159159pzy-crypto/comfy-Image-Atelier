using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class UpdateConfigurationTests : IDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-update-config-");
    private string State => Path.Combine(sandbox.FullName, "state");
    private string Root => sandbox.CreateSubdirectory("existing-environment").FullName;

    public void Dispose() => sandbox.Delete(true);

    [Fact]
    public void LegacyTransactionProtectsExistingEnvironmentAndRetainsOriginalSnapshot()
    {
        var snapshot = new LauncherConfig
        {
            ComfyRoot = Root, Python = Path.Combine(Root, "python.exe"),
            RuntimeRoot = Path.Combine(Root, "runtime"), StartOnLaunch = true, ManagedComfy = true,
            SetupComplete = true, ComfyArguments = ["--lowvram"]
        };
        var original = JsonSerializer.Serialize(snapshot, JsonFile.Options);
        var updated = RuntimePolicies.NormalizeUpdateConfig(snapshot, State);

        Assert.True(updated.ReadOnlyConnection);
        Assert.False(updated.ManagedComfy);
        Assert.False(updated.StartOnLaunch);
        Assert.Equal(Path.Combine(State, "data"), updated.DataDir);
        Assert.Equal(Path.Combine(State, "workbench-runtime"), updated.RuntimeRoot);
        Assert.Equal(snapshot.Python, updated.Python);
        Assert.Equal(snapshot.ComfyRoot, updated.ComfyRoot);
        Assert.Throws<InvalidOperationException>(updated.RequireEnvironmentWrite);
        updated.DataDir = Path.Combine(Root, "nested");
        Assert.Throws<InvalidDataException>(() => ServiceManager.ValidateWorkbenchHandover(updated));
        updated.ComfyArguments.Clear();
        Assert.Equal(original, JsonSerializer.Serialize(snapshot, JsonFile.Options));
        Assert.Empty(Directory.EnumerateFileSystemEntries(Root));
        Assert.False(Directory.Exists(State));
    }

    [Theory]
    [InlineData("repair", false)]
    [InlineData("readOnly", false)]
    [InlineData(null, true)]
    public void UpdateHonorsExplicitChoicesAndUnfinishedFreshInstall(string? choice, bool pending)
    {
        var previous = new LauncherConfig
        {
            ComfyRoot = Root, Python = Path.Combine(Root, "python.exe"), ExternalEnvironmentMode = choice,
            DataDir = Path.Combine(State, "artwork"), PinnedAppRoot = Path.Combine(State, "versions", "older"),
            InstallPending = pending, StartOnLaunch = true
        };
        var updated = RuntimePolicies.NormalizeUpdateConfig(previous, State);
        Assert.Equal(previous.ExternalEnvironmentMode, updated.ExternalEnvironmentMode);
        Assert.Equal(previous.DataDir, updated.DataDir);
        Assert.Equal(previous.PinnedAppRoot, updated.AppRoot);
        Assert.Equal(previous.RuntimeRoot, updated.RuntimeRoot);
        Assert.True(updated.StartOnLaunch);
        Assert.Empty(Directory.EnumerateFileSystemEntries(Root));
    }

    [Fact]
    public void OnlyManagedEnvironmentWithReceiptKeepsItsOriginalAccess()
    {
        var previous = new LauncherConfig { ComfyRoot = Root, ManagedComfy = true, StartOnLaunch = true };
        var file = Path.Combine(Root, ".anima-revision.json");
        JsonFile.Write(file, new Repository("ComfyUI", "https://example.org", new string('a', 40), []));
        var managed = RuntimePolicies.NormalizeUpdateConfig(previous, State);
        Assert.True(managed.ManagedComfy);
        Assert.True(managed.StartOnLaunch);
        Assert.Null(managed.ExternalEnvironmentMode);
        File.WriteAllText(file, "{}");
        Assert.True(RuntimePolicies.NormalizeUpdateConfig(previous, State).ReadOnlyConnection);
    }

    [Fact]
    public void ApplicationAndInstallerRejectTheSameUnusableConfig()
    {
        var previous = new LauncherConfig { SchemaVersion = 99 };
        Assert.Throws<InvalidDataException>(() => RuntimePolicies.NormalizeUpdateConfig(previous, State));
        Assert.Equal(99, previous.SchemaVersion);
        Assert.False(Directory.Exists(State));
    }
}
