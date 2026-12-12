using Anima.Launcher.Core;
using Avalonia.Animation;
using Avalonia.Animation.Easings;

namespace Anima.Launcher;

// Keep Value and the automation peer accurate. Only the rendered fill catches up.
internal sealed class ProgressMotion : AvaloniaObject
{
    public static readonly AttachedProperty<DownloadTaskStatus?> StatusProperty =
        AvaloniaProperty.RegisterAttached<ProgressMotion, ProgressBar, DownloadTaskStatus?>("Status");
    public static DownloadTaskStatus? GetStatus(ProgressBar bar) => bar.GetValue(StatusProperty);
    public static void SetStatus(ProgressBar bar, DownloadTaskStatus? status) => bar.SetValue(StatusProperty, status);
    internal static void SetRunning(ProgressBar bar, bool running) =>
        SetStatus(bar, running ? DownloadTaskStatus.Running : DownloadTaskStatus.Paused);

    private static bool initialized;
    internal static void Initialize()
    {
        if (initialized) return;
        initialized = true;
        StatusProperty.Changed.AddClassHandler<ProgressBar>((bar, _) => Synchronize(bar));
        ProgressBar.IsIndeterminateProperty.Changed.AddClassHandler<ProgressBar>((bar, _) => Synchronize(bar));
        Control.LoadedEvent.AddClassHandler<ProgressBar>((bar, _) => Synchronize(bar));
        ProgressBar.ValueProperty.Changed.AddClassHandler<ProgressBar>(OnValueChanged);
    }

    internal static void Synchronize(ProgressBar bar)
    {
        Reset(bar);
        bar.Classes.Set("still", bar.IsIndeterminate && (GetStatus(bar) is not (null or DownloadTaskStatus.Running) ||
            !MotionPreferences.AllowTransitions ||
            TopLevel.GetTopLevel(bar) is not Window { IsVisible: true, WindowState: not WindowState.Minimized }));
    }

    private static Control? Indicator(ProgressBar bar) =>
        bar.GetVisualDescendants().OfType<Control>().FirstOrDefault(c => c.Name == "PART_Indicator");

    private sealed class FillTransition : DoubleTransition
    {
        public FillTransition()
        {
            Property = ScaleTransform.ScaleXProperty;
            Duration = PresentationRefreshGate.Interval;
            Easing = new LinearEasing();
        }
    }

    private static void Reset(ProgressBar bar)
    {
        if (Indicator(bar) is not { RenderTransform: ScaleTransform { Transitions: [FillTransition] } scale } fill) return;
        scale.Transitions = null;
        fill.ClearValue(Visual.RenderTransformProperty);
        fill.ClearValue(Visual.RenderTransformOriginProperty);
    }

    private static void OnValueChanged(ProgressBar bar, AvaloniaPropertyChangedEventArgs change)
    {
        if (bar.IsIndeterminate || GetStatus(bar) != DownloadTaskStatus.Running) return;
        if (change.OldValue is not double previous || previous >= bar.Value || bar.Value <= bar.Minimum ||
            !bar.IsLoaded || !bar.IsEffectivelyVisible || !MotionPreferences.AllowTransitions ||
            TopLevel.GetTopLevel(bar) is not Window { IsVisible: true, WindowState: not WindowState.Minimized })
        {
            Reset(bar);
            return;
        }
        if (Indicator(bar) is not { } fill) return;
        // A second update may arrive mid-frame. Resume from the visible fraction,
        // never from the previous update's requested endpoint.
        var scale = fill.RenderTransform as ScaleTransform;
        if (fill.RenderTransform is not null && scale?.Transitions is not [FillTransition]) return;
        var displayed = (previous - bar.Minimum) * (scale?.ScaleX ?? 1);
        scale ??= new ScaleTransform();
        scale.Transitions = null;
        scale.ScaleX = Math.Clamp(displayed / (bar.Value - bar.Minimum), 0, 1);
        fill.RenderTransformOrigin = RelativePoint.TopLeft;
        fill.RenderTransform = scale;
        scale.Transitions = [new FillTransition()];
        scale.ScaleX = 1;
    }
}
