using System.Text.Json;
using Anima.Launcher.Core;

namespace Anima.Launcher.UnitTests;

public sealed class LegacyEnvironmentAccessTests : IDisposable
{
    private readonly DirectoryInfo sandbox = Directory.CreateTempSubdirectory("atelier-migration-");
    private string Root => Path.Combine(sandbox.FullName, "ComfyUI");
    private string State => Path.Combine(sandbox.FullName, "launcher");
    private string ConfigFile => Path.Combine(State, "launcher.json");
    private string SetupFile => Path.Combine(State, "onboarding.json");
    private readonly List<string> log = [];
    private ConfigurationReader Reader() => new(ConfigFile, new SessionRuntime(State, State, State, "2.0.0",
        new(1, "2.0.0", "", new("ComfyUI", "", "", []), "", "", "", "", "", [], [], [], [], ""),
        new(1, []), new(1, "anima", []), null, false, (_, _) => Task.CompletedTask, log.Add, _ => { }, _ => null));

    private LauncherConfig OldConfig() => new()
    {
        ComfyRoot = Directory.CreateDirectory(Root).FullName, Python = Path.Combine(Root, "python.exe"),
        DataDir = Path.Combine(State, "original-data"), RuntimeRoot = Path.Combine(Root, "runtime"),
        ComfyArguments = ["--lowvram"], StartOnLaunch = true, SetupComplete = true
    };

    private static InstallationPlan Frozen(LauncherConfig config, bool fresh = false) => new(
        JsonSerializer.Serialize(config, JsonFile.Options), config.ComfyRoot, config.RuntimeRoot, "anima", fresh, 0, 0, 0, []);

    public void Dispose() => sandbox.Delete(true);

    [Theory]
    [InlineData("""{"externalEnvironmentMode":"readOnly","externalEnvironmentMode":"repair"}""")]
    [InlineData("""{"ExternalEnvironmentMode":"readOnly","EXTERNALENVIRONMENTMODE":"repair"}""")]
    [InlineData("""{"schemaVersion":99,"SchemaVersion":1}""")]
    [InlineData("""{"ComfyRoot":"first","comfyRoot":"second","webPort":1}""")]
    [InlineData("""{"managedComfy":false,"managed\u0043omfy":true}""")]
    public void AmbiguousLauncherSettingsNeverGrantAccessOrOverwriteTheOriginal(string original)
    {
        Directory.CreateDirectory(State);
        File.WriteAllText(ConfigFile, original);
        var error = Assert.Throws<InvalidDataException>(() => Reader().Load());
        Assert.Contains("重复", error.Message);
        Assert.Throws<JsonException>(() => JsonFile.ReadStrict<LauncherConfig>(ConfigFile));
        Assert.Throws<InvalidDataException>(() => ConfigurationRecovery.Recover(original, out _));
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData("""{"schemaVersion":99,"dataDir":"keep-me"}""")]
    [InlineData("""{"SCHEMAVERSION":0,"externalEnvironmentMode":"readOnly"}""")]
    [InlineData("""{"schemaVersion":"1","webPort":-1}""")]
    public void IncompatibleSchemaIsNotARecoverableEdit(string original)
    {
        Directory.CreateDirectory(State);
        File.WriteAllText(ConfigFile, original);
        Assert.Throws<InvalidDataException>(() => Reader().Load());
        Assert.Throws<InvalidDataException>(() => JsonFile.WriteLauncherConfiguration(ConfigFile, new()));
        Assert.Throws<InvalidDataException>(() => ConfigurationRecovery.Recover(original, out _));
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData("""{"externalEnvironmentMode":"readOnly","ExternalEnvironmentMode":"repair"}""")]
    [InlineData("""{"schemaVersion":99,"SchemaVersion":1}""")]
    [InlineData("""{"schemaVersion":2}""")]
    public void FrozenInstallationCannotChooseBetweenConflictingSettings(string original)
    {
        var plan = Frozen(new()) with { ConfigurationJson = original };
        Assert.Throws<InvalidDataException>(() => plan.CreateConfig());
        Assert.Equal(original, plan.ConfigurationJson);
        Assert.Empty(sandbox.GetFileSystemInfos());
    }

