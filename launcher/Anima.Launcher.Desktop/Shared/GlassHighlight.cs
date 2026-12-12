using Avalonia.Animation;
using Avalonia.Media.Immutable;

namespace Anima.Launcher;

/// <summary>Specular light behind a button's content. The button owns all input and capture.</summary>
public sealed class GlassHighlight : Control
{
    // Animate the two components together so a release can interrupt a press in progress.
    internal static readonly StyledProperty<Vector> LightingProperty =
        AvaloniaProperty.Register<GlassHighlight, Vector>("Lighting");

    internal static readonly StyledProperty<Point> SpotProperty =
        AvaloniaProperty.Register<GlassHighlight, Point>("Spot");
    private static readonly IBrush sheen = Light(0x16FFFFFF);
    private static readonly IBrush sky = Light(0x3C89BDFF);
    private readonly VectorTransition transition = new() { Property = LightingProperty, Easing = MotionPreferences.EaseOut };
    private readonly PointTransition follow = new()
    {
        Property = SpotProperty, Duration = TimeSpan.FromMilliseconds(75), Easing = MotionPreferences.EaseOut
    };
    private Button? button;

    internal Point PointerPosition { get; private set; }
    internal double Intensity => GetValue(LightingProperty).X;
    internal double Compression => GetValue(LightingProperty).Y;

    static GlassHighlight() => AffectsRender<GlassHighlight>(LightingProperty, SpotProperty);

    public GlassHighlight()
    {
        IsHitTestVisible = false;
        ActualThemeVariantChanged += (_, _) => InvalidateVisual();
    }

    private static IBrush Light(uint color) => new ImmutableRadialGradientBrush(
        [new(0, Color.FromUInt32(color)), new(1, Color.FromUInt32(color & 0x00FFFFFF))],
        radiusX: new RelativeScalar(.5, RelativeUnit.Relative), radiusY: new RelativeScalar(.5, RelativeUnit.Relative));

    protected override void OnAttachedToVisualTree(VisualTreeAttachmentEventArgs e)
    {
        base.OnAttachedToVisualTree(e);
        if (TemplatedParent is not Button owner) return;
        button = owner;
        button.PropertyChanged += ButtonChanged;
        button.PointerEntered += TrackPointer;
        button.PointerMoved += TrackPointer;
        if (button.IsPointerOver || button.IsPressed) UpdateLight();
    }

    protected override void OnDetachedFromVisualTree(VisualTreeAttachmentEventArgs e)
    {
        if (button is not null)
        {
            button.PropertyChanged -= ButtonChanged;
            button.PointerEntered -= TrackPointer;
            button.PointerMoved -= TrackPointer;
            button = null;
        }
        Transitions = null;
        ClearValue(LightingProperty);
        ClearValue(SpotProperty);
        PointerPosition = default;
        base.OnDetachedFromVisualTree(e);
    }

    private void ButtonChanged(object? sender, AvaloniaPropertyChangedEventArgs e)
    {
        if (e.Property == IsPointerOverProperty || e.Property == Button.IsPressedProperty ||
            e.Property == IsEffectivelyEnabledProperty)
            UpdateLight();
    }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs e)
    {
        base.OnPropertyChanged(e);
        if (e.Property == IsVisibleProperty) UpdateLight();
    }

    private void UpdateLight()
    {
        if (button is null) return;
        var enabled = button.IsEffectivelyEnabled && IsVisible;
        var pressed = enabled && button.IsPressed && button.IsPointerOver;
        var lit = pressed || (enabled && button.IsPointerOver);
        if (enabled && MotionPreferences.AllowTransitions)
        {
            transition.Duration = pressed ? TimeSpan.FromMilliseconds(100) :
                Compression > 0 ? TimeSpan.FromMilliseconds(160) : MotionPreferences.Hover;
            Transitions ??= [transition, follow];
        }
        else Transitions = null;
        SetValue(LightingProperty, new Vector(lit ? 1 : 0, pressed ? 1 : 0));
    }

    private void TrackPointer(object? sender, PointerEventArgs e)
    {
        if (!IsVisible || !IsEffectivelyEnabled || e.Pointer.Type == PointerType.Touch) return;
        var position = e.GetPosition(this);
        if (PointerPosition == position || !IsPointerInside(position)) return;
        PointerPosition = position;
        if (Transitions is not null) SetValue(SpotProperty, position);
    }

    private bool IsPointerInside(Point point) => new Rect(Bounds.Size).Contains(point);

    public override void Render(DrawingContext context)
    {
        if (button is null || Intensity <= 0 || Bounds.Width <= 0 || Bounds.Height <= 0) return;
        var size = Bounds.Size;
        var radius = Math.Min(button.CornerRadius.TopLeft, Math.Min(size.Width, size.Height) / 2);
        var mid = size.Width / 2;
        var p = Transitions is null ? new Point(mid, size.Height / 2) : GetValue(SpotProperty);
        var x = mid + (Math.Clamp(p.X, radius * .7, size.Width - radius * .7) - mid) * (1 - Compression);
        var y = size.Height * .31 + (Math.Clamp(p.Y, 0, size.Height) - size.Height / 2) * .42 * (1 - Compression);
        var spread = Math.Min(size.Width * .56, size.Height * 1.75) * (1 - .42 * Compression);
        var lightNav = ActualThemeVariant == ThemeVariant.Light && button.Classes.Contains("StudioNavButtonStyle");

        using var clip = context.PushClip(new RoundedRect(new Rect(size), radius));
        using var fade = context.PushOpacity(Intensity);
        context.DrawEllipse(lightNav ? sky : sheen, null, new Point(x, y), spread, size.Height * .85);
    }
}
