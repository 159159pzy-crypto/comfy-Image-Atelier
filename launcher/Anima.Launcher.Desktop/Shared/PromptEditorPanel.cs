using Anima.Launcher.Core;

namespace Anima.Launcher;

public sealed class PromptEditorPanel : UserControl
{
    private readonly ToggleSwitch enabled = Switch("提示词编辑增强总开关");
    private readonly CheckBox anima = new() { Content = "Anima" };
    private readonly CheckBox moss = new() { Content = "MOSS-Image（标签和单图描述）" };
    private readonly CheckBox krea = new() { Content = "Krea 2" };
    private readonly CheckBox chinese = new() { Content = "显示中文释义" };
    private readonly CheckBox aliases = new() { Content = "搜索别名" };
    private readonly ToggleSwitch weights = Switch("权重快捷键");
    private readonly NumericUpDown limit = Number(1, 30, 1);
    private readonly NumericUpDown step = Number(.01m, 1, .01m);
    private readonly ComboBox dictionaries = new() { PlaceholderText = "尚未导入字典", HorizontalAlignment = HorizontalAlignment.Stretch };
    private readonly Button remove = new() { Content = "移除所选字典" };
    private readonly TextBlock builtin = Info();
    private readonly TextBlock status = Info();
    private IReadOnlyList<PromptDictionaryEntry> displayedEntries = [];
    private bool loading;
    private bool busy;

    public PromptEditorPanel()
    {
        var body = new StackPanel { Spacing = 10, Margin = new Thickness(0, 8, 0, 0) };
        body.Children.Add(new Card { Header = "启用提示词编辑增强", Description = "设置自动保存。回到浏览器的提示词框后生效。", ActionContent = enabled });
        body.Children.Add(new Card { Header = "模型开关", ActionContent = Stack(anima, moss, krea) });
        body.Children.Add(new Card { Header = "候选列表", ActionContent = Stack(chinese, aliases, EditorFields.Label("候选数量", limit)) });
        body.Children.Add(new Card { Header = "标签权重", Description = "在支持权重的 Anima 工作流中使用 Ctrl + ↑ / ↓。", ActionContent = Stack(weights, EditorFields.Label("权重步长", step)) });
        body.Children.Add(new Card { Header = "内置字典", ActionContent = builtin });
        var tags = new Button { Content = "导入标签 CSV" };
        var translations = new Button { Content = "导入翻译 CSV" };
        var reset = new Button { Content = "恢复默认" };
        body.Children.Add(new Card
        {
            Header = "自定义字典",
            Description = "标签支持 TagComplete CSV 或带 tag、category、count、aliases、zh 列的文件。翻译使用 tag、zh 两列。多份字典按导入顺序应用。",
            ActionContent = Stack(tags, translations, dictionaries, remove, reset)
        });
        body.Children.Add(status);
        Content = new Expander
        {
            Header = "提示词编辑增强", Content = body, HorizontalAlignment = HorizontalAlignment.Stretch,
            HorizontalContentAlignment = HorizontalAlignment.Stretch
        };
        AutomationProperties.SetName(dictionaries, "自定义字典");
        foreach (var option in new[] { anima, moss, krea, chinese, aliases })
        {
            option.IsCheckedChanged += PreferenceChanged;
        }
        enabled.IsCheckedChanged += PreferenceChanged;
        weights.IsCheckedChanged += PreferenceChanged;
        limit.ValueChanged += (_, _) => SavePreferences();
        step.ValueChanged += (_, _) => SavePreferences();
        dictionaries.SelectionChanged += (_, _) => remove.IsEnabled = dictionaries.SelectedIndex >= 0;
        tags.Click += async (_, _) => await RunAction(() => Import("tags"));
        translations.Click += async (_, _) => await RunAction(() => Import("translations"));
        remove.Click += async (_, _) => await RunAction(Remove);
        reset.Click += async (_, _) => await RunAction(Reset);
        Loaded += (_, _) =>
        {
            App.Shared.FieldsReloaded += OnReload;
            Reload();
        };
        Unloaded += (_, _) => App.Shared.FieldsReloaded -= OnReload;
    }