    [Theory]
    [InlineData("fresh")]
    [InlineData("payload")]
    [InlineData("snapshot")]
    public void ResumeCannotResolveContradictoryInstallationAuthority(string conflict)
    {
        var config = OldConfig();
        if (conflict != "fresh") config.ExternalEnvironmentMode = "repair";
        var original = Frozen(config).ConfigurationJson;
        if (conflict == "snapshot") original = original.Insert(1, "\"externalEnvironmentMode\":\"readOnly\",");
        var extra = conflict switch
        {
            "fresh" => "\"fresh\":false,\"fresh\":true,",
            "payload" => "\"ConfigurationJson\":\"{}\",",
            _ => ""
        };
        var payload = "{" + extra + "\"configurationJson\":" + JsonSerializer.Serialize(original) + "}";
        var owner = new DownloadOwnerRecord { Kind = "setup", EnvironmentRoot = Root, Configuration = config,
            Payload = JsonSerializer.Deserialize<JsonElement>(payload) };
        Assert.Throws<InvalidDataException>(() => LegacyEnvironmentAccess.RequireReviewedOwner(owner));
        Assert.Equal(payload, owner.Payload.Value.GetRawText());
    }

    [Fact]
    public void DuplicateDownloadStateCannotReplaceThePriorOwnersWithAnEmptyList()
    {
        Directory.CreateDirectory(State);
        var store = new DownloadTaskStore(State);
        const string original = """{"owners":[{}],"Owners":[]}""";
        File.WriteAllText(store.FilePath, original);
        var empty = store.Load();
        Assert.NotNull(store.LoadError);
        Assert.Throws<IOException>(() => store.Save(empty));
        Assert.Equal(original, File.ReadAllText(store.FilePath));
    }

    [Fact]
    public async Task AConnectionCheckCannotCommitOverAnAmbiguousConfiguration()
    {
        var config = OldConfig();
        config.ExternalEnvironmentMode = "readOnly";
        JsonFile.Write(ConfigFile, config);
        const string edited = """{"schemaVersion":99,"SchemaVersion":1}""";
        await Assert.ThrowsAsync<InvalidDataException>(() => ExternalWorkbench.VerifyAndSaveConnectionAsync(
            config, ConfigFile, _ =>
            {
                File.WriteAllText(ConfigFile, edited);
                return Task.FromResult(new SetupRuntimeReadinessReport([], []));
            }, TestContext.Current.CancellationToken));
        Assert.Equal(edited, File.ReadAllText(ConfigFile));

        var repair = config.Clone();
        repair.ExternalEnvironmentMode = "repair";
        var binding = ExternalRepairBinding.Begin(config, repair);
        Assert.NotNull(binding);
        var error = Assert.Throws<InvalidDataException>(() => binding.Publish(ConfigFile, repair, new([], []),
            TestContext.Current.CancellationToken));
        Assert.Contains("重复", error.Message);
        Assert.False(binding.Published);
        Assert.Equal(edited, File.ReadAllText(ConfigFile));
    }

