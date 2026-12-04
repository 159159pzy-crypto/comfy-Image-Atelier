using Anima.Launcher.Core;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Windows.Storage.Pickers;
using WinRT.Interop;

namespace Anima.Launcher;

public sealed class PromptEditorPanel : UserControl
{
    private readonly ToggleSwitch enabled = Switch("提示词编辑增强总开关");
    private readonly CheckBox anima = new() { Content = "Anima" };
    private readonly CheckBox moss = new() { Content = "MOSS-Image（标签模式）" };
    private readonly CheckBox krea = new() { Content = "Krea 2" };
    private readonly CheckBox chinese = new() { Content = "显示中文释义" };
    private readonly CheckBox aliases = new() { Content = "搜索别名" };
    private readonly ToggleSwitch weights = Switch("权重快捷键");
    private readonly NumberBox limit = Number("候选数量", 1, 30, 1);
    private readonly NumberBox step = Number("权重步长", 0.01, 1, 0.01);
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
        body.Children.Add(new Card { Header = "候选列表", ActionContent = Stack(chinese, aliases, limit) });
        body.Children.Add(new Card { Header = "标签权重", Description = "在支持权重的 Anima 工作流中使用 Ctrl + ↑ / ↓。", ActionContent = Stack(weights, step) });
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
            option.Checked += PreferenceChanged;
            option.Unchecked += PreferenceChanged;
        }
        enabled.Toggled += PreferenceChanged;
        weights.Toggled += PreferenceChanged;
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

    private static PromptEditorStore Store() => new(App.Shared.Config.DataDir);
    private static TextBlock Info() => new() { TextWrapping = TextWrapping.Wrap, IsTextSelectionEnabled = true };
    private static ToggleSwitch Switch(string name)
    {
        var control = new ToggleSwitch { OnContent = "开启", OffContent = "关闭" };
        AutomationProperties.SetName(control, name);
        return control;
    }
    private static NumberBox Number(string name, double min, double max, double increment) => new()
    {
        Header = name, Minimum = min, Maximum = max, SmallChange = increment,
        LargeChange = increment * 5, Width = 160, HorizontalAlignment = HorizontalAlignment.Left,
        SpinButtonPlacementMode = NumberBoxSpinButtonPlacementMode.Inline
    };
    private static StackPanel Stack(params UIElement[] children)
    {
        var stack = new StackPanel { Spacing = 5 };
        foreach (var child in children) stack.Children.Add(child);
        return stack;
    }
    private void OnReload() => DispatcherQueue.TryEnqueue(() => { if (IsLoaded && !busy) Reload(); });
    private void Reload()
    {
        loading = true;
        try
        {
            var store = Store();
            var settings = store.ReadSettings();
            enabled.IsOn = settings.Enabled;
            anima.IsChecked = settings.Models.Anima;
            moss.IsChecked = settings.Models.MossImage;
            krea.IsChecked = settings.Models.Krea2;
            chinese.IsChecked = settings.ShowChinese;
            aliases.IsChecked = settings.SearchAliases;
            limit.Value = settings.MaxResults;
            weights.IsOn = settings.WeightShortcuts;
            step.Value = (double)settings.WeightStep;
            displayedEntries = store.Dictionaries();
            dictionaries.ItemsSource = displayedEntries.Select(d => d.Label).ToList();
            dictionaries.SelectedIndex = displayedEntries.Count - 1;
            remove.IsEnabled = displayedEntries.Count > 0;
            var data = PromptEditorStore.ReadBuiltin(App.Shared.Config.AppRoot);
            builtin.Text = data is null ? "当前工作台版本未提供内置字典。" :
                $"版本 {data.Version} · {data.EntryCount:N0} 个标签\n" +
                string.Join("\n", data.Sources.Select(s => $"{s.Name} · {s.License}\n{s.Url}"));
        }
        catch (Exception ex) { status.Text = ex.Message; }
        finally { loading = false; }
    }

    private void PreferenceChanged(object sender, RoutedEventArgs args) => SavePreferences();
    private void SavePreferences()
    {
        if (loading || busy || !IsLoaded) return;
        try
        {
            if (!double.IsFinite(limit.Value) || limit.Value != Math.Truncate(limit.Value))
                throw new InvalidDataException("候选数量需为整数。");
            if (!double.IsFinite(step.Value)) throw new InvalidDataException("请填写权重步长。");
            Store().Save(new PromptEditorSettings
            {
                Enabled = enabled.IsOn, Models = new() { Anima = anima.IsChecked == true, MossImage = moss.IsChecked == true, Krea2 = krea.IsChecked == true },
                ShowChinese = chinese.IsChecked == true, SearchAliases = aliases.IsChecked == true,
                MaxResults = (int)limit.Value, WeightShortcuts = weights.IsOn, WeightStep = (decimal)step.Value
            });
            status.Text = "编辑设置已保存。";
        }
        catch (Exception ex) { status.Text = ex.Message; }
    }

    private async Task RunAction(Func<Task> action)
    {
        if (busy || App.Shared.Busy) return;
        busy = true;
        IsEnabled = false;
        try { await action(); }
        catch (Exception ex) { status.Text = ex.Message; }
        finally { busy = false; IsEnabled = true; }
    }

    private async Task Import(string kind)
    {
        var store = Store();
        var picker = new FileOpenPicker { SuggestedStartLocation = PickerLocationId.DocumentsLibrary };
        picker.FileTypeFilter.Add(".csv");
        InitializeWithWindow.Initialize(picker, Win32Interop.GetWindowFromWindowId(App.Shell.AppWindow.Id));
        var selected = await picker.PickSingleFileAsync();
        if (selected is null) return;
        status.Text = "正在读取字典…";
        var filePath = selected.Path;
        var entry = await Task.Run(() => store.Import(filePath, kind));
        Reload();
        status.Text = $"已导入 {entry.Name}，共 {entry.Count:N0} 条。";
    }

    private async Task Remove()
    {
        var store = Store();
        if (dictionaries.SelectedIndex < 0) return;
        var selected = displayedEntries[dictionaries.SelectedIndex];
        await Task.Run(() => store.Remove(selected.Id));
        Reload();
        status.Text = $"已移除 {selected.Name}。";
    }

    private async Task Reset()
    {
        var dialog = Dialogs.Create(XamlRoot, "恢复提示词编辑增强默认设置？",
            "将恢复各项开关、候选数量和权重步长，移除所有已导入的字典。原始 CSV 文件保留。",
            "恢复默认", defaultButton: ContentDialogButton.Close);
        if (await dialog.ShowAsync() != ContentDialogResult.Primary) return;
        var store = Store();
        await Task.Run(store.RestoreDefaults);
        Reload();
        status.Text = "已恢复默认设置及内置字典。";
    }
}
