using System.Runtime.InteropServices;
using Avalonia.Animation;
using Avalonia.Animation.Easings;
using Avalonia.Media.Transformation;

namespace Anima.Launcher;

internal static class MotionPreferences
{
    // SPI_GETCLIENTAREAANIMATION reflects the Windows accessibility setting.
    [DllImport("user32.dll", EntryPoint = "SystemParametersInfoW")]
    private static extern bool SystemParametersInfo(uint action, uint param, out int enabled, uint flags);

    internal static SplineEasing EaseOut { get; } = new(.23, 1, .32, 1);
    internal static SplineEasing EaseInOut { get; } = new(.77, 0, .175, 1);
    internal static TimeSpan Hover { get; } = TimeSpan.FromMilliseconds(140);
    internal static bool? TransitionsOverride { get; set; }
    internal static bool AllowTransitions => TransitionsOverride ?? (OperatingSystem.IsWindows()
        && SystemParametersInfo(0x1042, 0, out var enabled, 0) && enabled != 0
        && Avalonia.Application.Current?.PlatformSettings?.GetColorValues().ContrastPreference
            != Avalonia.Platform.ColorContrastPreference.High);

    private static bool initialized;
    internal static void InitializeSurfaces()
    {
        if (initialized) return;
        initialized = true;
        Control.LoadedEvent.AddClassHandler<MenuFlyoutPresenter>((menu, _) => RevealMenu(menu));
        TemplatedControl.TemplateAppliedEvent.AddClassHandler<ComboBox>((_, e) =>
        {
            if (e.NameScope.Find("PopupBorder") is Border panel)
                panel.Loaded += (_, _) => RevealMenu(panel);
        });
    }

    private sealed class MenuFade : DoubleTransition
    {
        public MenuFade()
        {
            Property = Visual.OpacityProperty;
            Duration = Hover;
            Easing = EaseOut;
        }
    }

    private static void RevealMenu(Control surface)
    {
        // Popups reuse their presenter. A rapid reopen continues from the visible opacity.
        if (surface.Transitions is not (null or [MenuFade])) return;
        var start = surface.IsAnimating(Visual.OpacityProperty) ? surface.Opacity : .68;
        surface.Transitions = null;
        if (AllowTransitions)
        {
            surface.Opacity = start;
            surface.Transitions = [new MenuFade()];
        }
        surface.Opacity = 1;
    }

    // The single live page owns input immediately. No outgoing tree or delayed switch.
    internal static void Enter(Control page, int stepDirection = 0)
    {
        var duration = TimeSpan.FromMilliseconds(stepDirection == 0 ? 180 : 200);
        var offset = TransformOperations.CreateBuilder(1);
        offset.AppendTranslate(8 * stepDirection, stepDirection == 0 ? 8 : 0);
        page.RenderTransform = offset.Build();
        page.Opacity = .78;
        page.Transitions =
        [
            new DoubleTransition { Property = Visual.OpacityProperty, Duration = duration, Easing = EaseOut },
            new TransformOperationsTransition { Property = Visual.RenderTransformProperty, Duration = duration, Easing = EaseOut }
        ];
        page.RenderTransform = TransformOperations.Identity;
        page.Opacity = 1;
    }

    internal static void Finish(Control page)
    {
        page.Transitions = null;
        page.RenderTransform = null;
        page.Opacity = 1;
    }
}
