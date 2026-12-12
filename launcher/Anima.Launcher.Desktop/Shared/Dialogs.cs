using Avalonia.Animation;
using Avalonia.Controls.Documents;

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
    public bool IsOpen
    {
        get => IsVisible;
        set
        {
            if (IsVisible == value) return;
            IsVisible = value;
            Transitions = null;
            if (value && IsLoaded && IsEffectivelyVisible && MotionPreferences.AllowTransitions)
            {
                Opacity = .66;
                Transitions = [new DoubleTransition { Property = OpacityProperty, Duration = TimeSpan.FromMilliseconds(140), Easing = MotionPreferences.EaseOut }];
            }
            Opacity = 1;
        }
    }
    public string Title { get => title; set { if (title != value) { title = value; Refresh(); } } }
    public string Message { get => message; set { if (message != value) { message = value; Refresh(); } } }
    public InfoBarSeverity Severity { get => severity; set { severity = value; Paint(); } }

    private void Refresh()
    {
        var runs = text.Inlines!;
        runs.Clear();
        if (title.Length > 0) runs.Add(new Run(title + "  ") { FontWeight = FontWeight.SemiBold });
        runs.Add(new Run(message));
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
    internal string? ValidationMessage { get; private set; }
    internal void Reject(string message)
    {
        Cancel = true;
        ValidationMessage = message;
    }
    internal ConfirmationEventArgs GetDeferral()
    {
        pending = new(TaskCreationOptions.RunContinuationsAsynchronously);
        return this;
    }
    internal void Complete() => pending?.TrySetResult();
    internal Task WaitAsync() => pending?.Task ?? Task.CompletedTask;
}

internal sealed class Confirmation(Window owner, string title, object content, string? primary, string close,
    ContentDialogButton defaultButton, DialogKind kind)
{
    internal event EventHandler<ConfirmationEventArgs>? PrimaryButtonClick;
    internal async Task<ContentDialogResult> ShowAsync()
    {
        var dialog = new DialogWindow(owner, title, content, kind, primary, close, defaultButton);
        var saving = false;
        dialog.Closing += (_, args) => args.Cancel = saving;
        dialog.Accept.Click += async (_, _) =>
        {
            if (saving) return;
            saving = true;
            dialog.Actions.IsEnabled = false;
            dialog.ShowValidation(null);
            var args = new ConfirmationEventArgs();
            try
            {
                PrimaryButtonClick?.Invoke(this, args);
                await args.WaitAsync();
            }
            finally { saving = false; dialog.Actions.IsEnabled = true; }
            if (args.Cancel) dialog.ShowValidation(args.ValidationMessage);
            else dialog.Close(ContentDialogResult.Primary);
        };
        var scrim = (owner as MainWindow)?.DialogScrim;
        scrim?.IsVisible = true;
        try
        {
            return await dialog.ShowDialog<ContentDialogResult>(owner);
        }
        finally
        {
            // A tray action can open another confirmation while the first is still pending.
            scrim?.IsVisible = owner.OwnedWindows.Any(window => window is DialogWindow { IsVisible: true });
        }
    }
}

internal static class Dialogs
{
    public static Confirmation Create(Window root, string title, object content, string? primary = null, string close = "取消",
        ContentDialogButton? defaultButton = null, DialogKind kind = DialogKind.Standard)
    {
        var action = defaultButton ?? (kind == DialogKind.Destructive ? ContentDialogButton.Close : ContentDialogButton.Primary);
        return new(root, title, content, primary, close, primary is null ? ContentDialogButton.Close : action, kind);
    }

    private static ScrollViewer Message(Window owner, string message) => new()
    {
        MaxHeight = Math.Clamp(owner.Bounds.Height - 265, 120, 500),
        Content = new SelectableTextBlock { Text = message, TextWrapping = TextWrapping.Wrap, FontSize = 14, LineHeight = 22 }
    };

    internal static async Task<bool> Confirm(Window root, string title, string message, string yes = "确定", string no = "取消", DialogKind kind = DialogKind.Standard) =>
        await Create(root, title, Message(root, message), yes, no, kind: kind).ShowAsync() == ContentDialogResult.Primary;
    internal static async Task<bool> ConfirmCancel(Window root, string title, string message, string primary = "确定", DialogKind kind = DialogKind.Standard) =>
        await Create(root, title, Message(root, message), primary, defaultButton: ContentDialogButton.Close, kind: kind).ShowAsync() == ContentDialogResult.Primary;
    internal static async Task Error(Window root, string message, string title = "操作未完成") =>
        await Create(root, title, Message(root, message), close: "关闭", kind: DialogKind.Error).ShowAsync();
}