    [Fact]
    public void AConfigurationThatBecomesAmbiguousAfterLoadCannotBeSavedOver()
    {
        Directory.CreateDirectory(State);
        JsonFile.Write(ConfigFile, new LauncherConfig());
        var loaded = Reader().Load();
        const string edited = """{"ExternalEnvironmentMode":"readOnly","externalEnvironmentMode":"repair"}""";
        File.WriteAllText(ConfigFile, edited);
        Assert.Throws<InvalidDataException>(() => ExternalRepairBinding.SaveActive(ConfigFile, loaded, null));
        Assert.Equal(edited, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData("launcher.json")]
    [InlineData("launcher.previous.json")]
    public async Task AmbiguousReferencesBlockCacheCollection(string file)
    {
        Directory.CreateDirectory(State);
        var path = Path.Combine(State, file);
        const string edited = """{"pinnedAppRoot":"first","PinnedAppRoot":"second"}""";
        File.WriteAllText(path, edited);
        var cache = new LauncherCache(State, inspectProcesses: _ => throw new InvalidOperationException("unexpected inspection"));
        var result = await cache.MaintainAsync(new("", "", Path.Combine(State, "entry.exe"), "2.0.0"),
            TestContext.Current.CancellationToken);
        Assert.Contains("无法完整确认缓存引用", Assert.Single(result.Skipped));
        Assert.Empty(result.DeletedDirectories);
        Assert.Equal(edited, File.ReadAllText(path));
        Assert.False(File.Exists(cache.ReportPath));
    }

    [Fact]
    public async Task AConflictingBackupCannotRestoreAnEnvironment()
    {
        var config = OldConfig();
        var target = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(
            System.Text.Encoding.UTF8.GetBytes(config.ComfyRoot.ToUpperInvariant())));
        var path = Path.Combine(State, "comfy-updates", target + ".json");
        var backup = new ComfyUpdateBackup(Root, config.Python, "", "", State, [], [], "updating", DateTimeOffset.UtcNow)
        {
            ConfigurationJson = """{"externalEnvironmentMode":"readOnly","ExternalEnvironmentMode":"repair"}"""
        };
        JsonFile.Write(path, backup);
        var original = File.ReadAllBytes(path);
        var coordinator = new ComfyUpdateCoordinator(State, "", inspectStopped: (_, _) => Task.CompletedTask);
        await Assert.ThrowsAsync<JsonException>(() => coordinator.RollbackAsync(config, TestContext.Current.CancellationToken));
        Assert.Equal(original, File.ReadAllBytes(path));
        Assert.Empty(Directory.EnumerateFileSystemEntries(Root));
        Assert.False(File.Exists(ConfigFile));
    }

