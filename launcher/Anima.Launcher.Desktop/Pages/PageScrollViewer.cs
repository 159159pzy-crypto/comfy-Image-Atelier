using System.Diagnostics;

namespace Anima.Launcher.Pages;

// Smooth only discrete mouse notches on the page. Lists, editors, precision
// deltas, gestures and keyboard navigation keep their native scrolling.
public sealed class PageScrollViewer : ScrollViewer
{
    private const double Notch = 50; // Avalonia's physical scroll distance in DIPs.
    private const double DurationMs = 120;
    private double start, target, displayed;
    private long started;
    private long lastPreciseInput;
    private bool moving;
    private bool framePending;

    protected override Type StyleKeyOverride => typeof(ScrollViewer);

    public PageScrollViewer()
    {
        AddHandler(PointerWheelChangedEvent, Wheel, RoutingStrategies.Tunnel);
        AddHandler(PointerPressedEvent, (_, _) => moving = false, RoutingStrategies.Tunnel);
        DetachedFromVisualTree += (_, _) => moving = false;
    }

    private void Wheel(object? sender, PointerWheelEventArgs e)
    {
        var continuing = moving && Offset.Y == displayed;
        moving = false;
        var delta = e.Delta.Y;
        if (e.Pointer.Type != PointerType.Mouse || e.KeyModifiers != KeyModifiers.None ||
            e.Delta.X != 0 || delta == 0 || !MotionPreferences.AllowTransitions ||
            TopLevel.GetTopLevel(this) is not Window { IsVisible: true, WindowState: not WindowState.Minimized } window)
            return;
        for (var source = e.Source as Visual; source != this; source = source.GetVisualParent())
            if (source is null or ScrollViewer or ScrollBar or TextBox or NumericUpDown or ComboBox or ListBox)
                return;

        // High-resolution wheel streams can mix integral and fractional deltas.
        // Commit any pending distance before handing the stream to Avalonia.
        if (!double.IsInteger(delta) || Stopwatch.GetElapsedTime(lastPreciseInput).TotalMilliseconds < DurationMs)
        {
            lastPreciseInput = Stopwatch.GetTimestamp();
            if (continuing) Offset = new Vector(Offset.X, target);
            return;
        }

        start = displayed = Offset.Y;
        // Accumulate fast turns without queuing animations. Reversing starts
        // at the visible position, ignoring any unfinished forward travel.
        var distance = -delta * Notch;
        var from = continuing && (target - start) * distance > 0 ? target : start;
        target = Math.Clamp(from + distance, 0, ScrollBarMaximum.Y);
        moving = target != start;
        if (!moving) return;
        e.Handled = true;
        started = Stopwatch.GetTimestamp();
        if (framePending) return;
        framePending = true;
        window.RequestAnimationFrame(Advance);
    }

    private void Advance(TimeSpan _)
    {
        framePending = false;
        if (!moving || Offset.Y != displayed || !IsEffectivelyVisible ||
            TopLevel.GetTopLevel(this) is not Window { IsVisible: true, WindowState: not WindowState.Minimized } window)
        {
            moving = false;
            return;
        }
        var t = Math.Min(1, Stopwatch.GetElapsedTime(started).TotalMilliseconds / DurationMs);
        displayed = double.Lerp(start, target, t * (2 - t));
        Offset = new Vector(Offset.X, displayed);
        moving = t < 1 && Offset.Y == displayed;
        if (!moving) return;
        framePending = true;
        window.RequestAnimationFrame(Advance);
    }
}
