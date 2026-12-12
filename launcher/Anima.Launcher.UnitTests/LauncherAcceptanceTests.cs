using System.Diagnostics;
using Xunit;

namespace Anima.Launcher.UnitTests;

/// <summary>
/// Run the original Windows acceptance code in its own apphost. Several fixtures relaunch themselves,
/// deliberately crash, or replace the executable. The xUnit testhost must never be that executable.
/// </summary>
[Trait("Category", "WindowsAcceptance")]
public sealed class LauncherAcceptanceTests(ITestOutputHelper output)
{
    [Theory]
    [InlineData("core")]
    [InlineData("runtime")]
    [InlineData("dependencies")]
    [InlineData("versions")]
    [InlineData("nodes")]
    [InlineData("onboarding")]
    [InlineData("downloads")]
    [InlineData("network")]
    [InlineData("services")]
    [InlineData("updates")]
    public Task LauncherWorkflows(string group) => RunAsync("--fixture-group", group);

    [Theory]
    [InlineData("--cache-only")]
    [InlineData("--presentation-only")]
    [InlineData("--native-process-only")]
    [InlineData("--runtime-artifacts-only")]
    [InlineData("--forbidden-compat-only")]
    [InlineData("--download-crash-only")]
    [InlineData("--onboarding-five-pauses")]
    public Task AdditionalWindowsFixtures(string option) => RunAsync(option);

    private async Task RunAsync(params string[] arguments)
    {
        var token = TestContext.Current.CancellationToken;
        var path = Path.Combine(AppContext.BaseDirectory, "launcher-fixture.txt");
        var target = await File.ReadAllLinesAsync(path, token);
        Assert.Equal(2, target.Length);
        var app = Path.ChangeExtension(target[0], ".exe");
        Assert.True(File.Exists(app), "Missing test apphost. Build Anima.Launcher.UnitTests with project references.");
        Assert.True(File.Exists(Path.Combine(target[1], "launcher", "Anima.Launcher.slnx")));
        var start = new ProcessStartInfo(app)
        {
            WorkingDirectory = target[1],
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        foreach (var argument in arguments) start.ArgumentList.Add(argument);
        using var child = Process.Start(start) ?? throw new IOException("Unable to start the launcher test fixture.");
        var stdout = child.StandardOutput.ReadToEndAsync(token);
        var stderr = child.StandardError.ReadToEndAsync(token);
        try
        {
            await child.WaitForExitAsync(token).WaitAsync(TimeSpan.FromMinutes(20), token);
        }
        finally
        {
            if (!child.HasExited)
            {
                child.Kill(entireProcessTree: true);
                await child.WaitForExitAsync(CancellationToken.None);
            }
        }
        var captured = (await stdout).TrimEnd();
        var errors = await stderr;
        output.WriteLine(captured);
        if (!string.IsNullOrWhiteSpace(errors)) output.WriteLine(errors);
        Assert.True(child.ExitCode == 0, $"Fixture exited with {child.ExitCode}.{Environment.NewLine}{errors}");
        var final = captured.Split('\n').Last();
        if (arguments[0] == "--onboarding-five-pauses")
            Assert.StartsWith("Fresh-install pause fixture passed; artifacts: ", final);
        else
            Assert.Matches(@"^[1-9][0-9]* .*checks passed; artifacts: .+", final);
    }
}
