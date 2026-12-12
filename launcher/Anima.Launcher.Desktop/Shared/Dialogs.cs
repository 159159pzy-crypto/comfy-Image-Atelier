namespace Anima.Launcher;

public enum InfoBarSeverity { Informational, Warning, Error }

public sealed class InfoBar : Border
{
    private readonly SelectableTextBlock text = new() { FontSize = 13, TextWrapping = TextWrapping.Wrap };
    private string title = "", message = "";
    private InfoBarSeverity severity;
    public InfoBar()
    {
        CornerRadius = new(18);
        Padding = new(16, 12);
        Child = new ScrollViewer { MaxHeight = 155, Content = text };
        ActualThemeVariantChanged += (_, _) => Paint();
        AttachedToVisualTree += (_, _) => Paint();
    }
    public bool IsOpen { get => IsVisible; set => IsVisible = value; }
    public string Title { get => title; set { title = value; Refresh(); } }
    public string Message { get => message; set { message = value; Refresh(); } }
    public InfoBarSeverity Severity { get => severity; set { severity = value; Paint(); } }

    private void Refresh()
    {
        text.Text = title.Length > 0 ? title + "  " + message : message;
        Avalonia.Automation.AutomationProperties.SetName(this, message);
    }
    private void Paint()
    {
        var color = severity switch { InfoBarSeverity.Error => "Danger", InfoBarSeverity.Warning => "Warning", _ => "Accent" };
        if (this.TryFindResource($"Studio{color}SoftBrush", ActualThemeVariant, out var fill)) Background = fill as IBrush;
        var inkKey = color == "Accent" ? "StudioAccentInkBrush" : $"Studio{color}Brush";
        if (this.TryFindResource(inkKey, ActualThemeVariant, out var ink)) text.Foreground = ink as IBrush;
    }
}

internal enum ContentDialogResult { None, Primary }
internal enum ContentDialogButton { Primary, Close }

internal sealed class ConfirmationEventArgs : EventArgs
{
    private TaskCompletionSource? pending;
    internal bool Cancel { get; set; }
    internal ConfirmationEventArgs GetDeferral()
    {
        pending = new(TaskCreationOptions.RunContinuationsAsynchronously);
        return this;
    }
    internal void Complete() => pending?.TrySetResult();
    internal Task WaitAsync() => pending?.Task ?? Task.CompletedTask;
}

internal sealed class Confirmation(Window owner, string title, object content, string? primary, string close, ContentDialogButton defaultButton)
{
    internal event EventHandler<ConfirmationEventArgs>? PrimaryButtonClick;
    internal async Task<ContentDialogResult> ShowAsync()
    {
        var width = Math.Max(320, Math.Min(630, owner.Bounds.Width - 60));
        var dialog = new Window
        {
            Classes = { "Confirmation" },
            Title = title, Width = width, MaxHeight = Math.Max(240, owner.Bounds.Height - 70),
            WindowStartupLocation = WindowStartupLocation.CenterOwner, SizeToContent = SizeToContent.Height,
            CanResize = true, ShowInTaskbar = false, Icon = owner.Icon, MinWidth = Math.Min(width, 340)
        };
        TextOptions.SetTextRenderingMode(dialog, TextRenderingMode.Antialias);
        var layout = new Grid { RowDefinitions = new("Auto,*,Auto"), RowSpacing = 18 };
        var heading = new TextBlock { Text = title, FontWeight = FontWeight.SemiBold, FontSize = 20, TextWrapping = TextWrapping.Wrap };
        var body = content as ScrollViewer ?? new ScrollViewer { Content = content };
        var buttons = new WrapPanel { ItemSpacing = 10, LineSpacing = 8, HorizontalAlignment = HorizontalAlignment.Right };
        var cancel = new Button { Content = close, VerticalAlignment = VerticalAlignment.Center, IsCancel = true, IsDefault = defaultButton == ContentDialogButton.Close };
        var accept = new Button { Content = primary, VerticalAlignment = VerticalAlignment.Center, IsDefault = !cancel.IsDefault, IsVisible = primary is not null };
        (cancel.IsDefault ? cancel : accept).Classes.Add("StudioPrimaryButtonStyle");
        cancel.Click += (_, _) => dialog.Close(ContentDialogResult.None);
        var saving = false;
        dialog.Closing += (_, args) => args.Cancel = saving;
        accept.Click += async (_, _) =>
        {
            if (saving) return;
            saving = true;
            buttons.IsEnabled = false;
            var args = new ConfirmationEventArgs();
            try
            {
                PrimaryButtonClick?.Invoke(this, args);
                await args.WaitAsync();
            }
            finally { saving = false; buttons.IsEnabled = true; }
            if (!args.Cancel) dialog.Close(ContentDialogResult.Primary);
        };
        buttons.Children.Add(cancel);
        buttons.Children.Add(accept);
        Grid.SetRow(body, 1); Grid.SetRow(buttons, 2);
        layout.Children.Add(heading); layout.Children.Add(body); layout.Children.Add(buttons);
        dialog.Content = new Border { Classes = { "StudioPanelStyle" }, Margin = new(8), Padding = new(15), Child = layout };
        dialog.Opened += (_, _) => (cancel.IsDefault ? cancel : accept).Focus();
        return await dialog.ShowDialog<ContentDialogResult>(owner);
    }
}

internal static class Dialogs
{
    public static Confirmation Create(Window root, string title, object content, string? primary = null, string close = "取消",
        ContentDialogButton defaultButton = ContentDialogButton.Primary) =>
        new(root, title, content, primary, close, primary is null ? ContentDialogButton.Close : defaultButton);

    private static ScrollViewer Message(Window owner, string message) => new()
    {
        MaxHeight = Math.Clamp(owner.Bounds.Height - 265, 120, 500),
        Content = new SelectableTextBlock { Text = message, TextWrapping = TextWrapping.Wrap }
    };

    internal static async Task<bool> Confirm(Window root, string title, string message, string yes = "确定", string no = "取消") =>
        await Create(root, title, Message(root, message), yes, no).ShowAsync() == ContentDialogResult.Primary;
    internal static async Task<bool> ConfirmCancel(Window root, string title, string message, string primary = "确定") =>
        await Create(root, title, Message(root, message), primary, defaultButton: ContentDialogButton.Close).ShowAsync() == ContentDialogResult.Primary;
    internal static async Task Error(Window root, string message, string title = "操作未完成") =>
        await Create(root, title, Message(root, message), close: "关闭").ShowAsync();
}
