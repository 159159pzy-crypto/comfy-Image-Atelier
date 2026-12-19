using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace Anima.Launcher.Core;

public static class JsonFile
{
    public static readonly JsonSerializerOptions Options = new() { PropertyNameCaseInsensitive = true, PropertyNamingPolicy = JsonNamingPolicy.CamelCase, WriteIndented = true };
    public static readonly JsonSerializerOptions StrictOptions = new(Options) { AllowDuplicateProperties = false };
    public static T Read<T>(string path) => JsonSerializer.Deserialize<T>(File.ReadAllText(path), Options) ?? throw new InvalidDataException($"无效文件: {path}");
    public static T ReadStrict<T>(string path) => JsonSerializer.Deserialize<T>(File.ReadAllText(path), StrictOptions) ?? throw new InvalidDataException($"无效文件: {path}");

    // JsonElement and repaired settings are inspected before typed deserialization.
    // Keep their name comparison consistent with StrictOptions.
    public static void RequireUniqueFields(JsonElement value)
    {
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var entry in value.EnumerateObject())
            if (!names.Add(entry.Name))
                throw new InvalidDataException($"配置中的 {entry.Name} 重复，请核对原文件后再打开。");
    }

    // The file can change while an asynchronous check, repair or setup is in
    // progress. Do not publish a configuration over an ambiguous selection.
    internal static void CheckLauncherConfiguration(string path)
    {
        string original;
        try { original = File.ReadAllText(path); }
        catch (Exception error) when (error is FileNotFoundException or DirectoryNotFoundException) { return; }
        ConfigurationRecovery.RequireCompatibleSettings(original);
    }

    public static void WriteLauncherConfiguration(string path, LauncherConfig value)
    {
        CheckLauncherConfiguration(path);
        WriteConfigurationText(path, JsonSerializer.Serialize(value, Options));
    }

    // The profile directory can hold remnants of an interrupted older install.
    // Only move or remove the file exclusively created by this save or recovery.
    internal static void WriteConfigurationText(string path, string text)
    {
        var directory = Path.GetDirectoryName(Path.GetFullPath(path))!;
        Directory.CreateDirectory(directory);
        var temporary = Path.Combine(directory, ".launcher-" + Guid.NewGuid().ToString("N") + ".tmp");
        var owned = false;
        try
        {
            using (var stream = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                owned = true;
                stream.Write(System.Text.Encoding.UTF8.GetBytes(text));
                stream.Flush(flushToDisk: true);
            }
            CheckLauncherConfiguration(path);
            File.Move(temporary, path, true);
            owned = false;
        }
        finally
        {
            if (owned) File.Delete(temporary);
        }
    }

    public static void Write<T>(string path, T value)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(path))!);
        var temp = path + ".tmp";
        File.WriteAllText(temp, JsonSerializer.Serialize(value, Options));
        File.Move(temp, path, true);
    }
}

public sealed class LauncherConfig : IJsonOnDeserializing, IJsonOnDeserialized
{
    // System.Text.Json matches names case-insensitively here. Reject a second
    // assignment during reads, including reads of frozen configuration JSON.
    // Ordinary edits and canonicalization after a read remain unrestricted.
    private bool? profileSeenInJson;
    void IJsonOnDeserializing.OnDeserializing() => profileSeenInJson = false;
    void IJsonOnDeserialized.OnDeserialized() => profileSeenInJson = null;

