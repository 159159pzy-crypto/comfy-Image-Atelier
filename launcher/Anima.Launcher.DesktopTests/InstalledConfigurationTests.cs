using Anima.Launcher.Core;

namespace Anima.Launcher.DesktopTests;

public sealed partial class DesktopTests
{
    [Fact]
    public void InstalledConfigurationKeepsFirstLaunchAndOmittedPathsDistinctFromDamage()
    {
        var sandbox = Directory.CreateTempSubdirectory("atelier-entry-");
        try
        {
            var path = Path.Combine(sandbox.FullName, "launcher.json");
            var first = Program.ReadInstalledConfiguration(sandbox.FullName);
            Assert.NotNull(first);
            Assert.Empty(first.AppRoot);
            Assert.Equal(Path.Combine(sandbox.FullName, "data"), first.DataDir);
            Assert.Empty(sandbox.GetFileSystemInfos());

            var pin = Path.Combine(sandbox.FullName, "source");
            JsonFile.Write(path, new { pinnedAppRoot = pin });
            var original = File.ReadAllBytes(path);
            var old = Program.ReadInstalledConfiguration(sandbox.FullName);
            Assert.NotNull(old);
            Assert.Equal(pin, old.AppRoot);
            Assert.Equal(first.DataDir, old.DataDir);
            Assert.Equal(original, File.ReadAllBytes(path));
            Assert.False(Directory.Exists(first.DataDir));

            foreach (var text in new[]
            {
                "{", """{"schemaVersion":99}""", """{"schemaVersion":99,"SCHEMAVERSION":1}""",
                """{"externalEnvironmentMode":"readOnly","ExternalEnvironmentMode":"repair"}"""
            })
            {
                File.WriteAllText(path, text);
                Assert.Null(Program.ReadInstalledConfiguration(sandbox.FullName));
                Assert.Equal(text, File.ReadAllText(path));
            }
        }
        finally { sandbox.Delete(true); }
    }

    [Fact]
    public void InstalledConfigurationCannotTreatBlockedFilesAsMissing()
    {
        var sandbox = Directory.CreateTempSubdirectory("atelier-entry-");
        try
        {
            var path = Path.Combine(sandbox.FullName, "launcher.json");
            File.WriteAllText(path, "{}");
            using (File.Open(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
                Assert.ThrowsAny<IOException>(() => Program.ReadInstalledConfiguration(sandbox.FullName));
            Assert.Equal("{}", File.ReadAllText(path));
            var other = sandbox.CreateSubdirectory("other");
            var directory = other.CreateSubdirectory("launcher.json");
            Assert.Throws<InvalidDataException>(() => Program.ReadInstalledConfiguration(other.FullName));
            Assert.Empty(directory.GetFileSystemInfos());
        }
        finally { sandbox.Delete(true); }
    }
}
