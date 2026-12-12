namespace Anima.Launcher;

internal static class EditorFields
{
    internal static Control Label(string title, Control input)
    {
        AutomationProperties.SetName(input, title);
        return new StackPanel
        {
            Spacing = 5,
            Children = { new TextBlock { Text = title, TextWrapping = TextWrapping.Wrap, Classes = { "BodyStrongTextBlockStyle" } }, input }
        };
    }
}
