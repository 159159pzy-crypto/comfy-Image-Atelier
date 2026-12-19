using System.Buffers.Binary;
using System.Globalization;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;

namespace Anima.Launcher.Core;

public static class WorkbenchTestGeneration
{
    public static async Task<Uri> RunAsync(LauncherConfig config, Action<string> progress, CancellationToken ct,
        string? mossVariant = null, Func<string, Task<bool>>? confirmModel = null)
    {
        using var http = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false })
            { BaseAddress = new Uri(config.WebUrl), Timeout = TimeSpan.FromSeconds(30) };
        var health = await http.GetFromJsonAsync<JsonElement>("/api/launcher-health", ct);
        if (!ServiceManager.IsOurWebUi(health, config))
            throw new InvalidOperationException("当前工作台与选定环境不一致，请重新检查运行状态。");
        var request = new Dictionary<string, string> { ["model_profile"] = config.SelectedProfile };
        if (mossVariant is not null)
        {
            if (mossVariant is not ("base" or "sft")) throw new ArgumentOutOfRangeException(nameof(mossVariant));
            request["model_profile"] = "moss_image";
            request["moss_variant"] = mossVariant;
        }
        using var response = await SubmitAsync(http, request, health, config, confirmModel, ct);
        if (response.StatusCode == HttpStatusCode.NotFound)
            throw new InvalidOperationException("此工作台版本尚不支持试生成，请先更新工作台。");
        if (response.StatusCode == HttpStatusCode.Conflict)
            throw new InvalidOperationException("确认后主模型或队列状态已变化，请重新核对后再试。");
        if (!response.IsSuccessStatusCode)
        {
            var body = await response.Content.ReadFromJsonAsync<JsonElement>(ct);
            throw new InvalidOperationException(body.TryGetProperty("error", out var error) ? error.GetString() : "试生成请求失败。");
        }
        var submission = await response.Content.ReadFromJsonAsync<JsonElement>(ct);
        var id = submission.GetProperty("id").GetString();
        if (string.IsNullOrEmpty(id)) throw new InvalidDataException("工作台没有返回试生成批次。");
        var warning = submission.TryGetProperty("resource_resolution", out var resources)
            && resources.ValueKind == JsonValueKind.Object && resources.TryGetProperty("model_load", out var model)
            && model.TryGetProperty("warning", out var message) ? message.GetString() : null;
        progress("正在试生成一张 512 × 512 图片…" + warning);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromMinutes(20));
        try
        {
            while (true)
            {
                var batch = await http.GetFromJsonAsync<JsonElement>("/api/batches/" + Uri.EscapeDataString(id), timeout.Token);
                if (batch.GetProperty("id").GetString() != id) throw new InvalidDataException("工作台返回了其他批次。");
                var status = batch.GetProperty("status").GetString();
                if (status == "completed")
                {
                    var images = batch.GetProperty("image_ids");
                    if (images.GetArrayLength() == 0) throw new IOException("试生成完成，但工作台没有保存图片。");
                    var imageId = images[0].GetInt64().ToString(CultureInfo.InvariantCulture);
                    if (!batch.TryGetProperty("artworks", out var artworks) || artworks.ValueKind != JsonValueKind.Object
                        || !artworks.TryGetProperty(imageId, out var reference) || reference.ValueKind != JsonValueKind.String
                        || string.IsNullOrWhiteSpace(reference.GetString()))
                        throw new InvalidDataException("试生成缺少作品版本，无法确认原图。请更新工作台后重试。");
                    var uri = new Uri(http.BaseAddress, "/api/images/" + imageId
                        + "?artwork=" + Uri.EscapeDataString(reference.GetString()!));
                    using var output = await http.GetAsync(uri, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
                    if (output.StatusCode == HttpStatusCode.Conflict)
                        throw new InvalidDataException("无法确认试生成原图，请在工作台检查作品记录和当前环境。");
                    output.EnsureSuccessStatusCode();
                    using var stream = await output.Content.ReadAsStreamAsync(timeout.Token);
                    var header = new byte[24];
                    await stream.ReadExactlyAsync(header, timeout.Token);
                    if (!header.AsSpan(0, 8).SequenceEqual(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 })
                        || BinaryPrimitives.ReadInt32BigEndian(header.AsSpan(16)) != 512
                        || BinaryPrimitives.ReadInt32BigEndian(header.AsSpan(20)) != 512)
                        throw new InvalidDataException("试生成输出不是预期的 512 × 512 PNG 图片。");
                    return uri;
                }
                if (status is not ("running" or "stopping"))
                    throw new IOException($"试生成未完成（{status}）。" + batch.GetProperty("error").GetString());
                await Task.Delay(TimeSpan.FromSeconds(1), timeout.Token);
            }
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested && timeout.IsCancellationRequested)
        { throw new TimeoutException("等待试生成结果超时，可在工作台查看此批次。"); }
    }

    private static async Task<HttpResponseMessage> SubmitAsync(HttpClient http, Dictionary<string, string> request,
        JsonElement health, LauncherConfig config, Func<string, Task<bool>>? confirm, CancellationToken ct)
    {
        const string path = "/api/launcher-test-generation";
        var initial = await http.PostAsJsonAsync(path, request, ct);
        if (initial.StatusCode != HttpStatusCode.Conflict) return initial;
        using (initial)
        {
            if (initial.Content.Headers.ContentType?.MediaType != "application/json")
                throw new InvalidOperationException("工作台当前无法试生成，请先核对任务队列。");
            var body = await initial.Content.ReadFromJsonAsync<JsonElement>(ct);
            var prompt = body.TryGetProperty("error", out var error) ? error.GetString() : null;
            if (!body.TryGetProperty("code", out var code) || code.GetString() != "model_confirmation_required")
                throw new InvalidOperationException(prompt ?? "已有任务正在运行或等待。请在队列空闲后试生成。");
            if (confirm is null || string.IsNullOrWhiteSpace(prompt)
                || !body.TryGetProperty("confirmation", out var value) || value.GetString() is not { Length: 64 } token
                || !token.All(char.IsAsciiHexDigit)
                || !health.TryGetProperty("instance_id", out var original) || string.IsNullOrWhiteSpace(original.GetString()))
                throw new InvalidOperationException("无法核对主模型风险提示，请在工作台中确认后重试。");
            if (!await confirm(prompt))
                throw new InvalidOperationException("已取消试生成，未派发任务。");
            ct.ThrowIfCancellationRequested();
            var current = await http.GetFromJsonAsync<JsonElement>("/api/launcher-health", ct);
            if (!ServiceManager.IsOurWebUi(current, config) || !current.TryGetProperty("instance_id", out var now)
                || now.GetString() != original.GetString())
                throw new InvalidOperationException("确认期间工作台已变化，请重新检查运行状态。");
            using var accepted = new HttpRequestMessage(HttpMethod.Post, path) { Content = JsonContent.Create(request) };
            accepted.Headers.Add("X-Atelier-Confirm-Model", token);
            return await http.SendAsync(accepted, ct);
        }
    }
}
