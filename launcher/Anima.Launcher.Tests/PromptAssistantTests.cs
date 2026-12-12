using System.Net;
using System.Text.Json;
using System.Text.Json.Nodes;
using Anima.Launcher.Core;

internal static class PromptAssistantTests
{
    private const string FakeKey = "studio-test-only-321";

    public static async Task<int> Run(string work)
    {
        var count = 0;
        void Check(bool passed, string name)
        {
            if (!passed) throw new Exception("FAIL: " + name);
            count++;
            Console.WriteLine("PASS: " + name);
        }

        async Task Reject(Func<Task> action, string name)
        {
            try { await action(); }
            catch (Exception error) when (error is InvalidDataException or InvalidOperationException or IOException)
            {
                Check(!error.ToString().Contains(FakeKey), name);
                return;
            }
            throw new Exception("FAIL expected rejection: " + name);
        }

        var setup = new LauncherConfig
        {
            DataDir = Path.Combine(work, "assistant-local"), ComfyRoot = Path.Combine(work, "read-only-comfy"),
            ExternalEnvironmentMode = "readOnly",
        };
        var file = Path.Combine(setup.DataDir, "ai", "config.json");
        using var handler = new Provider();
        using var client = new PromptAssistantClient(setup, handler);
        Check((await client.Services(default)).Count == 0 && (await client.Templates(default)).Count == 0
            && !Directory.Exists(setup.DataDir), "reading fresh settings has no side effects");
        var invalid = setup.Clone();
        invalid.DataDir = Path.Combine(setup.ComfyRoot, "data");
        await Reject(() => { using var _ = new PromptAssistantClient(invalid); return Task.CompletedTask; },
            "read-only ComfyUI directory cannot be an AI settings target");
        foreach (var invalidUrl in new[] { "https://user:secret@bad.invalid", "https://@bad.invalid", "https://bad.invalid?key=foo", "ftp://bad.invalid", "https://bad.invalid/#secret", "http://bad.invalid:0" })
            await Reject(() => client.SaveService(null, "openai_compatible", "bad", invalidUrl, null, false, true, default),
                "invalid endpoint is rejected");
        var secret = OperatingSystem.IsWindows() ? FakeKey : "";
        await Reject(() => client.SaveService(null, "openai_compatible", "Bad", "https://provider.invalid", FakeKey + "\r\n", false, true, default),
            "newline in API key is rejected before saving or sending");
        await Reject(() => client.SaveService(null, "openai_compatible", new string('a', 513), "https://provider.invalid", "", false, true, default),
            "oversize service name rejected");
        await Reject(() => client.SaveTemplate(null, new string('a', 513), "body", "", default),
            "oversize template name rejected");
        await Reject(() => client.SaveService(null, "ollama", "Local", "http://localhost:11434", null, false, true, default,
            defaultTextModel: "fixture", firstTemplate: new string('x', 100001)), "invalid onboarding template rejected");
        Check(!File.Exists(file), "invalid onboarding save does not leave a service or model");
        var id = await client.SaveService(null, "openai_compatible", "OpenAI", "https://provider.invalid/", secret, false, true, default);
        var saved = (await client.Services(default)).Single();
        Check(saved.BaseUrl == "https://provider.invalid/v1" && saved.HasApiKey == (secret.Length > 0) && saved.AdvancedParameters,
            "bare OpenAI root gets /v1 and public settings show only key presence");
        var raw = File.ReadAllText(file);
        var service = JsonNode.Parse(raw)!["services"]![0]!;
        var sealedKey = service["api_key_dpapi"]!.GetValue<string>();
        Check(!raw.Contains(FakeKey) && !JsonSerializer.Serialize(saved).Contains("api_key_dpapi")
            && (secret.Length == 0 || Convert.FromBase64String(sealedKey).Length > secret.Length),
            "no plaintext or DPAPI blob in public settings and no plaintext in the data directory");
        await client.SaveService(id, saved.Type, "Renamed", saved.BaseUrl, "", false, false, default);
        Check((await client.Services(default)).Single() is { Name: "Renamed", AdvancedParameters: false }
            && JsonNode.Parse(File.ReadAllText(file))!["services"]![0]!["api_key_dpapi"]!.GetValue<string>() == sealedKey,
            "editing service with a blank password preserves original ciphertext");
        if (OperatingSystem.IsWindows())
        {
            await Reject(() => client.SaveService(id, saved.Type, "Renamed", "https://other.invalid", "", false, false, default),
                "changing URL cannot transfer the saved key to a new endpoint");
        }
        await Reject(() => client.SaveService(null, saved.Type, "Renamed", saved.BaseUrl, null, false, false, default), "duplicate service rejected");
        await client.SaveModel(id, "namespace/model", .4, .8, 100, false, default);
        await client.SaveModel(id, "namespace/model", .6, .7, 120, true, default);
        await client.SaveModel(id, "namespace/model", .4, .9, 128, false, default, AssistantMode.Reverse);
        await client.SaveModel(id, "default2", .5, .8, 120, false, default);
        await client.SetDefaultModel(id, "default2", default);
        Check((await client.Services(default)).Single().Models.Single(item => item.IsDefault).Name == "default2"
            && (await client.Services(default, AssistantMode.Reverse)).Single().Models.Single().MaxTokens == 128,
            "text and vision model groups have independent default choices and parameters");
        var before = File.ReadAllText(file);
        await Reject(() => client.SaveModel(id, "bad", double.NaN, .8, 100, false, default), "non-finite parameter rejected");
        await Reject(() => client.SaveModel(id, "bad", .3, 2, 100, false, default), "invalid sampling rejected");
        await Reject(() => client.SaveModel(id, "namespace/model", .3, .5, 100, false, default), "duplicate model rejected");
        await Reject(() => client.SetDefaultModel(id, "missing", default), "unknown model rejected");
        await Reject(() => client.SetDefaultModel(id, "default2", default, (AssistantMode)99), "invalid group rejected");
        Check(File.ReadAllText(file) == before, "rejected writes do not change config");
        await client.DeleteModel(id, "default2", default);
        Check((await client.Services(default)).Single().Models.Single() is { IsDefault: true, Temperature: .6, MaxTokens: 120 },
            "deleting the current default promotes the first remaining model");
        var template = await client.SaveTemplate(null, "文字", "按原文处理。\nKeepCase", "", default);
        var vision = await client.SaveTemplate(null, "画面", "描述构图", "视觉", default, mode: AssistantMode.Reverse);
        var original = (await client.Templates(default)).Single();
        await client.SaveTemplate(template, "文字新", original.Content, "文本", default, original);
        await Reject(() => client.SaveTemplate(template, "stale", "stale", "", default, original), "stale template edit rejected");
        var copy = await client.CopyTemplate(vision, default, AssistantMode.Reverse);
        await client.DeleteTemplate(vision, default, AssistantMode.Reverse);
        Check((await client.Templates(default)).Single() is { Name: "文字新", Content: "按原文处理。\nKeepCase" }
            && (await client.Templates(default, AssistantMode.Reverse)).Single() is { Name: "画面 副本", Content: "描述构图" },
            "custom templates preserve Unicode and newlines and can be copied independently");
        await client.DeleteTemplate(copy, default, AssistantMode.Reverse);
        await client.DeleteTemplate(template, default);
        Check(handler.Calls == 0 && !Directory.Exists(setup.ComfyRoot), "local edits never contact ComfyUI or a provider");
        Check((await client.RemoteModels(id, default)).SequenceEqual(["org/model"]), "OpenAI list uses /models and does not expose secrets echoed as IDs");
        handler.Fail = true;
        await Reject(() => client.RemoteModels(id, default), "provider error body is never displayed");
        handler.Fail = false;
        await client.SaveService(id, saved.Type, "Renamed", "https://other.invalid/proxy/v1/", null, true, false, default);
        Check((await client.Services(default)).Single() is { HasApiKey: false, BaseUrl: "https://other.invalid/proxy/v1" },
            "explicit credential clearing allows URL changes without adding another version");
        await client.DeleteService(id, default);
        id = await client.SaveService(null, "ollama", "Local", "http://127.0.0.1:11434/", null, false, false, default);
        Check((await client.RemoteModels(id, default)).SequenceEqual(["example:latest"]), "Ollama lists models at /api/tags");
        await client.DeleteService(id, default);
        Check((await client.Services(default)).Count == 0 && Directory.GetFiles(Path.GetDirectoryName(file)!).Length == 1,
            "delete removes the service and all linked models without leftover lock or temporary files");
        foreach (var damaged in new[] { "{", """{"version":2,"services":[],"expand_prompts":{},"vision_prompts":{}}""", """{"version":1,"services":[null],"expand_prompts":{},"vision_prompts":{}}""" })
        {
            File.WriteAllText(file, damaged);
            await Reject(() => client.SaveService(null, "ollama", "Other", "http://localhost", "", false, false, default),
                "invalid or unsupported config rejected");
            Check(File.ReadAllText(file) == damaged, "invalid config is never overwritten");
        }

        // Preserve a synthetic fixture for the Python reader. Never read or modify a user's actual settings.
        var fixture = new LauncherConfig { DataDir = Path.Combine(work, "assistant-cross-language") };
        using var generator = new PromptAssistantClient(fixture);
        var svc = await generator.SaveService(null, "openai_compatible", "Studio fixture", "https://provider.invalid", secret, false, true, default);
        await generator.SaveModel(svc, "text-fixture", .7, .9, 4096, false, default);
        await generator.SaveModel(svc, "vision-fixture", .2, .85, 2048, false, default, AssistantMode.Reverse);
        await generator.SaveTemplate(null, "文本", "Expand.", "测试", default);
        await generator.SaveTemplate(null, "视觉", "Caption.", "测试", default, mode: AssistantMode.Reverse);
        var json = JsonNode.Parse(File.ReadAllText(Path.Combine(fixture.DataDir, "ai", "config.json")))!;
        Check(json["version"]!.GetValue<int>() == 1 && json["services"]![0]!["llm_models"]![0]!["is_default"]!.GetValue<bool>()
            && json["services"]![0]!["vlm_models"]![0]!["max_tokens"]!.GetValue<int>() == 2048
            && json["services"]![0]!["enable_advanced_params"]!.GetValue<bool>()
            && json["expand_prompts"]!.AsObject().Count == 1 && json["vision_prompts"]!.AsObject().Count == 1,
            "cross-language v1 configuration schema matches the Python reader");
        Console.WriteLine("Synthetic assistant data directory: " + fixture.DataDir);
        return count;
    }

    private sealed class Provider : HttpMessageHandler
    {
        public int Calls { get; private set; }
        public bool Fail { get; set; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Calls++;
            if (request.Method != HttpMethod.Get) throw new Exception("Unexpected method");
            var ollama = request.RequestUri?.AbsoluteUri == "http://127.0.0.1:11434/api/tags";
            if (!ollama && request.RequestUri?.AbsoluteUri != "https://provider.invalid/v1/models") throw new Exception("Unexpected model list URL");
            if (request.Headers.Authorization?.ToString() != (!ollama && OperatingSystem.IsWindows() ? "Bearer " + FakeKey : null))
                throw new Exception("Incorrect credential forwarding");
            var body = Fail ? FakeKey : ollama ? """{"models":[{"name":"example:latest"}]}"""
                : OperatingSystem.IsWindows()
                    ? """{"data":[{"id":"org/model"},{"id":"studio-test-only-321"},{"id":"org/model"}]}"""
                    : """{"data":[{"id":"org/model"},{"id":"org/model"}]}""";
            return Task.FromResult(new HttpResponseMessage(Fail ? HttpStatusCode.Unauthorized : HttpStatusCode.OK) { Content = new StringContent(body) });
        }
    }
}