    public int SchemaVersion { get; set; } = 1;
    public string ComfyRoot { get; set; } = "";
    public string InstallRoot { get; set; } = "";
    public string RuntimeRoot { get; set; } = "";
    public string Python { get; set; } = "";
    public bool PythonExplicit { get; set; }
    // Missing on existing configurations and frozen installation records.
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public string? ExternalEnvironmentMode { get; set; }
    [System.Text.Json.Serialization.JsonIgnore]
    public bool HasIsolatedWorkbench => ExternalEnvironmentMode is "readOnly" or "repair";
    [System.Text.Json.Serialization.JsonIgnore]
    public bool ReadOnlyConnection => ExternalEnvironmentMode == "readOnly";
    public const string ReadOnlyMaintenanceNotice = "当前环境以只读方式连接。可查看已有文件和版本。需要安装、更新或修复时，请在安装向导选择「允许补齐此环境」并确认改动。";
    public void RequireEnvironmentWrite()
    {
        if (ReadOnlyConnection) throw new InvalidOperationException(ReadOnlyMaintenanceNotice);
    }
    public string AppRoot { get; set; } = "";
    public string DataDir { get; set; } = "";
    public bool ManagedComfy { get; set; }
    public bool SetupComplete { get; set; }
    public bool InstallPending { get; set; }
    public bool StartOnLaunch { get; set; }
    public bool AutoCheckUpdates { get; set; } = true;
    public string SelectedProfile
    {
        get;
        set
        {
            if (profileSeenInJson is true) throw new InvalidDataException("配置中的 selectedProfile 重复。");
            if (profileSeenInJson is false) profileSeenInJson = true;
            field = value;
        }
    } = ModelProfilesManifest.Bundled.DefaultProfile;
    public string PinnedAppRoot { get; set; } = "";
    public int ComfyPort { get; set; } = 8188;
    public int WebPort { get; set; } = 8190;
    public string SourceId { get; set; } = "china";
    public string GitMirror { get; set; } = "";
    public string ModelMirror { get; set; } = "";
    public string PipIndex { get; set; } = "https://pypi.org/simple";
    public string NetworkMode { get; set; } = "system";
    public string ProxyAddress { get; set; } = "";
    public string CustomRepository { get; set; } = "";
    public string Theme { get; set; } = "system";
    public List<string> ComfyArguments { get; set; } = [];
    // Records an explicit choice (including an empty list); runtime behavior stays in ComfyArguments.
    public bool LaunchArgumentsConfigured { get; set; }
    public string ComfyUrl => $"http://127.0.0.1:{ComfyPort}";
    public string WebUrl => $"http://127.0.0.1:{WebPort}";
    public LauncherConfig Clone()
    {
        var copy = (LauncherConfig)MemberwiseClone();
        // Preserve malformed legacy nulls for Validate() and copy the only mutable collection.
        copy.ComfyArguments = ComfyArguments is null ? null! : [.. ComfyArguments];
        return copy;
    }
    public void Validate(bool validateArguments = true)
    {
        if (SchemaVersion != 1) throw new InvalidDataException("不支持此配置版本，请使用对应版本的启动器。");
        if (ExternalEnvironmentMode is not (null or "readOnly" or "repair"))
            throw new InvalidDataException("无法识别此环境的连接方式，请重新检查导入设置。");
        SelectedProfile = ModelProfilesManifest.Bundled.Get(SelectedProfile).Id;
        NetworkPolicySnapshot.ValidateSettings(NetworkMode, ProxyAddress);
        if (ComfyPort is < 1024 or > 65535 || WebPort is < 1024 or > 65535 || ComfyPort == WebPort) throw new InvalidDataException("端口需为 1024–65535 的两个不同值。");
        foreach (var url in new[] { GitMirror, ModelMirror, PipIndex, CustomRepository }.Where(x => x.Length > 0)) Safety.Https(url.Replace("{url}", "https://github.com/example/repo.git"));
        if (ComfyArguments is null || ComfyArguments.Any(argument => argument is null)) throw new InvalidDataException("启动参数必须是字符串列表。");
        if (validateArguments) ComfyLaunchArguments.Validate(ComfyArguments);
    }
}