    private static PromptEditorStore Store() => PromptEditorStore.ForWorkbench(App.Shared.Config);
    private static TextBlock Info() => new SelectableTextBlock { TextWrapping = TextWrapping.Wrap };
    private static ToggleSwitch Switch(string name)
    {
        var control = new ToggleSwitch { OnContent = "开启", OffContent = "关闭" };
        AutomationProperties.SetName(control, name);
        return control;
    }
    private static NumericUpDown Number(decimal min, decimal max, decimal increment) => new()
    {
        Minimum = min, Maximum = max, Increment = increment,
        Width = 160, HorizontalAlignment = HorizontalAlignment.Left
    };
    private static StackPanel Stack(params Control[] children)
    {
        var stack = new StackPanel { Spacing = 5 };
        foreach (var child in children) stack.Children.Add(child);
        return stack;
    }
    private void OnReload() => Dispatcher.UIThread.Post(() => { if (IsLoaded && !busy) Reload(); });
    private void Reload(string? success = null)
    {
        loading = true;
        try
        {
            var store = Store();
            var settings = store.ReadSettings();
            enabled.IsChecked = settings.Enabled;
            anima.IsChecked = settings.Models.Anima;
            moss.IsChecked = settings.Models.MossImage;
            krea.IsChecked = settings.Models.Krea2;
            chinese.IsChecked = settings.ShowChinese;
            aliases.IsChecked = settings.SearchAliases;
            limit.Value = settings.MaxResults;
            weights.IsChecked = settings.WeightShortcuts;
            step.Value = settings.WeightStep;
            displayedEntries = store.Dictionaries();
            dictionaries.ItemsSource = displayedEntries.Select(d => d.Label).ToList();
            dictionaries.SelectedIndex = displayedEntries.Count - 1;
            remove.IsEnabled = displayedEntries.Count > 0;
            var data = PromptEditorStore.ReadBuiltin(App.Shared.Config.AppRoot);
            builtin.Text = data is null ? "当前工作台版本未提供内置字典。" :
                $"版本 {data.Version} · {data.EntryCount:N0} 个标签\n" +
                string.Join("\n", data.Sources.Select(s => $"{s.Name} · {s.License}\n{s.Url}"));
            if (success is not null) status.SetStatusMessage(success, MessageTone.Success);
        }
        catch (Exception ex) { status.SetStatusMessage(ex.Message, MessageTone.Error); }
        finally { loading = false; }
    }

    private void PreferenceChanged(object? sender, RoutedEventArgs args) => SavePreferences();
    private void SavePreferences()
    {
        if (loading || busy || !IsLoaded) return;
        try
        {
            if (limit.Value is not decimal maxResults || maxResults != Math.Truncate(maxResults))
                throw new InvalidDataException("候选数量需为整数。");
            if (step.Value is not decimal weightStep) throw new InvalidDataException("请填写权重步长。");
            Store().Save(new PromptEditorSettings
            {
                Enabled = (enabled.IsChecked == true), Models = new() { Anima = anima.IsChecked == true, MossImage = moss.IsChecked == true, Krea2 = krea.IsChecked == true },
                ShowChinese = chinese.IsChecked == true, SearchAliases = aliases.IsChecked == true,
                MaxResults = (int)maxResults, WeightShortcuts = (weights.IsChecked == true), WeightStep = weightStep
            });
            status.SetStatusMessage("编辑设置已保存。", MessageTone.Success);
        }
        catch (Exception ex) { status.SetStatusMessage(ex.Message, MessageTone.Error); }
    }

    private async Task RunAction(Func<Task> action)
    {
        if (busy || App.Shared.Busy) return;
        busy = true;
        IsEnabled = false;
        try { await action(); }
        catch (Exception ex) { status.SetStatusMessage(ex.Message, MessageTone.Error); }
        finally { busy = false; IsEnabled = true; }
    }

    private async Task Import(string kind)
    {
        var store = Store();
        var files = await App.Shell.StorageProvider.OpenFilePickerAsync(new FilePickerOpenOptions
        {
            Title = kind == "tags" ? "选择标签 CSV" : "选择翻译 CSV",
            AllowMultiple = false,
            FileTypeFilter = [new FilePickerFileType("CSV") { Patterns = ["*.csv"] }]
        });
        using var selected = files.FirstOrDefault();
        if (selected is null) return;
        var filePath = selected.TryGetLocalPath() ?? throw new IOException("请选择本机可访问的 CSV 文件。");
        status.SetStatusMessage("正在读取字典…");
        var entry = await Task.Run(() => store.Import(filePath, kind));
        Reload($"已导入 {entry.Name}，共 {entry.Count:N0} 条。");
    }

    private async Task Remove()
    {
        var store = Store();
        if (dictionaries.SelectedIndex < 0) return;
        var selected = displayedEntries[dictionaries.SelectedIndex];
        await Task.Run(() => store.Remove(selected.Id));
        Reload($"已移除 {selected.Name}。");
    }

    private async Task Reset()
    {
        if (!await Dialogs.ConfirmCancel(App.Shell, "恢复提示词编辑增强默认设置？",
            "将恢复各项开关、候选数量和权重步长，移除所有已导入的字典。原始 CSV 文件保留。", "恢复默认")) return;
        var store = Store();
        await Task.Run(store.RestoreDefaults);
        Reload("已恢复默认设置及内置字典。");
    }
}
