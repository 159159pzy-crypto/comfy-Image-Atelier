using Avalonia.Animation;
using Avalonia.Animation.Easings;

namespace Anima.Launcher;

// The inner surface always gets its full measurement. Only this viewport and the
// flow below it change height. In particular, text never scales or rewraps per frame.
public sealed class ExpanderReveal : Decorator
{
    private static readonly SplineEasing OpenEase = new(.32, .72, 0, 1);
    private static readonly StyledProperty<double> TimelineProperty =
        AvaloniaProperty.Register<ExpanderReveal, double>("Timeline");
    private Expander? owner;
    private ToggleButton? header;
    private RotateTransform? arrow;
    private Window? window;
    private bool pointerClick;
    private bool opening;
    private bool resetting;
    private double shownHeight, fullHeight, phase, measuredPhase, fromAngle, fadeFrom;
    private readonly List<Group> groups = [];
    internal bool InMotion => window is not null;

    protected override void OnAttachedToVisualTree(VisualTreeAttachmentEventArgs e)
    {
        base.OnAttachedToVisualTree(e);
        if (TemplatedParent is not Expander expander || this.GetVisualParent() is not DockPanel dock) return;
        owner = expander;
        header = (ToggleButton)dock.Children[0];
        // Bound the pointer gesture to this header's release. Keyboard, automation
        // and code-driven changes (e.g. revealing a validation target) stay instant.
        header.AddHandler(PointerReleasedEvent, Arm, RoutingStrategies.Tunnel, true);
        header.AddHandler(PointerReleasedEvent, Disarm, RoutingStrategies.Bubble, true);
        header.TemplateApplied += HeaderApplied;
        owner.PropertyChanged += OwnerChanged;
        AttachFace();
        Finish();
    }

    protected override void OnDetachedFromVisualTree(VisualTreeAttachmentEventArgs e)
    {
        if (owner is not null && header is not null)
        {
            Finish();
            owner.PropertyChanged -= OwnerChanged;
            header.RemoveHandler(PointerReleasedEvent, Arm);
            header.RemoveHandler(PointerReleasedEvent, Disarm);
            header.TemplateApplied -= HeaderApplied;
        }
        pointerClick = false;
        owner = null;
        header = null;
        arrow = null;
        base.OnDetachedFromVisualTree(e);
    }

    private void Arm(object? sender, PointerReleasedEventArgs e) => pointerClick = true;
    private void Disarm(object? sender, PointerReleasedEventArgs e) => pointerClick = false;
    private void HeaderApplied(object? sender, TemplateAppliedEventArgs e) => AttachFace();

    private void AttachFace()
    {
        if (header is null) return;
        var parts = header.GetVisualDescendants();
        arrow = parts.OfType<Avalonia.Controls.Shapes.Path>().FirstOrDefault(p => p.Name == "ExpandCollapseChevron")
            ?.RenderTransform as RotateTransform;
        if (arrow is not null) arrow.Angle = owner!.IsExpanded ? 180 : 0;
        if (MotionPreferences.AllowTransitions &&
            parts.OfType<Border>().FirstOrDefault(b => b.Name == "ToggleButtonBackground") is { } face)
        {
            face.Transitions = [
                new BrushTransition { Property = Border.BackgroundProperty, Duration = MotionPreferences.Hover, Easing = MotionPreferences.EaseOut },
                new BrushTransition { Property = Border.BorderBrushProperty, Duration = MotionPreferences.Hover, Easing = MotionPreferences.EaseOut },
                new BoxShadowsTransition { Property = Border.BoxShadowProperty, Duration = TimeSpan.FromMilliseconds(100), Easing = MotionPreferences.EaseOut }
            ];
        }
    }

    private void OwnerChanged(object? sender, AvaloniaPropertyChangedEventArgs e)
    {
        if (e.Property == IsVisibleProperty && !owner!.IsVisible && InMotion) Finish();
        if (e.Property != Expander.IsExpandedProperty || owner is null || header is null) return;
        if (!owner.IsExpanded && IsKeyboardFocusWithin) header.Focus();
        if (!pointerClick || !owner.IsLoaded || !owner.IsEffectivelyVisible || !MotionPreferences.AllowTransitions ||
            TopLevel.GetTopLevel(this) is not Window { IsVisible: true, WindowState: not WindowState.Minimized } top)
        {
            Finish();
            return;
        }

        opening = owner.IsExpanded;
        fromAngle = arrow?.Angle ?? (opening ? 0 : 180);
        phase = measuredPhase = 0;
        IsVisible = true;
        IsHitTestVisible = opening;
        header.CornerRadius = TopCorners();
        if (!InMotion)
        {
            window = top;
            top.PropertyChanged += WindowChanged;
            if (opening) PrepareGroups(owner.Content as Control);
        }
        foreach (var group in groups) group.Retarget();
        if (Child is { } child) fadeFrom = child.Opacity;
        resetting = true;
        Transitions = null;
        SetValue(TimelineProperty, 0d);
        Transitions = [new DoubleTransition
        {
            Property = TimelineProperty, Easing = new LinearEasing(),
            Duration = TimeSpan.FromMilliseconds(opening ? 280 : 160)
        }];
        resetting = false;
        SetValue(TimelineProperty, 1d);
        InvalidateMeasure();
    }

