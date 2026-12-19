using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class DesktopShortcutTests
{
    [Theory]
    [InlineData("absent")]
    [InlineData("previous-entry")]
    [InlineData("legacy-custom")]
    [InlineData("legacy-foreign")]
    [InlineData("current-custom")]
    [InlineData("previous-custom")]
    [InlineData("current-foreign")]
    [InlineData("current-invalid")]
    public void OnlyPlainShortcutsToKnownExecutablesCanBeReplaced(string scenario)
    {
        if (!OperatingSystem.IsWindows()) return;
        var directory = Directory.CreateTempSubdirectory("launcher-links-");
        var exe = Path.Combine(directory.FullName, "AnimaRandomStudio.exe");
        var previous = Path.Combine(directory.FullName, "previous.exe");
        var other = Path.Combine(directory.FullName, "unrelated.exe");
        var oldName = Path.Combine(directory.FullName, ProductBranding.LegacyDisplayName + ".lnk");
        var newName = Path.Combine(directory.FullName, ProductBranding.DisplayName + ".lnk");
        try
        {
            foreach (var file in new[] { exe, previous, other }) File.WriteAllText(file, "inert shortcut target");
            dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell")!)!;
            void Create(string path, string target, string arguments = "")
            {
                dynamic link = shell.CreateShortcut(path);
                link.TargetPath = target;
                link.Arguments = arguments;
                link.Save();
            }

            Create(oldName, scenario == "legacy-foreign" ? other : previous, scenario == "legacy-custom" ? "--show" : "");
            var oldBytes = File.ReadAllBytes(oldName);
            switch (scenario)
            {
                case "previous-entry": Create(newName, previous); break;
                case "current-custom": Create(newName, exe, "--diagnose"); break;
                case "previous-custom": Create(newName, previous, "--show"); break;
                case "current-foreign": Create(newName, other); break;
                case "current-invalid": File.WriteAllText(newName, "unrecognized shortcut"); break;
            }

            void Install() => LauncherSession.WriteDesktopShortcut(directory.FullName, exe, [previous]);
            if (scenario is "current-custom" or "previous-custom" or "current-foreign" or "current-invalid")
            {
                var newBytes = File.ReadAllBytes(newName);
                Assert.Throws<IOException>(Install);
                Assert.Equal(newBytes, File.ReadAllBytes(newName));
                Assert.Equal(oldBytes, File.ReadAllBytes(oldName));
                return;
            }

            Install();
            dynamic result = shell.CreateShortcut(newName);
            Assert.Equal(exe, (string)result.TargetPath, ignoreCase: true);
            Assert.Empty((string)result.Arguments);
            if (scenario is "legacy-custom" or "legacy-foreign") Assert.Equal(oldBytes, File.ReadAllBytes(oldName));
            else Assert.False(File.Exists(oldName));
        }
        finally
        {
            foreach (var file in new[] { oldName, newName, exe, previous, other }) File.Delete(file);
            directory.Delete();
        }
    }
}
