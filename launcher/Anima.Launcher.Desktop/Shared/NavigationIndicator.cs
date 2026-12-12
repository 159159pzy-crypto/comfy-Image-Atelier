using Avalonia.Animation;

namespace Anima.Launcher;

// X and width travel together. Painting inside a fixed overlay keeps the rail and
// its hit targets stationary, even when the two labels have different lengths.
public sealed class NavigationIndicator : Control
{
    public static readonly StyledProperty<IBrush?> BackgroundProperty =
        Border.BackgroundProperty.AddOwner<NavigationIndicator>();
    public static readonly StyledProperty<BoxShadows> BoxShadowProperty =
        Border.BoxShadowProperty.AddOwner<NavigationIndicator>();
    public IBrush? Background { get => GetValue(BackgroundProperty); set => SetValue(BackgroundProperty, value); }
    public BoxShadows BoxShadow { get => GetValue(BoxShadowProperty); set => SetValue(BoxShadowProperty, value); }

    internal static readonly StyledProperty<Vector> SegmentProperty =
        AvaloniaProperty.Register<NavigationIndicator, Vector>("Segment");

    internal Vector Segment => GetValue(SegmentProperty);
    private Vector target;

    static NavigationIndicator() =>
        AffectsRender<NavigationIndicator>(SegmentProperty, BackgroundProperty, BoxShadowProperty);

    internal void Place(Rect bounds, bool animate)
    {
        var next = new Vector(bounds.X, bounds.Width);
        if (next == target && (animate || !IsAnimating(SegmentProperty))) return;
        if (animate && target.Y > 0 && next.Y > 0)
        {
            Transitions ??= [new VectorTransition
            {
                Property = SegmentProperty, Easing = MotionPreferences.EaseInOut,
                Duration = TimeSpan.FromMilliseconds(240)
            }];
        }
        else Transitions = null;

        target = next;
        SetValue(SegmentProperty, target);
    }

    public override void Render(DrawingContext context)
    {
        var segment = Segment;
        if (segment.Y <= 0 || Bounds.Height <= 0) return;
        var rect = new Rect(segment.X, 0, segment.Y, Bounds.Height);
        context.DrawRectangle(Background, null, rect, rect.Height / 2, rect.Height / 2, BoxShadow);
    }
}
