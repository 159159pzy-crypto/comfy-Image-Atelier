using System.Net.Http.Headers;
using System.Text.Json;
using static Anima.Launcher.Core.AssistantConfiguration;

namespace Anima.Launcher.Core;

public enum AssistantMode { Rewrite, Reverse }
public sealed record AssistantModel(string Name, double Temperature, double TopP, int MaxTokens, bool IsDefault)
{
    public string DisplayName => IsDefault ? Name + "（默认）" : Name;
}
public sealed record AssistantService(string Id, string Name, string Type, string BaseUrl, bool HasApiKey, bool AdvancedParameters, IReadOnlyList<AssistantModel> Models);
public sealed record AssistantTemplate(string Id, string Name, string Content, string Category);

/// <summary>Local configuration editor. Only an explicit model-list request contacts a provider.</summary>
public sealed class PromptAssistantClient : IDisposable
{
    private readonly AssistantConfiguration store;
    private readonly HttpClient http;

    public PromptAssistantClient(LauncherConfig config, HttpMessageHandler? handler = null)
    {
        store = new AssistantConfiguration(config);
        http = new HttpClient(handler ?? new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false, UseCookies = false })
            { Timeout = TimeSpan.FromSeconds(30), MaxResponseContentBufferSize = 4 * 1024 * 1024 };
    }

    public async Task<IReadOnlyList<AssistantService>> Services(CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) =>
        (await store.Read(ct)).Services.Select(s => new AssistantService(s.Id, s.Name, s.Type, NormalizeUrl(s.Type, s.BaseUrl),
            s.ApiKeyDpapi.Length > 0, s.EnableAdvancedParams, s.Models(mode).ToArray())).ToArray();

    public async Task<string> SaveService(string? id, string type, string name, string baseUrl, string? key, bool clearKey, bool advanced,
        CancellationToken ct, string? defaultTextModel = null, string? firstTemplate = null)
    {
        name = name.Trim();
        if (!ValidName(name)) throw new InvalidDataException("请输入有效的服务名称，最多 512 个字符。");
        var url = NormalizeUrl(type, baseUrl);
        key = clearKey ? "" : key?.Trim(' ') ?? "";
        AssistantKey.Validate(key);
        var serviceId = id ?? Guid.NewGuid().ToString("N");
        await store.Update(doc =>
        {
            var service = id is null ? new Service
            {
                Id = serviceId, Name = name, Type = type, BaseUrl = url, ApiKeyDpapi = "",
                EnableAdvancedParams = advanced, LlmModels = [], VlmModels = [],
            } : doc.Find(id);
            if (service.Type != type) throw new InvalidDataException("服务协议已变化，请刷新服务列表。");
            if (clearKey) service.ApiKeyDpapi = "";
            else if (!string.IsNullOrEmpty(key)) service.ApiKeyDpapi = AssistantKey.Protect(key);
            else if (service.ApiKeyDpapi.Length > 0 && NormalizeUrl(service.Type, service.BaseUrl) != url)
                throw new InvalidDataException("修改服务地址时，请重新输入 API Key 或勾选清除已保存的密钥。");
            service.Name = name;
            service.BaseUrl = url;
            service.EnableAdvancedParams = advanced;
            if (id is null) doc.Services.Add(service);
            // The onboarding form is a single save. Do not persist half a service when its model or template is invalid.
            if (defaultTextModel is not null)
            {
                var model = defaultTextModel.Trim();
                if (!service.LlmModels.Any(item => item.Name == model))
                    service.LlmModels.Add(new AssistantModel(model, .7, .9, 4096, true));
                SelectDefault(service.LlmModels, model);
            }
            if (!string.IsNullOrWhiteSpace(firstTemplate) && doc.ExpandPrompts.Count == 0)
                doc.ExpandPrompts.Add("studio_" + Guid.NewGuid().ToString("N"), new Template("重写模板", firstTemplate, ""));
        }, ct);
        return serviceId;
    }

    public Task DeleteService(string id, CancellationToken ct) =>
        store.Update(doc => doc.Services.Remove(doc.Find(id)), ct);

    public async Task<IReadOnlyList<string>> RemoteModels(string id, CancellationToken ct)
    {
        var service = (await store.Read(ct)).Find(id);
        bool ollama = service.Type == "ollama";
        var url = NormalizeUrl(service.Type, service.BaseUrl) + (ollama ? "/api/tags" : "/models");
        var key = service.ApiKeyDpapi.Length == 0 ? "" : AssistantKey.Unprotect(service.ApiKeyDpapi);
        try
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, url);
            if (key.Length > 0) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", key);
            using var response = await http.SendAsync(request, ct);
            if (!response.IsSuccessStatusCode)
                throw new InvalidOperationException($"获取模型列表失败（HTTP {(int)response.StatusCode}），请检查服务地址和密钥。");
            using var result = JsonDocument.Parse(await response.Content.ReadAsByteArrayAsync(ct));
            if (result.RootElement.ValueKind != JsonValueKind.Object ||
                !result.RootElement.TryGetProperty(ollama ? "models" : "data", out var models) || models.ValueKind != JsonValueKind.Array)
                throw new JsonException();
            var names = new List<string>();
            foreach (var item in models.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object || !item.TryGetProperty(ollama ? "name" : "id", out var field)
                    || field.ValueKind != JsonValueKind.String) continue;
                var name = field.GetString()?.Trim();
                if (name is not null && ValidName(name) && (key.Length == 0 || !name.Contains(key, StringComparison.Ordinal)))
                    names.Add(name);
            }
            return names.Distinct(StringComparer.Ordinal).ToArray();
        }
        // Do not include response bodies, request headers or provider diagnostics in UI or logs.
        catch (OperationCanceledException) when (!ct.IsCancellationRequested) { throw new TimeoutException("获取模型列表超时，可手动填写模型名称。"); }
        catch (Exception e) when (e is HttpRequestException or IOException) { throw new IOException("无法连接供应商，请检查服务地址和网络。"); }
        catch (Exception e) when (e is JsonException or FormatException or ArgumentException)
        { throw new InvalidDataException("供应商的模型列表格式不兼容，请检查地址和协议，或手动填写模型名称。"); }
    }

    public Task SaveModel(string id, string name, double temperature, double topP, int maxTokens, bool existing,
        CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) => store.Update(doc =>
    {
        name = name.Trim();
        var models = doc.Find(id).Models(mode);
        var index = models.FindIndex(item => item.Name == name);
        if (existing != (index >= 0))
            throw new InvalidDataException(existing ? "模型已被删除，请刷新列表。" : "此模型已存在，请选择编辑参数。");
        var model = new AssistantModel(name, temperature, topP, maxTokens, existing ? models[index].IsDefault : models.Count == 0);
        if (existing) models[index] = model;
        else models.Add(model);
    }, ct);

    public Task DeleteModel(string id, string name, CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) =>
        store.Update(doc =>
        {
            var models = doc.Find(id).Models(mode);
            if (models.RemoveAll(m => m.Name == name) == 0) throw new InvalidDataException("模型已被删除，请刷新列表。");
            if (models.Count > 0 && !models.Any(m => m.IsDefault)) models[0] = models[0] with { IsDefault = true };
        }, ct);

    public Task SetDefaultModel(string id, string name, CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) =>
        store.Update(doc => SelectDefault(doc.Find(id).Models(mode), name), ct);

    private static void SelectDefault(List<AssistantModel> models, string name)
    {
        if (!models.Any(item => item.Name == name)) throw new InvalidDataException("模型已被删除，请刷新列表。");
        for (int i = 0; i < models.Count; i++)
            models[i] = models[i] with { IsDefault = models[i].Name == name };
    }

    public async Task<IReadOnlyList<AssistantTemplate>> Templates(CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) =>
        (await store.Read(ct)).Templates(mode).Select(pair => pair.Value.WithId(pair.Key)).ToArray();

    public async Task<string> SaveTemplate(string? id, string name, string content, string category, CancellationToken ct,
        AssistantTemplate? expected = null, AssistantMode mode = AssistantMode.Rewrite)
    {
        var templateId = id ?? "studio_" + Guid.NewGuid().ToString("N");
        await store.Update(doc =>
        {
            var templates = doc.Templates(mode);
            if (id is not null)
            {
                if (!templates.TryGetValue(id, out var previous)) throw new InvalidDataException("模板已被删除，请刷新列表。");
                if (expected is not null && previous.WithId(id) != expected)
                    throw new InvalidOperationException("此模板已被其他页面修改，请刷新并重新编辑，避免覆盖新内容。");
            }
            templates[templateId] = new Template(name.Trim(), content, category.Trim());
        }, ct);
        return templateId;
    }

    public Task DeleteTemplate(string id, CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite) =>
        store.Update(doc =>
        {
            if (!doc.Templates(mode).Remove(id)) throw new InvalidDataException("模板已被删除，请刷新列表。");
        }, ct);

    public async Task<string> CopyTemplate(string sourceId, CancellationToken ct, AssistantMode mode = AssistantMode.Rewrite)
    {
        var id = "studio_" + Guid.NewGuid().ToString("N");
        await store.Update(doc =>
        {
            var templates = doc.Templates(mode);
            if (!templates.TryGetValue(sourceId, out var source)) throw new InvalidDataException("原模板已被删除，请刷新列表。");
            templates.Add(id, source with { Name = source.Name + " 副本" });
        }, ct);
        return id;
    }

    public void Dispose() => http.Dispose();
}
