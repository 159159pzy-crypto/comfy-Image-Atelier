namespace Anima.Launcher.Pages;

public sealed record NavigationEventArgs(Type SourcePageType, object? Parameter = null);

public abstract class LauncherPage : UserControl
{
    protected LauncherPage()
    {
        HorizontalContentAlignment = HorizontalAlignment.Stretch;
        VerticalContentAlignment = VerticalAlignment.Stretch;
    }
    internal DesktopSession State => App.Shared;
    internal MainWindow Shell => App.Shell;
    protected Window XamlRoot => Shell;
    protected virtual void OnNavigatedTo(NavigationEventArgs e) { }
    protected virtual void OnNavigatedFrom(NavigationEventArgs e) { }
    internal void Leave(Type target) => OnNavigatedFrom(new(target));
    internal void Enter(object? target) => OnNavigatedTo(new(GetType(), target));

    internal Action CaptureDownloadsScroll()
    {
        var offsets = this.GetVisualDescendants().OfType<ScrollViewer>().Select(v => (Viewer:v, v.Offset)).ToArray();
        var focus = TopLevel.GetTopLevel(this)?.FocusManager?.GetFocusedElement() as Control;
        return () => Dispatcher.UIThread.Post(() =>
        {
            if (!IsLoaded) return;
            focus?.Focus();
            foreach (var (viewer, offset) in offsets) viewer.Offset = offset;
        }, DispatcherPriority.Loaded);
    }
}
