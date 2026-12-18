using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Anima.Launcher.Core;

/// <summary>Studio owns this file. The Python workbench reads one complete snapshot per request.</summary>
internal sealed class AssistantConfiguration
{
    internal sealed class Document
    {
        public required int Version { get; init; }
        public required List<Service> Services { get; init; }
        public required Dictionary<string, Template> ExpandPrompts { get; init; }
        public required Dictionary<string, Template> VisionPrompts { get; init; }

        public Dictionary<string, Template> Templates(AssistantMode mode) => mode switch
        {
            AssistantMode.Rewrite => ExpandPrompts,
            AssistantMode.Reverse => VisionPrompts,
            _ => throw new InvalidDataException("请选择文本重写或图像反推。"),
        };

        public Service Find(string id) => Services.SingleOrDefault(item => item.Id == id)
            ?? throw new InvalidDataException("服务已被删除，请刷新列表。");
    }

    internal sealed class Service
    {
        public required string Id { get; init; }
        public required string Name { get; set; }
        public required string Type { get; init; }
        public required string BaseUrl { get; set; }
        public required string ApiKeyDpapi { get; set; }
        public required bool EnableAdvancedParams { get; set; }
        public required List<AssistantModel> LlmModels { get; init; }
        public required List<AssistantModel> VlmModels { get; init; }

        public List<AssistantModel> Models(AssistantMode mode) => mode switch
        {
            AssistantMode.Rewrite => LlmModels,
            AssistantMode.Reverse => VlmModels,
            _ => throw new InvalidDataException("请选择文本重写或图像反推。"),
        };
    }

    internal sealed record Template(string Name, string Content, string Category)
    {
        public AssistantTemplate WithId(string id) => new(id, Name, Content, Category);
    }

    private const int MaxConfigBytes = 16 * 1024 * 1024;
    private static readonly JsonSerializerOptions Options = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        WriteIndented = true,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        RespectNullableAnnotations = true,
        RespectRequiredConstructorParameters = true,
        AllowDuplicateProperties = false,
    };
    private readonly string directory;
    private readonly string path;

    public AssistantConfiguration(LauncherConfig config)
    {
        if (!Path.IsPathFullyQualified(config.DataDir)) throw new InvalidDataException("请先设置工作台数据目录。");
        ExternalWorkbench.ValidateDataDirectory(config);
        directory = Path.Combine(WorkbenchDataPair.ActiveDirectory(config), "ai");
        if (config.ReadOnlyConnection && ExternalWorkbench.InsideEnvironment(directory, config.ComfyRoot))
            throw new InvalidDataException("AI 配置目录不能位于只读 ComfyUI 环境中。");
        path = Path.Combine(directory, "config.json");
    }

    internal static string NormalizeUrl(string type, string url)
    {
        if (type is not ("openai_compatible" or "ollama")) throw new InvalidDataException("请选择 OpenAI 兼容或 Ollama 服务。");
        url = url.Trim();
        if (url.Any(c => char.IsWhiteSpace(c) || char.IsControl(c) || c == '\\') ||
            !Uri.TryCreate(url, UriKind.Absolute, out var uri) || uri.Scheme is not ("http" or "https") ||
            uri.GetLeftPart(UriPartial.Authority).Contains('@') || uri.Port == 0 || uri.Query.Length > 0 || uri.Fragment.Length > 0)
            throw new InvalidDataException("Base URL 必须是无内嵌凭据、查询参数或片段的 HTTP / HTTPS 地址。");
        var root = uri.AbsoluteUri.TrimEnd('/');
        return type == "openai_compatible" && uri.AbsolutePath.TrimEnd('/').Length == 0 ? root + "/v1" : root;
    }

    private static void Validate(Document doc)
    {
        if (doc.Version != 1) throw new InvalidDataException("AI 配置版本不受支持，请检查启动器版本。");
        var ids = new HashSet<string>();
        var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var service in doc.Services)
        {
            if (service is null || !ValidName(service.Id) || !ids.Add(service.Id)
                || !ValidName(service.Name) || !names.Add(service.Name))
                throw new InvalidDataException("服务名称与 ID 需唯一、非空且不超过 512 个字符。");
            NormalizeUrl(service.Type, service.BaseUrl);
            foreach (var models in new[] { service.LlmModels, service.VlmModels })
            {
                var modelNames = new HashSet<string>();
                if (models.Any(x => x is null || !ValidName(x.Name) || !modelNames.Add(x.Name)
                        || !double.IsFinite(x.Temperature) || x.Temperature is < 0 or > 2
                        || !double.IsFinite(x.TopP) || x.TopP is < 0 or > 1 || x.MaxTokens <= 0)
                    || models.Count(x => x.IsDefault) > 1)
                    throw new InvalidDataException("请检查重复的模型名称、默认模型与参数。Temperature 范围为 0–2，Top P 为 0–1，Max Tokens 须为正整数。");
            }
        }
        foreach (var (id, template) in doc.ExpandPrompts.Concat(doc.VisionPrompts))
            if (!ValidName(id) || id.StartsWith("builtin:", StringComparison.Ordinal) || template is null || !ValidName(template.Name)
                || string.IsNullOrWhiteSpace(template.Content) || template.Content.Length > 100000)
                throw new InvalidDataException("请填写有效的模板名称与系统提示词。名称最多 512 个字符，提示词最多 100000 个字符。");
    }

    internal static bool ValidName(string? name) =>
        !string.IsNullOrWhiteSpace(name) && name.Length <= 512 && !name.Any(char.IsControl);

    public async Task<Document> Read(CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        try
        {
            await using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete, 4096, true);
            if (stream.Length > MaxConfigBytes) throw new InvalidDataException("AI 配置文件超过 16 MiB。");
            var doc = await JsonSerializer.DeserializeAsync<Document>(stream, Options, ct)
                ?? throw new InvalidDataException("AI 配置文件为空。");
            Validate(doc);
            return doc;
        }
        catch (Exception e) when (e is FileNotFoundException or DirectoryNotFoundException)
        {
            return new Document { Version = 1, Services = [], ExpandPrompts = [], VisionPrompts = [] };
        }
        catch (JsonException)
        {
            throw new InvalidDataException("AI 配置文件格式不正确，原文件已保留。请检查工作台数据目录下的 ai/config.json。");
        }
    }

    public async Task Update(Action<Document> edit, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        Directory.CreateDirectory(directory);
        // Serialize the whole read-modify-write across launcher instances, leaving readers unblocked.
        await using var writer = new FileStream(path + ".lock", FileMode.OpenOrCreate, FileAccess.Write, FileShare.None,
            1, FileOptions.DeleteOnClose);
        var doc = await Read(ct);
        edit(doc);
        Validate(doc);
        var bytes = JsonSerializer.SerializeToUtf8Bytes(doc, Options);
        if (bytes.Length > MaxConfigBytes) throw new InvalidDataException("AI 配置不能超过 16 MiB。");
        var temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
        try
        {
            await using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None, 4096, true))
            {
                await file.WriteAsync(bytes, ct);
                file.Flush(flushToDisk: true);
            }
            ct.ThrowIfCancellationRequested();
            // A Python reader may briefly hold the old file without FILE_SHARE_DELETE.
            for (int attempt = 0; ; attempt++)
            {
                try { File.Move(temp, path, overwrite: true); break; }
                catch (IOException error) when ((error.HResult & 0xffff) == 32 && attempt < 4)
                { await Task.Delay(25 << attempt, ct); }
            }
        }
        finally { File.Delete(temp); }
    }
}

