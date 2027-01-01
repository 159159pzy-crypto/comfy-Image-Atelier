using Anima.Launcher.ViewModels;
using Anima.Launcher.Core;

namespace Anima.Launcher.Pages;

public sealed partial class SettingsPage : LauncherPage
{
    private readonly SettingsViewModel viewModel = new();
    private bool loading = true;
    private bool active;
    private CancellationTokenSource? previewRequest;
    public SettingsPage()
    {
        InitializeComponent();
        DataContext = viewModel;
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        LoadFields();
        State.FieldsReloaded += OnReloaded;
        State.BusyChanged += OnBusy;
    }
    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        CredTokenBox.Text = "";
        SyncConfig(updatePreview: false);
        active = false;
        previewRequest?.Cancel();
        State.FieldsReloaded -= OnReloaded;
        State.BusyChanged -= OnBusy;
        base.OnNavigatedFrom(e);
    }

    private void OnReloaded() => DispatcherQueue.TryEnqueue(() => { if (active) LoadFields(); });
    private void OnBusy(bool busy) => DispatcherQueue.TryEnqueue(() => PreferencesPanel.IsEnabled = !busy);

    private void LoadFields()
    {
        loading = true;
        try
        {
            var c = State.Config;
            var draft = State.PendingSettingsFields;
            viewModel.HasChanges = draft is not null;
            ComfyPortBox.Value = Math.Clamp(draft?.ComfyPort ?? c.ComfyPort, 1024, 65535);
            WebPortBox.Value = Math.Clamp(draft?.WebPort ?? c.WebPort, 1024, 65535);
            var theme = draft?.Theme ?? c.Theme;
            ThemeBox.SelectedIndex = theme == "dark" ? 2 : theme == "light" ? 1 : 0;
            StartOnLaunchBox.IsChecked = draft?.StartOnLaunch ?? c.StartOnLaunch;
            LoadArguments(draft?.ComfyArgumentsText ?? ComfyLaunchArguments.Format(c.ComfyArguments));
            if (CredHostBox.SelectedIndex < 0) CredHostBox.SelectedIndex = 0;
            var current = Path.GetFileName(c.AppRoot.TrimEnd(Path.DirectorySeparatorChar));
            var bundled = Path.GetFileName(Program.AppRoot.TrimEnd(Path.DirectorySeparatorChar));
            VersionText.Text = State.DevAppRoot
                ? $"当前：{c.AppRoot}（源码目录模式）；内嵌：{bundled}"
                : !string.IsNullOrWhiteSpace(c.PinnedAppRoot) ? $"当前版本：{current}（已固定回退版本）；主动应用新版才更新。"
                : current == bundled ? $"当前版本：{current}（与内嵌一致）"
                : $"当前版本：{current}；内嵌版本：{bundled}（下次启动服务时更新）";
            PreferencesPanel.IsEnabled = !State.Busy;
        }
        finally { loading = false; }
        _ = UpdateArgumentsPreviewAsync();
    }

    public void SyncConfig() => SyncConfig(updatePreview: true);

    private void SyncConfig(bool updatePreview)
    {
        if (!active || loading || State.Busy) return;
        var c = State.Config;
        var comfyPort = (int)Math.Clamp(ComfyPortBox.Value ?? c.ComfyPort, 1024, 65535);
        var webPort = (int)Math.Clamp(WebPortBox.Value ?? c.WebPort, 1024, 65535);
        var draft = new SettingsFields(comfyPort, webPort,
            ThemeBox.SelectedIndex == 2 ? "dark" : ThemeBox.SelectedIndex == 1 ? "light" : "system",
            (StartOnLaunchBox.IsChecked == true), ReadArgumentsText());
        State.PendingSettingsFields = draft.Matches(c) ? null : draft;
        viewModel.HasChanges = State.PendingSettingsFields is not null;
        if (updatePreview) _ = UpdateArgumentsPreviewAsync();
    }

    private void LoadArguments(string text)
    {
        var options = new ComfyLaunchOptions();
        var advanced = text;
        try
        {
            var arguments = ComfyLaunchArguments.Parse(text);
            ComfyLaunchArguments.Validate(arguments);
            var parsed = ComfyLaunchArguments.ReadOptions(arguments);
            options = parsed.Options;
            advanced = ComfyLaunchArguments.Format(parsed.Advanced);
        }
        catch (InvalidDataException) { /* Preserve invalid drafts verbatim so the user can correct them. */ }
        VramModeBox.SelectedIndex = Array.IndexOf(ComfyLaunchArguments.VramModes, options.VramMode);
        PrecisionBox.SelectedIndex = Array.IndexOf(ComfyLaunchArguments.Precisions, options.Precision);
        AttentionBox.SelectedIndex = Array.IndexOf(ComfyLaunchArguments.Attentions, options.Attention);
        ManagerBox.SelectedIndex = Array.IndexOf(ComfyLaunchArguments.Managers, options.Manager);
        ReserveVramBox.Text = options.ReserveVram?.ToString("G", System.Globalization.CultureInfo.InvariantCulture) ?? "";
        DisableSmartMemoryBox.IsChecked = options.DisableSmartMemory;
        AdvancedArgumentsBox.Text = advanced;
    }

    private string ReadArgumentsText()
    {
        static string Selected(ComboBox box, string[] values) => values[Math.Clamp(box.SelectedIndex, 0, values.Length - 1)];
        var options = new ComfyLaunchOptions(Selected(VramModeBox, ComfyLaunchArguments.VramModes), null,
            (DisableSmartMemoryBox.IsChecked == true), Selected(PrecisionBox, ComfyLaunchArguments.Precisions),
            Selected(AttentionBox, ComfyLaunchArguments.Attentions), Selected(ManagerBox, ComfyLaunchArguments.Managers));
        var arguments = ComfyLaunchArguments.WithOptions(options, [], validate: false);
        if (!string.IsNullOrWhiteSpace(ReserveVramBox.Text)) { arguments.Add("--reserve-vram"); arguments.Add(ReserveVramBox.Text.Trim()); }
        return (ComfyLaunchArguments.Format(arguments) + " " + AdvancedArgumentsBox.Text).Trim();
    }

    private async Task UpdateArgumentsPreviewAsync()
    {
        previewRequest?.Cancel();
        using var request = new CancellationTokenSource();
        previewRequest = request;
        var token = request.Token;
        HashSet<string>? supported = null;
        try
        {
            // Coalesce typing before taking a UI snapshot. Both resolving an imported
            // environment and reading its CLI parser can touch a slow external drive.
            await Task.Delay(90, token);
            token.ThrowIfCancellationRequested();
            var preview = State.Config.Clone();
            var environment = State.PendingEnvironmentFields;
            var arguments = ReadArgumentsText();
            preview.ComfyPort = (int)(ComfyPortBox.Value ?? preview.ComfyPort);
            preview.WebPort = (int)(WebPortBox.Value ?? preview.WebPort);
            var command = await Task.Run(() =>
            {
                if (environment is not null)
                    (preview.ComfyRoot, preview.Python) = environment.ResolveTarget(preview.ComfyRoot);
                token.ThrowIfCancellationRequested();
                supported = ComfyLaunchArguments.SupportedOptions(preview.ComfyRoot);
                token.ThrowIfCancellationRequested();
                preview.ComfyArguments = ComfyLaunchArguments.Parse(arguments);
                if (preview.ReadOnlyConnection)
                {
                    var launch = ServiceManager.CreateLaunchRequest(preview);
                    return ComfyLaunchArguments.Format(new[] { launch.Python }.Concat(launch.Arguments));
                }
                var args = ComfyLaunchArguments.Build(preview);
                var python = string.IsNullOrWhiteSpace(preview.Python) ? "python.exe" : preview.Python;
                return ComfyLaunchArguments.Format(new[] { python }.Concat(args));
            }, token);
            if (token.IsCancellationRequested) return;
            ArgumentsPreviewBox.Text = command;
            ArgumentsErrorText.Text = "";
            ArgumentsErrorText.IsVisible = false;
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception ex) when (ex is InvalidDataException or IOException or ArgumentException or UnauthorizedAccessException or InvalidOperationException)
        {
            if (token.IsCancellationRequested) return;
            ArgumentsPreviewBox.Text = "请先修正启动参数。";
            ArgumentsErrorText.Text = ex.Message;
            ArgumentsErrorText.IsVisible = true;
        }
        finally
        {
            if (previewRequest == request)
            {
                previewRequest = null;
                if (active && !token.IsCancellationRequested) UpdateArgumentAvailability(supported);
            }
        }
    }

    private void UpdateArgumentAvailability(HashSet<string>? supported)
    {
        foreach (var (box, values) in new[] { (VramModeBox, ComfyLaunchArguments.VramModes), (PrecisionBox, ComfyLaunchArguments.Precisions), (AttentionBox, ComfyLaunchArguments.Attentions), (ManagerBox, ComfyLaunchArguments.Managers) })
            for (var i = 0; i < values.Length; i++)
                ((ComboBoxItem)box.Items[i]!).IsEnabled = values[i].Length == 0 || supported is null || supported.Contains(values[i]);
        // Keep an existing unsupported value editable so it can be cleared rather than silently discarded.
        ReserveVramBox.IsEnabled = supported is null || supported.Contains("--reserve-vram") || !string.IsNullOrEmpty(ReserveVramBox.Text);
        DisableSmartMemoryBox.IsEnabled = supported is null || supported.Contains("--disable-smart-memory") || (DisableSmartMemoryBox.IsChecked == true);
        ArgumentsSupportText.Text = supported is null
            ? "尚未读取到该环境的参数定义；先展示常用选项，安装完成后启动前会再次校验。"
            : "已按所选 ComfyUI 版本禁用不支持的常用选项。已有高级参数会保留。";
        if (State.Config.ReadOnlyConnection)
            ArgumentsSupportText.Text += "仅允许启动时会跳过 Manager，保留已保存的设置。";
    }

    private void Arguments_SelectionChanged(object? sender, SelectionChangedEventArgs e) => SyncConfig();
    private void Arguments_TextChanged(object? sender, TextChangedEventArgs e) => SyncConfig();
    private void Arguments_Toggled(object? sender, RoutedEventArgs e) => SyncConfig();

    private void Theme_Changed(object? sender, SelectionChangedEventArgs e)
    {
        if (loading || State.Busy) return;
        SyncConfig();
        Shell.ApplyTheme(State.PendingSettingsFields?.Theme);
    }

    private void Port_Changed(object? sender, NumericUpDownValueChangedEventArgs args) => SyncConfig();
    private void Startup_Changed(object? sender, RoutedEventArgs e) => SyncConfig();

    private async void Save_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        SyncConfig();
        await State.Run(_ =>
        {
            // Saving defaults explicitly also means Manager "off" is an intentional choice.
            State.Config.LaunchArgumentsConfigured = true;
            State.Save();
            viewModel.HasChanges = false;
            Shell.ApplyTheme();
            State.SetStatus("设置已保存。", MessageTone.Success);
            return Task.CompletedTask;
        });
    }

    internal Action<string, string> WriteCredential { get; set; } = WindowsCredentials.Save;
    private string? CredentialHost => (CredHostBox.SelectedItem as ComboBoxItem)?.Content as string;

    private void CredHost_Changed(object? sender, SelectionChangedEventArgs e)
    {
        CredTokenBox.Text = "";
        CredTokenCard.Description = CredentialHost == "animadex.net" ? "AnimaDex 凭据在下次启动工作台时生效。" : "";
    }

    private void CredToken_Changed(object? sender, TextChangedEventArgs e) =>
        CredSave.IsEnabled = !string.IsNullOrWhiteSpace(CredTokenBox.Text);

    private void CredSave_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy || CredentialHost is not { } host || string.IsNullOrWhiteSpace(CredTokenBox.Text)) return;
        UpdateCredential(host, CredTokenBox.Text.Trim());
    }

    private async void CredDelete_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy || CredentialHost is not { } host) return;
        if (await Dialogs.Confirm(Shell, "删除凭据", $"从 Windows 凭据管理器中删除 {host} 的令牌？", "删除", kind: DialogKind.Destructive)
            && active && !State.Busy && CredentialHost == host)
            UpdateCredential(host, "");
    }

    private void UpdateCredential(string host, string token)
    {
        try
        {
            WriteCredential(host, token);
            CredTokenBox.Text = "";
            var action = token.Length == 0 ? "已删除" : "已保存";
            var hint = host == "animadex.net" ? "下次启动工作台时生效。" : "";
            State.SetStatus($"{host} 凭据{action}。{hint}", MessageTone.Success);
        }
        catch (Exception ex) { State.AppendLog(ex.Message); State.SetStatus(ex.Message, MessageTone.Error); }
    }

    private void OpenLogs_Click(object? sender, RoutedEventArgs e) => State.OpenLogDirectories();

    private void Shortcut_Click(object? sender, RoutedEventArgs e)
    {
        if (State.Busy) return;
        try { State.CreateDesktopShortcut(); }
        catch (Exception ex) { State.AppendLog(ex.Message); State.SetStatus(ex.Message, MessageTone.Error); }
    }

    private async Task RunVersionTask(Func<CancellationToken, Task> action)
    {
        if (State.Busy) return;
        SyncConfig();
        await State.Run(action);
    }
    private async void ApplyVersion_Click(object? sender, RoutedEventArgs e) => await RunVersionTask(State.ApplyBundledVersionAsync);
    private async void Rollback_Click(object? sender, RoutedEventArgs e) => await RunVersionTask(State.RollbackVersionAsync);
}
