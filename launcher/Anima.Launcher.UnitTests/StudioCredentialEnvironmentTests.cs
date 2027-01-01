using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class StudioCredentialEnvironmentTests
{
    [Fact]
    public void ExportTokenIsScopedToTheStudioProcessEnvironment()
    {
        var environment = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
        {
            ["PYTHONNOUSERSITE"] = "1",
        };

        StudioCredentialEnvironment.Bind(environment, "new-local-token");

        Assert.Equal("1", environment["PYTHONNOUSERSITE"]);
        Assert.Equal("new-local-token", environment[StudioCredentialEnvironment.ExportTokenVariable]);
        StudioCredentialEnvironment.Bind(environment, null);
        Assert.False(environment.ContainsKey(StudioCredentialEnvironment.ExportTokenVariable));
    }

    [Fact]
    public void WhitespaceTokenIsOmitted()
    {
        var environment = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        StudioCredentialEnvironment.Bind(environment, "  \t ");
        Assert.False(environment.ContainsKey(StudioCredentialEnvironment.ExportTokenVariable));
    }
}
