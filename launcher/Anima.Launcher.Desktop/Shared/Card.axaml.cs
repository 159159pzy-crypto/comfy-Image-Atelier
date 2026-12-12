namespace Anima.Launcher;

/// <summary>Shared settings row. Actions move below the label in a narrow window.</summary>
public sealed partial class Card : UserControl
{
    public Card()
    {
        InitializeComponent();
        SizeChanged += (_, e) =>
        {
            var narrow = e.NewSize.Width < 600;
            Grid.SetRow(ActionHost, narrow ? 1 : 0);
            Grid.SetColumn(ActionHost, narrow ? 0 : 2);
            Grid.SetColumnSpan(ActionHost, narrow ? 3 : 1);
            ActionHost.Margin = narrow ? new Thickness(0, 14, 0, 0) : default;
            ActionHost.MaxWidth = narrow ? Math.Max(100, e.NewSize.Width - 44) : e.NewSize.Width * .63;
        };
    }

    public string Header { get => HeaderText.Text ?? ""; set => HeaderText.Text = value; }
    public string Description
    {
        get => DescriptionText.Text ?? "";
        set
        {
            DescriptionText.Text = value;
            DescriptionText.IsVisible = !string.IsNullOrEmpty(value);
            IconHost.VerticalAlignment = DescriptionText.IsVisible ? VerticalAlignment.Top : VerticalAlignment.Center;
            IconHost.Margin = DescriptionText.IsVisible ? new Thickness(0, 2, 0, 0) : new Thickness(0, 1);
        }
    }
    public string IconGlyph
    {
        get => CardIcon.Text ?? "";
        set { CardIcon.Text = value; IconHost.IsVisible = !string.IsNullOrEmpty(value); }
    }
    public object? ActionContent { get => ActionHost.Content; set => ActionHost.Content = value; }
}
