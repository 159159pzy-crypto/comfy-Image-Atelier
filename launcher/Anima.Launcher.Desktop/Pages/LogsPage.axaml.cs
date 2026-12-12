using Avalonia.Input.Platform;
using Anima.Launcher.ViewModels;
using Anima.Launcher.Core;

namespace Anima.Launcher.Pages;

public sealed partial class LogsPage : LauncherPage
{
    private readonly LogsViewModel viewModel = new();
    private long clearedThrough;
    private int flushQueued;
    private readonly DispatcherTimer flushTimer;
    private volatile bool active;
    private BoundedLogSnapshot rendered = new("", 0);

    public LogsPage()
    {
        InitializeComponent();
        DataContext = viewModel;
        flushTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(200) };
        flushTimer.Tick += (_, _) => { flushTimer.Stop(); Flush(); };
        viewModel.PropertyChanged += (_, args) =>
        {
            if (active && args.PropertyName is nameof(LogsViewModel.Query) or nameof(LogsViewModel.ErrorsOnly))
                Render();
            if (args.PropertyName == nameof(LogsViewModel.Follow) && viewModel.Follow)
                FindScroller()?.ScrollToEnd();
        };
    }

    protected override void OnNavigatedTo(NavigationEventArgs e)
    {
        base.OnNavigatedTo(e);
        active = true;
        if (!Shell.ReturningFromDownloads) clearedThrough = 0;
        State.LogAppended += OnLog;
        Render();
        State.PresentationVisibilityChanged += VisibilityChanged;
    }

    protected override void OnNavigatedFrom(NavigationEventArgs e)
    {
        active = false;
        State.LogAppended -= OnLog;
        State.PresentationVisibilityChanged -= VisibilityChanged;
        flushTimer.Stop();
        Interlocked.Exchange(ref flushQueued, 0);
        base.OnNavigatedFrom(e);
    }

    private void VisibilityChanged(bool shown)
    {
        flushTimer.Stop();
        Interlocked.Exchange(ref flushQueued, 0);
        if (!active || !shown) return;
        Render();
    }

    // The event is only a dirty signal. Rendering one authoritative bounded tail avoids
    // racing a snapshot against an independently appended pending queue.
    private void OnLog(string line)
    {
        if (!active || !State.PresentationVisible) return;
        if (Interlocked.Exchange(ref flushQueued, 1) != 0) return;
        if (!DispatcherQueue.TryEnqueue(() =>
        {
            if (active && State.PresentationVisible) flushTimer.Start();
            else Interlocked.Exchange(ref flushQueued, 0);
        })) Interlocked.Exchange(ref flushQueued, 0);
    }

    private void Flush()
    {
        Interlocked.Exchange(ref flushQueued, 0);
        if (!active || !State.PresentationVisible) return;
        Render();
    }

    private void Render()
    {
        var snapshot = viewModel.Filter(State.LogLines.Capture(clearedThrough));
        if (snapshot == rendered) return;
        var start = Math.Min(LogBox.SelectionStart, LogBox.SelectionEnd);
        var length = Math.Abs(LogBox.SelectionEnd - LogBox.SelectionStart);
        var selection = snapshot.RebaseSelection(rendered, start, length);
        var oldOffset = FindScroller()?.Offset ?? default;
        LogBox.Text = snapshot.Text;
        LogBox.SelectionStart = selection.Start;
        LogBox.SelectionEnd = selection.Start + selection.Length;
        rendered = snapshot;
        Dispatcher.UIThread.Post(() =>
        {
            if (!active || FindScroller() is not { } scroller) return;
            scroller.Offset = viewModel.Follow ? new Vector(oldOffset.X, scroller.Extent.Height) : oldOffset;
        }, DispatcherPriority.Loaded);
    }

    private ScrollViewer? FindScroller() => LogBox.GetVisualDescendants().OfType<ScrollViewer>().FirstOrDefault();

    private void OpenDir_Click(object? sender, RoutedEventArgs e) => State.OpenLogDirectories();

    private void Layout_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        // Keep the text pane usable when the task footer grows or the screen is short.
        var compact = e.NewSize.Height < 390;
        LogIntro.IsVisible = !compact;
        LogGrid.RowSpacing = compact ? 7 : 16;
    }

    private void Toolbar_SizeChanged(object? sender, SizeChangedEventArgs e)
    {
        var narrow = e.NewSize.Width < 494;
        Grid.SetColumn(FollowTailBox, narrow ? 0 : 1);
        Grid.SetRow(FollowTailBox, narrow ? 1 : 0);
        Grid.SetColumnSpan(LogActions, narrow ? 2 : 1);
        LogActions.Orientation = e.NewSize.Width < 390 ? Orientation.Vertical : Orientation.Horizontal;
    }

    private async void Copy_Click(object? sender, RoutedEventArgs e)
    {
        try
        {
            var clipboard = Shell.Clipboard ?? throw new IOException("此系统不支持剪贴板。");
            await clipboard.SetTextAsync(LogBox.Text ?? "");
            State.SetStatus("当前日志已复制。", MessageTone.Success);
        }
        catch (Exception ex) { State.SetStatus("无法复制日志：" + ex.Message, MessageTone.Error); }
    }

    private void Clear_Click(object? sender, RoutedEventArgs e)
    {
        Interlocked.Exchange(ref flushQueued, 0);
        clearedThrough = State.LogLines.Sequence;
        rendered = viewModel.Filter(State.LogLines.Capture(clearedThrough));
        LogBox.Text = "";
    }
}
