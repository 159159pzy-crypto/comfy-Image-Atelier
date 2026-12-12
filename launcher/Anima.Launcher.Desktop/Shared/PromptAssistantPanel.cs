using Anima.Launcher.Core;

namespace Anima.Launcher;

/// <summary>Edits Studio's local configuration without starting either service.</summary>
public sealed class PromptAssistantPanel : UserControl
{
    private readonly ComboBox modePicker = new() { ItemsSource = new[] { "文本重写", "图像反推" }, SelectedIndex = 0, HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly ComboBox services = new() { HorizontalAlignment = HorizontalAlignment.Stretch, DisplayMemberBinding = new Avalonia.Data.Binding("Name"), PlaceholderText = "先加载服务与模板" };
    private readonly ComboBox models = new() { HorizontalAlignment = HorizontalAlignment.Stretch, DisplayMemberBinding = new Avalonia.Data.Binding("DisplayName"), PlaceholderText = "此服务已添加的 LLM 模型" };
    private readonly ComboBox templates = new() { HorizontalAlignment = HorizontalAlignment.Stretch, DisplayMemberBinding = new Avalonia.Data.Binding("Name"), PlaceholderText = "选择系统提示词" };
    private readonly TextBlock status = BodyText("");
    private readonly TextBlock serviceDetail = BodyText("");
    private readonly TextBlock templateDetail = BodyText("");
    private readonly StackPanel body = new() { Spacing = 10, Margin = new Thickness(0, 10, 0, 0) };
    private readonly List<Button> loadedActions = [];
    private bool loaded;
    private string? loadedEnvironment;

    public PromptAssistantPanel()
    {
        templateDetail.MaxLines = 3;
        AutomationProperties.SetAutomationId(modePicker, "AssistantMode");
        AutomationProperties.SetAutomationId(services, "AssistantServices");
        AutomationProperties.SetAutomationId(models, "AssistantModels");
        AutomationProperties.SetAutomationId(templates, "AssistantTemplates");
        body.Children.Add(BodyText("服务保存在工作台数据目录中，密钥由当前 Windows 账户加密保护。文本重写与图像反推共用服务，可分别配置默认模型和系统提示词。"));
        body.Children.Add(Row(Button("刷新配置", ReloadCurrent)));
        body.Children.Add(EditorFields.Label("配置用途", modePicker));
        body.Children.Add(new TextBlock { Text = "共用服务", FontWeight = FontWeight.SemiBold });
        body.Children.Add(services);
        body.Children.Add(serviceDetail);
        body.Children.Add(Row(Action("新增服务", () => ServiceEditor(null)), Action("编辑服务", () => ServiceEditor(SelectedService())),
            Action("删除服务", DeleteService)));
        body.Children.Add(models);
        body.Children.Add(Row(Action("添加模型", () => ModelEditor(false)), Action("编辑参数", () => ModelEditor(true)), Action("设为默认", SetDefaultModel), Action("删除模型", DeleteModel)));
        body.Children.Add(new TextBlock { Text = "自定义系统提示词", FontWeight = FontWeight.SemiBold });
        body.Children.Add(templates);
        body.Children.Add(templateDetail);
        body.Children.Add(Row(Action("新增模板", () => TemplateEditor(null)), Action("编辑模板", () => TemplateEditor(SelectedTemplate())),
            Action("复制模板", CopyTemplate), Action("删除模板", DeleteTemplate)));
        body.Children.Add(status);
        var settings = new Expander
        {
            Header = "提示词助手", HorizontalAlignment = HorizontalAlignment.Stretch,
            HorizontalContentAlignment = HorizontalAlignment.Stretch, Content = body,
        };
        Content = settings;
        settings.PropertyChanged += async (_, e) =>
        {
            if (e.Property == Expander.IsExpandedProperty && settings.IsExpanded) await ReloadCurrent();
        };
        services.SelectionChanged += (_, _) =>
        {
            var service = services.SelectedItem as AssistantService;
            models.ItemsSource = service?.Models;
            models.SelectedItem = service?.Models.FirstOrDefault(item => item.IsDefault) ?? service?.Models.FirstOrDefault();
            serviceDetail.Text = service is null ? "" : $"{service.Type} · {service.BaseUrl}\nAPI Key：{(service.HasApiKey ? "已配置" : "未配置")} · 模型参数：{(service.AdvancedParameters ? "启用" : "使用服务默认值")}";
        };
        templates.SelectionChanged += (_, _) => templateDetail.Text = (templates.SelectedItem as AssistantTemplate)?.Content ?? "";
        modePicker.SelectionChanged += async (_, _) =>
        {
            models.PlaceholderText = Mode == AssistantMode.Reverse ? "此服务已添加的 VLM 视觉模型" : "此服务已添加的 LLM 模型";
            models.ItemsSource = null;
            templates.ItemsSource = null;
            templateDetail.Text = "";
            if (!loaded) return;
            loaded = false;
            UpdateActions();
            await ReloadCurrent();
        };
        UpdateActions();
    }

    private Button Action(string text, Func<Task> action)
    {
        var button = Button(text, action);
        loadedActions.Add(button);
        return button;
    }
    private static Button Button(string text, Func<Task> action)
    {
        var button = new Button
        {
            Content = new TextBlock { Text = text, TextWrapping = TextWrapping.Wrap },
            HorizontalAlignment = HorizontalAlignment.Left,
        };
        AutomationProperties.SetName(button, text);
        button.Click += async (_, _) => await action();
        return button;
    }
    private static TextBlock BodyText(string text) => new()
    {
        Text = text,
        Classes = { "StudioBodyStyle" },
    };
    private static Panel Row(params Control[] children)
    {
        var panel = new AssistantActionPanel();
        foreach (var child in children) panel.Children.Add(child);
        return panel;
    }
    private void UpdateActions() { foreach (var action in loadedActions) action.IsEnabled = loaded; }
    private AssistantMode Mode => modePicker.SelectedIndex == 1 ? AssistantMode.Reverse : AssistantMode.Rewrite;
    private AssistantService? SelectedService() => services.SelectedItem as AssistantService;
    private AssistantTemplate? SelectedTemplate() => templates.SelectedItem as AssistantTemplate;

    private Task ReloadCurrent() => Run((client, ct) => Reload(client, ct));

    private async Task Run(Func<PromptAssistantClient, CancellationToken, Task> operation)
    {
        if (!IsEnabled) return;
        IsEnabled = false;
        status.Classes.Remove("StudioErrorTextStyle");
        status.Text = "正在读取 AI 配置…";
        try
        {
            var config = App.Shared.Config.Clone();
            var environment = config.DataDir;
            using var client = new PromptAssistantClient(config);
            if (loaded && loadedEnvironment != environment)
            {
                await Reload(client, CancellationToken.None);
                loadedEnvironment = environment;
                status.Text = "已切换到当前环境的服务与模板，请重新选择要编辑的项目。";
                return;
            }
            loadedEnvironment = environment;
            await operation(client, CancellationToken.None);
        }
        catch (Exception error)
        {
            status.Classes.Set("StudioErrorTextStyle", true);
            status.Text = error.Message;
        }
        finally { IsEnabled = true; UpdateActions(); }
    }

    private async Task Reload(PromptAssistantClient client, CancellationToken ct, string? serviceId = null, string? templateId = null)
    {
        serviceId ??= SelectedService()?.Id;
        templateId ??= SelectedTemplate()?.Id;
        var selectedModel = (models.SelectedItem as AssistantModel)?.Name;
        var serviceList = await client.Services(ct, Mode);
        var templateList = await client.Templates(ct, Mode);
        services.ItemsSource = serviceList;
        services.SelectedItem = serviceList.FirstOrDefault(item => item.Id == serviceId) ?? serviceList.FirstOrDefault();
        // Switching tabs can keep the same service ID while its visible model group changes.
        models.ItemsSource = SelectedService()?.Models;
        if (SelectedService()?.Models.FirstOrDefault(item => item.Name == selectedModel) is { } restored) models.SelectedItem = restored;
        else models.SelectedItem = SelectedService()?.Models.FirstOrDefault(item => item.IsDefault) ?? SelectedService()?.Models.FirstOrDefault();
        templates.ItemsSource = templateList;
        templates.SelectedItem = templateList.FirstOrDefault(item => item.Id == templateId) ?? templateList.FirstOrDefault();
        loaded = true;
        status.Text = serviceList.Count == 0 ? "请先新增服务，再添加文本或视觉模型。"
            : Mode == AssistantMode.Reverse
                ? "请选择支持图像输入的视觉模型。保存后，在反推台刷新选项即可使用。"
                : "保存后，在提示词重写区刷新选项即可使用。";
    }

    private async Task ShowEditor(string title, StackPanel fields, Func<Task> save)
    {
        var root = App.Shell;
        var scroll = new ScrollViewer
        {
            Content = fields,
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
        };
        scroll.MaxHeight = Math.Clamp(root.Bounds.Height - 280, 120, 560);
        var dialog = Dialogs.Create(root, title, scroll, "保存", kind: DialogKind.Editor);
        dialog.PrimaryButtonClick += async (_, args) =>
        {
            var deferral = args.GetDeferral();
            try { await save(); }
            catch (Exception ex) { args.Reject(ex.Message); }
            finally { deferral.Complete(); }
        };
        await dialog.ShowAsync();
    }

    private Task ServiceEditor(AssistantService? selected) => Run(async (client, ct) =>
    {
        var name = new TextBox { Text = selected?.Name ?? "" };
        var type = new ComboBox { ItemsSource = new[] { "openai_compatible", "ollama" }, IsEnabled = selected is null, HorizontalAlignment = HorizontalAlignment.Stretch };
        type.SelectedItem = selected?.Type ?? "openai_compatible";
        var url = new TextBox { Text = selected?.BaseUrl ?? "", PlaceholderText = "https://example.com/v1" };
        AutomationProperties.SetAutomationId(name, "AssistantServiceName");
        AutomationProperties.SetAutomationId(type, "AssistantServiceType");
        AutomationProperties.SetAutomationId(url, "AssistantServiceUrl");
        type.SelectionChanged += (_, _) =>
        {
            if (selected is null && type.SelectedItem as string == "ollama" && string.IsNullOrWhiteSpace(url.Text))
                url.Text = "http://localhost:11434";
        };
        var key = new TextBox { PasswordChar = '●' };
        var clear = new CheckBox { Content = "清除已保存的 API Key", IsEnabled = selected is not null };
        var advanced = new CheckBox { Content = "启用所设置的模型参数", IsChecked = selected?.AdvancedParameters ?? true };
        clear.IsCheckedChanged += (_, _) =>
        {
            key.IsEnabled = clear.IsChecked != true;
            if (!key.IsEnabled) key.Text = "";
        };
        var fields = new StackPanel { Spacing = 10 };
        fields.Children.Add(EditorFields.Label("服务名称", name));
        fields.Children.Add(EditorFields.Label("协议", type));
        fields.Children.Add(EditorFields.Label("Base URL", url));
        fields.Children.Add(BodyText("填写 API 根地址。OpenAI 兼容服务未填写路径时自动补 /v1。Ollama 使用服务根地址。"));
        fields.Children.Add(EditorFields.Label(selected?.HasApiKey == true ? "API Key（已配置，留空保留）" : "API Key（无认证服务可留空）", key));
        fields.Children.Add(clear);
        fields.Children.Add(advanced);
        try
        {
            await ShowEditor(selected is null ? "新增共用服务" : "编辑共用服务", fields, async () =>
            {
                var id = await client.SaveService(selected?.Id, type.SelectedItem as string ?? "openai_compatible", name.Text ?? "", url.Text ?? "", key.Text ?? "", clear.IsChecked == true, advanced.IsChecked == true, ct);
                key.Text = "";
                await Reload(client, ct, serviceId: id);
            });
        }
        finally { key.Text = ""; }
    });

    private Task DeleteService() => Run(async (client, ct) =>
    {
        if (SelectedService() is not { } service) { status.Text = "请先选择服务。"; return; }
        if (!await Dialogs.ConfirmCancel(App.Shell, "删除服务", $"删除“{service.Name}”及其密钥、文本模型和视觉模型配置？", "删除", DialogKind.Destructive)) return;
        await client.DeleteService(service.Id, ct);
        await Reload(client, ct);
    });

    private Task ModelEditor(bool existing) => Run(async (client, ct) =>
    {
        if (SelectedService() is not { } service) { status.Text = "请先选择服务。"; return; }
        var selected = existing ? models.SelectedItem as AssistantModel : null;
        if (existing && selected is null) { status.Text = "请先选择模型。"; return; }
        var name = new TextBox { Text = selected?.Name ?? "", IsReadOnly = existing };
        var temperature = new NumericUpDown { Minimum = 0, Maximum = 2, Value = (decimal)(selected?.Temperature ?? .7), Increment = .1m };
        var topP = new NumericUpDown { Minimum = 0, Maximum = 1, Value = (decimal)(selected?.TopP ?? .9), Increment = .05m };
        var tokens = new NumericUpDown { Minimum = 1, Maximum = int.MaxValue, Value = selected?.MaxTokens ?? 4096 };
        var fields = new StackPanel { Spacing = 10 };
        fields.Children.Add(EditorFields.Label("模型名称", name));
        if (!existing)
        {
            var available = new ComboBox { PlaceholderText = "也可手动填写模型名称", HorizontalAlignment = HorizontalAlignment.Stretch };
            var fetchStatus = BodyText("");
            var fetch = Button("从供应商获取模型列表", async () =>
            {
                fetchStatus.Classes.Remove("StudioErrorTextStyle");
                try
                {
                    var names = await client.RemoteModels(service.Id, ct);
                    available.ItemsSource = names;
                    fetchStatus.Text = names.Count == 0 ? "供应商未返回模型，也可手动填写。" : Mode == AssistantMode.Reverse ? "已获取模型列表，请选择支持图像输入的视觉模型。" : "已获取可用模型。";
                }
                catch (Exception error)
                {
                    fetchStatus.Classes.Set("StudioErrorTextStyle", true);
                    fetchStatus.Text = error.Message;
                }
            });
            available.SelectionChanged += (_, _) => { if (available.SelectedItem is string modelName) name.Text = modelName; };
            fields.Children.Add(fetch); fields.Children.Add(available); fields.Children.Add(fetchStatus);
        }
        fields.Children.Add(EditorFields.Label("Temperature", temperature));
        fields.Children.Add(EditorFields.Label("Top P", topP));
        fields.Children.Add(EditorFields.Label("Max Tokens", tokens));
        if (!service.AdvancedParameters) fields.Children.Add(BodyText("该服务尚未启用模型参数，可在编辑服务中开启。"));
        await ShowEditor(existing ? "编辑模型参数" : Mode == AssistantMode.Reverse ? "添加 VLM 视觉模型" : "添加 LLM 模型", fields, async () =>
        {
            if (temperature.Value is not decimal t || topP.Value is not decimal p || tokens.Value is not decimal n || n != decimal.Truncate(n))
                throw new InvalidDataException("请填写有效的模型参数，Max Tokens 需为整数。");
            await client.SaveModel(service.Id, name.Text ?? "", (double)t, (double)p, (int)n, existing, ct, Mode);
            await Reload(client, ct, serviceId: service.Id);
        });
    });

    private Task SetDefaultModel() => Run(async (client, ct) =>
    {
        if (SelectedService() is not { } service || models.SelectedItem is not AssistantModel model) { status.Text = "请先选择模型。"; return; }
        await client.SetDefaultModel(service.Id, model.Name, ct, Mode);
        await Reload(client, ct, serviceId: service.Id);
    });

    private Task DeleteModel() => Run(async (client, ct) =>
    {
        if (SelectedService() is not { } service || models.SelectedItem is not AssistantModel model) { status.Text = "请先选择模型。"; return; }
        if (!await Dialogs.ConfirmCancel(App.Shell, "删除模型", $"从“{service.Name}”删除模型“{model.Name}”？", "删除", DialogKind.Destructive)) return;
        await client.DeleteModel(service.Id, model.Name, ct, Mode);
        await Reload(client, ct, serviceId: service.Id);
    });

    private Task TemplateEditor(AssistantTemplate? selected) => Run(async (client, ct) =>
    {
        var name = new TextBox { Text = selected?.Name ?? "" };
        var category = new TextBox { Text = selected?.Category ?? "" };
        var content = new TextBox { Text = selected?.Content ?? "", AcceptsReturn = true, TextWrapping = TextWrapping.Wrap, MinHeight = 230 };
        var fields = new StackPanel { Spacing = 10 };
        fields.Children.Add(EditorFields.Label("模板名称", name));
        fields.Children.Add(EditorFields.Label("分类（可选）", category));
        fields.Children.Add(EditorFields.Label("系统提示词", content));
        fields.Children.Add(BodyText(Mode == AssistantMode.Reverse
            ? "此模板决定 AI 如何描述图片，包括输出语言、画面细节和提示词格式。"
            : "可在此指定重写语言与要求。工作台会补充结果格式要求。"));
        await ShowEditor(selected is null ? "新增系统提示词" : "编辑系统提示词", fields, async () =>
        {
            var id = await client.SaveTemplate(selected?.Id, name.Text ?? "", content.Text ?? "", category.Text ?? "", ct, selected, Mode);
            await Reload(client, ct, templateId: id);
        });
    });

    private Task CopyTemplate() => Run(async (client, ct) =>
    {
        if (SelectedTemplate() is not { } template) { status.Text = "请先选择模板。"; return; }
        var id = await client.CopyTemplate(template.Id, ct, Mode);
        await Reload(client, ct, templateId: id);
    });

    private Task DeleteTemplate() => Run(async (client, ct) =>
    {
        if (SelectedTemplate() is not { } template) { status.Text = "请先选择模板。"; return; }
        if (!await Dialogs.ConfirmCancel(App.Shell, "删除系统提示词", $"删除模板“{template.Name}”？使用此模板的工作台需要重新选择。", "删除", DialogKind.Destructive)) return;
        await client.DeleteTemplate(template.Id, ct, Mode);
        await Reload(client, ct);
    });
}

/// <summary>Keep actions readable when the window or text scale changes.</summary>
internal sealed class AssistantActionPanel : Panel
{
    private const double Gap = 8;

