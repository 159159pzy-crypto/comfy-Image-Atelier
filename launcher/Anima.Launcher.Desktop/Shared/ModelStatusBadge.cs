using Anima.Launcher.Core;

namespace Anima.Launcher;

// Derive the visual state from the live row, including when a list container is recycled.
internal sealed class ModelStatusBadge : Border
{
    public static readonly StyledProperty<ModelStatus?> StatusProperty =
        AvaloniaProperty.Register<ModelStatusBadge, ModelStatus?>(nameof(Status));
    public static readonly StyledProperty<DownloadTaskStatus?> TransferProperty =
        AvaloniaProperty.Register<ModelStatusBadge, DownloadTaskStatus?>(nameof(Transfer));

    public ModelStatus? Status { get => GetValue(StatusProperty); set => SetValue(StatusProperty, value); }
    public DownloadTaskStatus? Transfer { get => GetValue(TransferProperty); set => SetValue(TransferProperty, value); }
    private string? currentTone;

    protected override void OnPropertyChanged(AvaloniaPropertyChangedEventArgs change)
    {
        base.OnPropertyChanged(change);
        if (change.Property != StatusProperty && change.Property != TransferProperty) return;
        var tone = Transfer switch
        {
            DownloadTaskStatus.Failed => ":failed",
            DownloadTaskStatus.NeedsReview or DownloadTaskStatus.Paused or DownloadTaskStatus.Pausing => ":attention",
            DownloadTaskStatus.Queued or DownloadTaskStatus.Running => ":active",
            DownloadTaskStatus.Canceled => null,
            _ when Status?.Missing == true => ":attention",
            _ when Status?.FoundPath is not null || Transfer == DownloadTaskStatus.Completed => ":ready",
            _ => null
        };
        if (tone == currentTone) return;
        if (currentTone is not null) PseudoClasses.Remove(currentTone);
        if (tone is not null) PseudoClasses.Add(tone);
        currentTone = tone;
    }
}