    [Theory]
    [InlineData("\"future\"")]
    [InlineData("null")]
    [InlineData("0")]
    public void AnExplicitUnknownProfileNeverStartsRecoveryAsAnima(string value)
    {
        Directory.CreateDirectory(State);
        var original = $$"""{"schemaVersion":1,"selectedProfile":{{value}},"webPort":-1}""";
        File.WriteAllText(ConfigFile, original);
        Assert.Throws<InvalidDataException>(() => Reader().Load());
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData("selectedProfile", "future", "anima")]
    [InlineData("SelectedProfile", "future", "anima")]
    [InlineData("SELECTEDPROFILE", "krea2", "anima")]
    [InlineData("selectedProfile", "moss", "moss_image")]
    [InlineData("SelectedProfile", "anima", "future")]
    public void DuplicateProfileFieldsCannotHideAnEarlierSelection(string key, string first, string last)
    {
        Directory.CreateDirectory(State);
        var original = $$"""{"schemaVersion":1,"{{key}}":"{{first}}","selectedProfile":"{{last}}"}""";
        File.WriteAllText(ConfigFile, original);
        Assert.Throws<InvalidDataException>(() => Reader().Load());
        Assert.Throws<InvalidDataException>(() => JsonFile.Read<LauncherConfig>(ConfigFile));
        Assert.Throws<InvalidDataException>(() => ConfigurationRecovery.Recover(original, out _));
        var plan = Frozen(new()) with { ConfigurationJson = original };
        Assert.Throws<InvalidDataException>(() => plan.CreateConfig());
        Assert.Equal(original, plan.ConfigurationJson);
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData("{}", "anima")]
    [InlineData("""{"SelectedProfile":"Krea 2"}""", "krea2")]
    [InlineData("""{"SELECTEDPROFILE":"moss-image"}""", "moss_image")]
    public void AUniqueLegacyProfileFieldRetainsItsMeaning(string original, string expected)
    {
        Directory.CreateDirectory(State);
        File.WriteAllText(ConfigFile, original);
        var loaded = Reader().Load();
        Assert.Equal(expected, loaded.SelectedProfile);
        loaded.SelectedProfile = "Krea";
        loaded.Validate(validateArguments: false);
        Assert.Equal("krea2", loaded.SelectedProfile);
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        Assert.Single(Directory.EnumerateFiles(State));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void LegacyImportsAreProtectedEvenAfterConfigurationRecovery(bool recover)
    {
        var old = OldConfig();
        if (recover) old.ComfyPort = old.WebPort;
        JsonFile.Write(ConfigFile, old);
        var original = File.ReadAllText(ConfigFile);
        Assert.DoesNotContain("externalEnvironmentMode", original);
        var reader = Reader();
        var result = reader.Load();
        Assert.Null(reader.WriteError);
        if (recover)
        {
            Assert.Contains("配置需要修复", reader.ConfigurationNotice);
            Assert.Contains("只读", reader.ConfigurationNotice);
            Assert.Empty(reader.MigrationStatus);
        }
        else
        {
            Assert.Empty(reader.ConfigurationNotice);
            Assert.Contains("只读", reader.MigrationStatus);
            Assert.Contains("自动启动已关闭", reader.MigrationStatus);
            Assert.DoesNotContain(ConfigFile, reader.MigrationStatus);
        }
        Assert.True(result.ReadOnlyConnection);
        Assert.False(result.StartOnLaunch);
        Assert.Equal(ExternalWorkbench.RuntimeRoot(State, Root), result.RuntimeRoot);
        Assert.Equal(old.ComfyRoot, result.ComfyRoot);
        Assert.Equal(old.Python, result.Python);
        Assert.Equal(old.DataDir, result.DataDir);
        Assert.Equal(old.ComfyArguments, result.ComfyArguments);
        Assert.Throws<InvalidOperationException>(result.RequireEnvironmentWrite);
        Assert.Equal(original, File.ReadAllText(ConfigFile));
        if (!recover)
        {
            var reopened = Reader();
            Assert.True(reopened.Load().ReadOnlyConnection);
            Assert.Empty(reopened.ConfigurationNotice);
            Assert.Empty(reopened.MigrationStatus);
            Assert.Equal(original, File.ReadAllText(ConfigFile));
        }
        var backup = Assert.Single(Directory.EnumerateFiles(State, recover ? "launcher.json.corrupt-*" : "launcher.json.before-readonly-*"));
        Assert.Equal(original, File.ReadAllText(backup));
        Assert.Contains(log, line => line.Contains(backup));
        Assert.Empty(Directory.EnumerateFileSystemEntries(Root));
    }

    [Fact]
    public void SavingMigratedConfigurationKeepsTheNextLaunchQuiet()
    {
        JsonFile.Write(ConfigFile, OldConfig());
        var migrated = Reader().Load();
        JsonFile.Write(ConfigFile, migrated);
        log.Clear();
        var next = Reader();
        var config = next.Load();
        Assert.True(config.ReadOnlyConnection);
        Assert.False(config.StartOnLaunch);
        Assert.Empty(next.ConfigurationNotice);
        Assert.Empty(next.MigrationStatus);
        Assert.Empty(log);
    }

    [Fact]
    public void AValidManagedReceiptPreservesTheExistingLauncherBehavior()
    {
        var config = OldConfig();
        config.ManagedComfy = true;
        JsonFile.Write(Path.Combine(Root, ".anima-revision.json"), new Repository("ComfyUI", "https://example.org", new string('a', 40), []));
        JsonFile.Write(ConfigFile, config);
        var result = Reader().Load();
        Assert.Null(result.ExternalEnvironmentMode);
        Assert.True(result.StartOnLaunch);
        Assert.True(result.ManagedComfy);
        Assert.Equal(config.RuntimeRoot, result.RuntimeRoot);
        result.RequireEnvironmentWrite();
        Assert.Empty(Directory.EnumerateFiles(State, "launcher.json.before-readonly-*"));
        File.WriteAllText(Path.Combine(Root, ".anima-revision.json"), "{}");
        Assert.True(Reader().Load().ReadOnlyConnection);
    }

    [Theory]
    [InlineData("repair", false)]
    [InlineData("readOnly", false)]
    [InlineData(null, true)]
    public void ExplicitChoicesAndInterruptedFreshInstallArePreserved(string? mode, bool pending)
    {
        var config = OldConfig();
        config.ExternalEnvironmentMode = mode;
        config.InstallPending = pending;
        JsonFile.Write(ConfigFile, config);
        var result = Reader().Load();
        Assert.Equal(mode, result.ExternalEnvironmentMode);
        Assert.Equal(config.RuntimeRoot, result.RuntimeRoot);
        Assert.True(result.StartOnLaunch);
        Assert.Empty(Directory.EnumerateFiles(State, "launcher.json.before-readonly-*"));
    }

    [Fact]
    public void UnverifiedBackupDoesNotPermitMutationOrOverwrite()
    {
        JsonFile.Write(ConfigFile, OldConfig());
        var original = File.ReadAllText(ConfigFile);
        File.WriteAllText(LegacyEnvironmentAccess.Backup(ConfigFile).Path, "different content");
        var reader = Reader();
        var result = reader.Load();
        Assert.NotNull(reader.WriteError);
        Assert.Equal(reader.WriteError, reader.ConfigurationNotice);
        Assert.Empty(reader.MigrationStatus);
        Assert.True(result.ReadOnlyConnection);
        Assert.False(result.StartOnLaunch);
        Assert.Equal(original, File.ReadAllText(ConfigFile));
    }

    [Fact]
    public void OldWizardPlanRequiresAReviewAndRemainsAvailableInBackup()
    {
        var config = OldConfig();
        var setup = new SetupRecord { Step = SetupStep.Installing, Fresh = false, InstallStarted = true,
            Draft = config, ReviewedPlan = Frozen(config), InstallationOwnerId = "old", ModelsPending = true };
        JsonFile.Write(SetupFile, setup);
        var original = File.ReadAllText(SetupFile);
        Assert.True(LegacyEnvironmentAccess.ProtectSetup(setup, SetupFile, State));
        Assert.True(setup.SelectionNeedsReview);
        Assert.False(setup.InstallStarted);
        Assert.Null(setup.ReviewedPlan);
        Assert.Null(setup.InstallationOwnerId);
        Assert.True(setup.Draft.ReadOnlyConnection);
        Assert.Equal(SetupStep.Location, SetupRouting.Resolve(config, setup));
        Assert.Equal(original, File.ReadAllText(Assert.Single(Directory.EnumerateFiles(State, "onboarding.json.before-readonly-*"))));
    }

    [Theory]
    [InlineData("models")]
    [InlineData("install")]
    [InlineData("setup")]
    public void StaleTasksCannotAuthorizeAnExternalWrite(string kind)
    {
        var config = OldConfig();
        var owner = new DownloadOwnerRecord { Kind = kind, EnvironmentRoot = Root, Configuration = config };
        if (kind != "models") owner.Payload = JsonSerializer.SerializeToElement(Frozen(config), JsonFile.Options);
        Assert.Throws<InvalidOperationException>(() => LegacyEnvironmentAccess.RequireReviewedOwner(owner));
        if (kind != "models")
        {
            owner.Payload = JsonSerializer.SerializeToElement(Frozen(config, fresh: true), JsonFile.Options);
            LegacyEnvironmentAccess.RequireReviewedOwner(owner);
            owner.Payload = JsonSerializer.SerializeToElement(Frozen(config), JsonFile.Options);
        }
        config.ExternalEnvironmentMode = "repair";
        if (kind != "models")
        {
            Assert.Throws<InvalidDataException>(() => LegacyEnvironmentAccess.RequireReviewedOwner(owner));
            owner.Payload = JsonSerializer.SerializeToElement(Frozen(config), JsonFile.Options);
        }
        LegacyEnvironmentAccess.RequireReviewedOwner(owner);
    }

    [Fact]
    public void FrozenTaskMustIdentifyTheSameEnvironmentEvenAfterAnExplicitRepair()
    {
        var cfg = OldConfig();
        cfg.ExternalEnvironmentMode = "repair";
        var owner = new DownloadOwnerRecord { Kind = "models", EnvironmentRoot = Path.Combine(State, "other"), Configuration = cfg };
        Assert.Throws<InvalidDataException>(() => LegacyEnvironmentAccess.RequireReviewedOwner(owner));
        owner.EnvironmentRoot = Root;
        LegacyEnvironmentAccess.RequireReviewedOwner(owner);
    }

    [Fact]
    public void ImportedFilesUnderLauncherStateAreDistinctFromItsCache()
    {
        var import = Directory.CreateDirectory(Path.Combine(State, "imported")).FullName;
        var download = Path.Combine(import, "models", "fixture.bin");
        Assert.True(ExternalWorkbench.InsideEnvironment(download, State));
        Assert.True(ExternalWorkbench.InsideEnvironment(download, import));
        Assert.False(ExternalWorkbench.InsideEnvironment(Path.Combine(State, "workbench-runtime", "cache"), import));
        Assert.False(ExternalWorkbench.InsideEnvironment(Path.Combine(State, "imported-2", "file"), import));
    }
}