    private void WindowChanged(object? sender, AvaloniaPropertyChangedEventArgs e)
    {
        if (window is not null && (!window.IsVisible || window.WindowState == WindowState.Minimized)) Finish();
    }

    protected override void OnGotFocus(FocusChangedEventArgs e)
    {
        base.OnGotFocus(e);
        if (!InMotion || (opening && e.NavigationMethod == NavigationMethod.Pointer)) return;
        if (!opening) header!.Focus();
        Finish();
    }

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if (change.Property != TimelineProperty || resetting || !InMotion) return;
        var time = GetValue(TimelineProperty);
        if (time >= 1 || !IsEffectivelyVisible || !MotionPreferences.AllowTransitions)
        {
            Finish();
            return;
        }
        var elapsed = time * (opening ? 280 : 160);
        // Let the fade lead the close, so a long form doesn't disappear in its first two frames.
        phase = opening ? OpenEase.Ease(time) : MotionPreferences.EaseOut.Ease(time * time);
        if (arrow is not null)
            arrow.Angle = double.Lerp(fromAngle, opening ? 180 : 0,
                MotionPreferences.EaseOut.Ease(opening ? Math.Min(1, elapsed / 220) : time));
        if (Child is not null)
            Child.Opacity = double.Lerp(fadeFrom, opening ? 1 : .35, MotionPreferences.EaseOut.Ease(Math.Min(1, elapsed / 130)));
        if (opening)
            foreach (var group in groups) group.Advance(elapsed);
        InvalidateMeasure();
    }

    private CornerRadius TopCorners() => new(owner!.CornerRadius.TopLeft, owner.CornerRadius.TopRight, 0, 0);

    private void Finish()
    {
        if (window is not null) window.PropertyChanged -= WindowChanged;
        window = null;
        Transitions = null;
        foreach (var group in groups) group.Restore();
        groups.Clear();
        if (Child is not null) Child.Opacity = 1;
        IsVisible = IsHitTestVisible = owner!.IsExpanded;
        if (!IsVisible) shownHeight = 0;
        if (arrow is not null) arrow.Angle = IsVisible ? 180 : 0;
        header!.CornerRadius = IsVisible ? TopCorners() : owner.CornerRadius;
        InvalidateMeasure();
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        var natural = base.MeasureOverride(new Size(availableSize.Width, double.PositiveInfinity));
        fullHeight = natural.Height;
        // Consume each frame's share of the remaining distance even when nested
        // content changes its natural height on every single layout pass.
        if (!InMotion) shownHeight = fullHeight;
        else if (phase > measuredPhase)
        {
            var fraction = (phase - measuredPhase) / (1 - measuredPhase);
            shownHeight = double.Lerp(shownHeight, opening ? fullHeight : 0, fraction);
            measuredPhase = phase;
        }
        return new Size(natural.Width, shownHeight);
    }

    protected override Size ArrangeOverride(Size finalSize)
    {
        Child?.Arrange(new Rect(0, 0, finalSize.Width, fullHeight));
        return finalSize;
    }

    private void PrepareGroups(Control? content)
    {
        if (content is StackPanel stack)
        {
            var cards = stack.Children.OfType<Card>().Where(c => c.IsVisible).Take(3);
            foreach (var card in cards) Add(card, groups.Count);
            if (groups.Count > 0) return;
            // Advanced source forms have adjacent label/editor pairs.
            var row = 0;
            for (var i = 0; i + 1 < stack.Children.Count && row < 3; ++i)
            {
                if (stack.Children[i] is not TextBlock label || stack.Children[i + 1] is not (TextBox or ComboBox)) continue;
                Add(label, row);
                Add(stack.Children[++i], row++);
            }
        }
        if (groups.Count == 0 && content is not null) Add(content, 0);

        void Add(Control c, int index)
        {
            if (!c.IsSet(RenderTransformProperty) && !c.IsSet(OpacityProperty))
                groups.Add(new Group(c, index * 40));
        }
    }

    private sealed class Group
    {
        private readonly Control control;
        private readonly TranslateTransform move = new(0, 6);
        private readonly int delay;
        private double distance;

        internal Group(Control control, int delay)
        {
            this.control = control;
            this.delay = delay;
            control.RenderTransform = move;
            control.Opacity = .55;
        }

        internal void Retarget() => distance = move.Y;
        internal void Advance(double elapsed)
        {
            var t = MotionPreferences.EaseOut.Ease(Math.Clamp((elapsed - delay) / 180, 0, 1));
            move.Y = distance * (1 - t);
            control.Opacity = 1 - .45 * (move.Y / 6);
        }
        internal void Restore()
        {
            control.ClearValue(RenderTransformProperty);
            control.ClearValue(OpacityProperty);
        }
    }
}
