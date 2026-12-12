using Avalonia.Animation;
using System.Runtime.CompilerServices;

namespace Anima.Launcher;

internal static class ButtonMotion
{
    // Keep the button's own bounds, hit target, focus adorner and layout transform intact.
    private static readonly ConditionalWeakTable<Control, ScaleTransform> Scales = new();
    private static bool initialized;

    internal static void Initialize()
    {
        if (initialized) return;
        initialized = true;
        Button.TemplateAppliedEvent.AddClassHandler<Button>(OnTemplateApplied);
        Button.PointerPressedEvent.AddClassHandler<Button>(OnPressed, RoutingStrategies.Bubble, handledEventsToo: true);
        Button.IsPressedProperty.Changed.AddClassHandler<Button>((button, _) =>
        {
            if (!button.IsPressed) Release(button);
        });
        Button.IsEffectivelyEnabledProperty.Changed.AddClassHandler<Button>((button, _) =>
        {
            if (!button.IsEffectivelyEnabled) Release(button);
        });
    }

    private static void OnTemplateApplied(Button button, TemplateAppliedEventArgs args)
    {
        // Checkboxes, repeat buttons, links and toggles have their own Fluent feedback.
        if (button.GetType() != typeof(Button) || !MotionPreferences.AllowTransitions) return;
        var surface = args.NameScope.Find("Lens") ?? args.NameScope.Find("PART_ContentPresenter");
        if (surface is not Control { Transitions: null } face) return;
        face.Transitions = [new BrushTransition
        {
            Property = Border.BackgroundProperty, Duration = MotionPreferences.Hover,
            Easing = MotionPreferences.EaseOut
        }];
        // Keep the keyboard focus outline on the presenter instantaneous.
        if (face is Border)
            face.Transitions.Add(new BoxShadowsTransition
            {
                Property = Border.BoxShadowProperty, Duration = MotionPreferences.Hover,
                Easing = MotionPreferences.EaseOut
            });
    }

    private static void OnPressed(Button button, PointerPressedEventArgs args)
    {
        if (button.GetType() != typeof(Button) || !button.IsEffectivelyEnabled ||
            !args.GetCurrentPoint(button).Properties.IsLeftButtonPressed || !MotionPreferences.AllowTransitions ||
            button.GetVisualChildren().FirstOrDefault() is not Control face) return;

        if (!Scales.TryGetValue(face, out var scale))
        {
            if (face.RenderTransform is not null) return;
            scale = new ScaleTransform(1, 1);
            Scales.Add(face, scale);
            face.RenderTransform = scale;
        }
        // A 3% press on a wide setup card moves a whole line of text by several pixels.
        Animate(scale, Math.Max(.97, 1 - 4 / Math.Max(1, face.Bounds.Width)), 100);
    }

    private static void Release(Button button)
    {
        if (button.GetType() != typeof(Button) || button.GetVisualChildren().FirstOrDefault() is not Control face ||
            !Scales.TryGetValue(face, out var scale)) return;
        if (button.IsEffectivelyEnabled && MotionPreferences.AllowTransitions)
            Animate(scale, 1, 160);
        else
        {
            scale.Transitions = null;
            scale.ScaleX = scale.ScaleY = 1;
        }
    }

    private static void Animate(ScaleTransform scale, double target, int milliseconds)
    {
        // Retarget the same transitions, including when another press interrupts the release.
        scale.Transitions ??=
        [
            new DoubleTransition { Property = ScaleTransform.ScaleXProperty, Easing = MotionPreferences.EaseOut },
            new DoubleTransition { Property = ScaleTransform.ScaleYProperty, Easing = MotionPreferences.EaseOut }
        ];
        foreach (DoubleTransition transition in scale.Transitions)
            transition.Duration = TimeSpan.FromMilliseconds(milliseconds);
        scale.ScaleX = scale.ScaleY = target;
    }
}