/// <summary>Windows DPAPI, current user, UTF-8, no optional entropy. No plaintext fallback.</summary>
internal static class AssistantKey
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Blob { public int Length; public IntPtr Data; }
    [DllImport("crypt32.dll", ExactSpelling = true)]
    private static extern bool CryptProtectData(ref Blob input, IntPtr description, IntPtr entropy, IntPtr reserved,
        IntPtr prompt, uint flags, out Blob output);
    [DllImport("crypt32.dll", ExactSpelling = true)]
    private static extern bool CryptUnprotectData(ref Blob input, IntPtr description, IntPtr entropy, IntPtr reserved,
        IntPtr prompt, uint flags, out Blob output);
    [DllImport("kernel32.dll", ExactSpelling = true)]
    private static extern IntPtr LocalFree(IntPtr handle);

    public static string Protect(string key) => Transform(Encoding.UTF8.GetBytes(key), true);
    public static string Unprotect(string encoded)
    {
        try
        {
            var key = Transform(Convert.FromBase64String(encoded), false);
            Validate(key);
            return key;
        }
        catch (FormatException) { throw new InvalidDataException("已保存的密钥无效，请重新输入。"); }
    }

    public static void Validate(string key)
    {
        if (key.Any(c => c < 33 || c > 126)) throw new InvalidDataException("API Key 包含无效字符，请检查后重试。");
    }

    private static string Transform(byte[] bytes, bool protect)
    {
        const uint UiForbidden = 1;
        if (!OperatingSystem.IsWindows()) throw new PlatformNotSupportedException("密钥保护需要 Windows 当前用户。");
        var pin = GCHandle.Alloc(bytes, GCHandleType.Pinned);
        Blob output = default;
        try
        {
            var input = new Blob { Length = bytes.Length, Data = pin.AddrOfPinnedObject() };
            bool ok = protect ? CryptProtectData(ref input, 0, 0, 0, 0, UiForbidden, out output)
                              : CryptUnprotectData(ref input, 0, 0, 0, 0, UiForbidden, out output);
            if (!ok || output.Length <= 0) throw new InvalidDataException(protect
                ? "无法使用当前 Windows 账户保护密钥，配置未保存。"
                : "当前 Windows 账户无法读取已保存的密钥，请重新输入。");
            var result = new byte[output.Length];
            try
            {
                Marshal.Copy(output.Data, result, 0, result.Length);
                return protect ? Convert.ToBase64String(result) : Encoding.UTF8.GetString(result);
            }
            finally
            {
                CryptographicOperations.ZeroMemory(result);
                Marshal.Copy(result, 0, output.Data, result.Length);
            }
        }
        finally
        {
            if (output.Data != 0) LocalFree(output.Data);
            CryptographicOperations.ZeroMemory(bytes);
            pin.Free();
        }
    }
}