    protected override Size MeasureOverride(Size availableSize)
    {
        var limit = double.IsFinite(availableSize.Width) ? Math.Max(0, availableSize.Width) : double.PositiveInfinity;
        double x = 0, y = 0, rowHeight = 0, width = 0;
        foreach (var child in Children)
        {
            child.Measure(new Size(limit, double.PositiveInfinity));
            var size = child.DesiredSize;
            if (x > 0 && x + size.Width > limit)
            {
                width = Math.Max(width, x - Gap);
                y += rowHeight + Gap;
                x = rowHeight = 0;
            }
            x += size.Width + Gap;
            rowHeight = Math.Max(rowHeight, size.Height);
        }
        return new Size(Math.Max(width, Math.Max(0, x - Gap)), y + rowHeight);
    }

    protected override Size ArrangeOverride(Size finalSize)
    {
        double x = 0, y = 0, rowHeight = 0;
        foreach (var child in Children)
        {
            var size = child.DesiredSize;
            if (x > 0 && x + size.Width > finalSize.Width)
            {
                y += rowHeight + Gap;
                x = rowHeight = 0;
            }
            child.Arrange(new Rect(x, y, Math.Min(size.Width, finalSize.Width), size.Height));
            x += size.Width + Gap;
            rowHeight = Math.Max(rowHeight, size.Height);
        }
        return finalSize;
    }
}