public sealed record Repository(string Id, string Url, string Commit, string[] RequiredClasses);
public sealed record ArtifactSource(string Id, string Label, string Url, string Kind = "nativeMirror", string Region = "cn", int Priority = 100)
{
    public string? VerifiedAt { get; init; }
}
public sealed record ArtifactSupplement(string FileName, string Url, long Size, string Sha256);
public sealed record Artifact(string Id, string Url, long Size, string Sha256, string Executable)
{
    public string FileName { get; init; } = "";
    public string Version { get; init; } = "";
    public string ArchiveFormat { get; init; } = "zip";
    public ArtifactSource[] Sources { get; init; } = [];
    public string ExecutableSha256 { get; init; } = "";
    public string License { get; init; } = "";
    public ArtifactSupplement? SourceArchive { get; init; }
    public ArtifactSupplement[] SourceDependencies { get; init; } = [];
    public ArtifactSupplement[] LicenseFiles { get; init; } = [];
}
public sealed record ModelFile(string Path, long Size, string Sha256, string[] Urls)
{
    public ModelScopeSource? ModelScope { get; init; }
    public bool CanDownload => Size > 0 && Regex.IsMatch(Sha256 ?? "", "^[a-fA-F0-9]{64}$") && Urls.Length > 0;
}
public sealed record RuntimeManifest(int SchemaVersion, string Version, string Validation, Repository Comfy, string PythonVersion, string TorchVersion, string TorchVisionVersion, string TorchAudioVersion, string TorchIndex, Artifact[] Tools, Repository[] Nodes, Artifact[] TorchWheels, string[] PythonConstraints, string Sam2Commit)
{
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingDefault)]
    public bool MossSesqui { get; init; }
    public PythonRuntimeArtifact? PythonRuntime { get; init; }
}
public sealed record ModelItem(string Id, string Name, string Group, string Category, string RelativePath, string[] Aliases, long Size, string Sha256, string[] Urls, string License, string LicenseUrl)
{
    public ModelScopeSource? ModelScope { get; init; }
    public string SourceUrl { get; init; } = "";
    public string Revision { get; init; } = "";
    public bool Recommended { get; init; }
    public ModelFile[] Files { get; init; } = [];
    public bool IsPackage => Files.Length > 0;
    public bool CanDownload => IsPackage ? Files.All(file => file.CanDownload) && Files.Sum(file => file.Size) == Size
        : Size > 0 && Regex.IsMatch(Sha256 ?? "", "^[a-fA-F0-9]{64}$") && Urls.Length > 0;
}
public sealed record ModelManifest(int SchemaVersion, ModelItem[] Models);
public sealed record SourceProfile(string Id, string Name, string GitTemplate, string HuggingFaceBase, string PipIndex);
public sealed record SourceManifest(int SchemaVersion, SourceProfile[] Profiles);

public sealed class InsufficientSpaceException(string volume, long required) : IOException($"磁盘 {volume} 可用空间不足（需 {required / 1048576d:N0} MiB，另保留 256 MiB）。") { }

