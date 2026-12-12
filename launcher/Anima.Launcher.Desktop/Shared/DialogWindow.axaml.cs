using Avalonia.Animation;
using Avalonia.Media.Transformation;

namespace Anima.Launcher;

public sealed partial class DialogWindow : Window
{
    public DialogWindow() => InitializeComponent();

    internal DialogWindow(Window owner, string title, object content, DialogKind kind,
        string? primary, string close, ContentDialogButton defaultButton) : this()
    {
        Title = Heading.Text = title;
        Icon = owner.Icon;
        // Size the visible panel independently of the transparent space for its shadow.
        var panelWidth = kind is DialogKind.Editor or DialogKind.Checklist or DialogKind.Authorization ? 630 : 420;
        var shadow = DialogSurface.Margin;
        Width = Math.Clamp(owner.Bounds.Width - 64, 320, panelWidth) + shadow.Left + shadow.Right;
        MaxHeight = Math.Max(240, owner.Bounds.Height - 64) + shadow.Top + shadow.Bottom;
        Marker.Classes.Set("alert", kind is DialogKind.Error or DialogKind.Destructive);
        Glyph.Data = Geometry.Parse(kind switch
        {
            DialogKind.Authorization => "M12,2 L21,6 V11 C21,16 17,20 12,22 C7,20 3,16 3,11 V6 Z M8,12 L11,15 L16,9",
            DialogKind.Destructive => "M12,3 L22,20 H2 Z M12,9 V13 M12,16 V16.25",
            DialogKind.Error => "M12,2 A10,10 0 1 1 12,22 A10,10 0 1 1 12,2 Z M12,7 V13 M12,17 V17.25",
            DialogKind.Editor => "M3,7 H7 M13,7 H21 M3,17 H11 M17,17 H21 M7,7 A3,3 0 1 0 13,7 A3,3 0 1 0 7,7 M11,17 A3,3 0 1 0 17,17 A3,3 0 1 0 11,17",
            DialogKind.Checklist => "M3,6 L5,8 L9,4 M12,6 H21 M3,13 L5,15 L9,11 M12,13 H21 M12,20 H21",
            _ => "M12,2 A10,10 0 1 1 12,22 A10,10 0 1 1 12,2 Z M12,11 V17 M12,7 V7.25"
        });

        var body = content as ScrollViewer ?? new ScrollViewer { Content = content };
        body.HorizontalContentAlignment = HorizontalAlignment.Stretch;
        body.HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled;
        // Keep the overlay thumb clear of selection handles and field borders.
        body.Margin = new Thickness(0, 0, -10, 0);
        body.Padding = new Thickness(0, 0, 12, 0);
        BodyHost.Child = body;
        BodyHost.Classes.Set("DialogMessage", kind is DialogKind.Error or DialogKind.Authorization ||
            kind == DialogKind.Checklist && body.Content is SelectableTextBlock);
        BodyHost.Classes.Set("error", kind == DialogKind.Error);
        BodyHost.Classes.Set("authorization", kind == DialogKind.Authorization);

        Dismiss.Content = close;
        Dismiss.IsDefault = defaultButton == ContentDialogButton.Close;
        Accept.Content = primary;
        Accept.IsVisible = primary is not null;
        Accept.IsDefault = !Dismiss.IsDefault;
        var initial = Dismiss.IsDefault ? Dismiss : Accept;
        Accept.Classes.Set("Destructive", kind == DialogKind.Destructive);
        if (Dismiss.IsDefault || kind != DialogKind.Destructive) initial.Classes.Add("StudioPrimaryButtonStyle");
        Dismiss.Click += (_, _) => Close(ContentDialogResult.None);
        Opened += (_, _) =>
        {
            initial.Focus();
            if (MotionPreferences.AllowTransitions && IsVisible && WindowState != WindowState.Minimized)
                AnimateEntrance();
        };
    }

    internal void ShowValidation(string? message)
    {
        ValidationText.Text = message;
        ValidationPanel.IsVisible = !string.IsNullOrEmpty(message);
        ValidationScroll.Offset = default;
    }

    private void AnimateEntrance()
    {
        var duration = TimeSpan.FromMilliseconds(200);
        var start = TransformOperations.CreateBuilder(2);
        start.AppendTranslate(0, 6);
        start.AppendScale(.98, .98);
        DialogSurface.RenderTransform = start.Build();
        DialogSurface.Opacity = .45;
        DialogSurface.Transitions =
        [
            new DoubleTransition { Property = OpacityProperty, Duration = duration, Easing = MotionPreferences.EaseOut },
            new TransformOperationsTransition { Property = RenderTransformProperty, Duration = duration, Easing = MotionPreferences.EaseOut }
        ];
        DialogSurface.RenderTransform = TransformOperations.Identity;
        DialogSurface.Opacity = 1;
    }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if ((change.Property == WindowStateProperty || change.Property == IsVisibleProperty) &&
            (!IsVisible || WindowState == WindowState.Minimized) && DialogSurface is { Transitions: not null })
            MotionPreferences.Finish(DialogSurface);
    }
}
