using Avalonia.Animation;

namespace Anima.Launcher;

internal static class StatusMessage
{
    internal static void SetStatusMessage(this TextBlock label, string message, MessageTone tone = MessageTone.Neutral)
    {
        var changed = label.Text != message ||
            label.Classes.Contains("StudioErrorTextStyle") != (tone == MessageTone.Error) ||
            label.Classes.Contains("StudioWarningTextStyle") != (tone == MessageTone.Warning) ||
            label.Classes.Contains("StudioSuccessTextStyle") != (tone == MessageTone.Success);
        if (!changed) return;
        label.Classes.Set("StudioErrorTextStyle", tone == MessageTone.Error);
        label.Classes.Set("StudioWarningTextStyle", tone == MessageTone.Warning);
        label.Classes.Set("StudioSuccessTextStyle", tone == MessageTone.Success);
        label.Text = message;
        label.Transitions = null;
        if (tone != MessageTone.Neutral && message.Length != 0 && label.IsLoaded && label.IsEffectivelyVisible &&
            TopLevel.GetTopLevel(label) is Window { IsVisible: true, WindowState: not WindowState.Minimized } &&
            MotionPreferences.AllowTransitions)
        {
            label.Opacity = .68;
            label.Transitions = [new DoubleTransition
                { Property = Visual.OpacityProperty, Duration = MotionPreferences.Hover, Easing = MotionPreferences.EaseOut }];
        }
        label.Opacity = 1;
    }
}