public static class Safety
{
    // Native tools and external CPython builds may still enforce MAX_PATH even
    // though .NET can create the same file. Use this only for absolute file I/O.
    internal static string NativeFilePath(string path)
    {
        var full = Path.GetFullPath(path);
        if (!OperatingSystem.IsWindows() || full.StartsWith(@"\\?\", StringComparison.Ordinal)) return full;
        return full.StartsWith(@"\\", StringComparison.Ordinal) ? @"\\?\UNC\" + full[2..] : @"\\?\" + full;
    }

    public static Uri Https(string url)
    {
        if (!Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme != "https" || uri.UserInfo.Length > 0 || uri.Fragment.Length > 0) throw new InvalidDataException("来源必须是无内嵌凭据的 HTTPS 地址。");
        if (uri.Query.Contains("token", StringComparison.OrdinalIgnoreCase) || uri.Query.Contains("key=", StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("请使用凭据管理器保存令牌，不要写入 URL。");
        return uri;
    }
    public static string Under(string root, string relative)
    {
        if (Path.IsPathRooted(relative) || relative.Contains(':') || relative.Replace('\\', '/').Split('/').Any(x => x == "..")) throw new InvalidDataException("资源路径必须是安全的相对路径。");
        var fullRoot = Path.GetFullPath(root).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        var full = Path.GetFullPath(Path.Combine(fullRoot, relative));
        if (!full.StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase)) throw new InvalidDataException("路径超出安装目录。");
        return full;
    }
    public static void Commit(string commit)
    {
        if (!Regex.IsMatch(commit, "^[a-f0-9]{40}$")) throw new InvalidDataException("仓库必须锁定为完整的 40 位提交。");
    }
    public static void Validate(RuntimeManifest runtime, ModelManifest models)
    {
        if (models.SchemaVersion != 1) throw new InvalidDataException("不支持的清单版本。");
        ValidateRuntime(runtime);
        foreach (var item in models.Models)
        {
            Under(Path.GetTempPath(), item.Category + "/" + item.RelativePath);
            foreach (var alias in item.Aliases) Under(Path.GetTempPath(), alias);
            foreach (var url in item.Urls) Https(url);
            item.ModelScope?.Validate();
            if (item.SourceUrl.Length > 0) Https(item.SourceUrl);
            if (item.IsPackage)
            {
                Commit(item.Revision);
                if (item.Files.Select(file => file.Path.Replace('\\', '/')).Distinct(StringComparer.OrdinalIgnoreCase).Count() != item.Files.Length)
                    throw new InvalidDataException($"{item.Id} 包含重复文件。");
                foreach (var file in item.Files)
                {
                    Under(Path.GetTempPath(), file.Path);
                    foreach (var url in file.Urls) Https(url);
                    file.ModelScope?.Validate();
                }
                if (!item.CanDownload) throw new InvalidDataException($"{item.Id} 模型包下载信息不完整。");
            }
            if (item.Urls.Length > 0 && !item.CanDownload) throw new InvalidDataException($"{item.Id} 下载信息不完整。");
        }
    }
    public static void ValidateRuntime(RuntimeManifest runtime)
    {
        if (runtime.SchemaVersion != 1) throw new InvalidDataException("不支持的清单版本。");
        Commit(runtime.Sam2Commit);
        if (runtime.PythonConstraints.Length == 0 || runtime.PythonConstraints.Any(line => !Regex.IsMatch(line, "^[A-Za-z0-9_.-]+==[A-Za-z0-9.+!-]+$"))) throw new InvalidDataException("Python 依赖必须使用确定版本。");
        foreach (var repo in runtime.Nodes.Prepend(runtime.Comfy)) { Commit(repo.Commit); Https(repo.Url); Under(Path.GetTempPath(), repo.Id); }
        foreach (var tool in runtime.Tools.Concat(runtime.TorchWheels)) ValidateArtifact(tool);
        if (runtime.PythonRuntime is not null) runtime.PythonRuntime.Validate(runtime.PythonVersion);
    }
    public static void ValidateArtifact(Artifact artifact)
    {
        Https(artifact.Url);
        Under(Path.GetTempPath(), artifact.Id);
        if (artifact.Executable.Length > 0) Under(Path.GetTempPath(), artifact.Executable);
        if (artifact.Size <= 0 || !Regex.IsMatch(artifact.Sha256, "^[a-fA-F0-9]{64}$")) throw new InvalidDataException("工具缺少哈希。");
        _ = ArtifactCache.FileName(artifact);
        if (artifact.ExecutableSha256.Length > 0 && !Regex.IsMatch(artifact.ExecutableSha256, "^[a-fA-F0-9]{64}$"))
            throw new InvalidDataException("工具程序 SHA-256 无效。");
        foreach (var source in artifact.Sources) Https(source.Url);
        foreach (var item in artifact.SourceDependencies.Concat(artifact.LicenseFiles).Concat(artifact.SourceArchive is null ? [] : new[] { artifact.SourceArchive }))
        {
            Https(item.Url); Under(Path.GetTempPath(), item.FileName);
            if (item.Size <= 0 || !Regex.IsMatch(item.Sha256, "^[a-fA-F0-9]{64}$")) throw new InvalidDataException("工具来源或许可资料缺少校验值。");
        }
    }
    public static void FreeSpace(string path, long bytes)
    {
        var volume = Path.GetPathRoot(Path.GetFullPath(path))!;
        if (new DriveInfo(volume).AvailableFreeSpace < checked(bytes + 256L * 1024 * 1024)) throw new InsufficientSpaceException(volume, bytes);
    }
    public static string MapSource(string original, LauncherConfig config)
    {
        var uri = Https(original);
        if (uri.Host == "huggingface.co" && config.ModelMirror.Length > 0) return Https(config.ModelMirror.TrimEnd('/') + uri.PathAndQuery).AbsoluteUri;
        if (uri.Host == "github.com" && config.GitMirror.Length > 0) return Https(config.GitMirror.Contains("{url}") ? config.GitMirror.Replace("{url}", original) : config.GitMirror.TrimEnd('/') + "/" + original).AbsoluteUri;
        return original;
    }
}
