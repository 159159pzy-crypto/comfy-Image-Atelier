using Anima.Launcher.Application;
using Anima.Launcher.Core;
using Anima.Launcher.Contracts;
using Anima.Launcher.Infrastructure;

namespace Anima.Launcher;

internal sealed class DesktopSession(MainWindow owner) : LauncherSession(
    new SessionRuntime(Program.StateDir, Program.Assets, Program.AppRoot, Program.Version,
        Program.Runtime, Program.Models, Program.ModelProfiles, Program.UpdateContext, Program.IsUpdateRecovery,
        Program.CompleteUpdateAsync, Program.Log, Program.Open, WindowsCredentials.Read),
    new DesktopInteraction(owner), owner.ShowWindow, App.Services.GetRequiredService<LauncherTaskQueue>(),
    App.Services.GetRequiredService<ILaunchPermissionStore>())
{
    internal MainWindow Root => owner;
}

internal sealed class DesktopInteraction(Window owner) : ISessionInteraction
{
    public bool TryEnqueue(Action action) => DispatcherQueue.TryEnqueue(action);
    public ISessionTimer CreateTimer() => new SessionTimer();
    public Task<bool> ConfirmChangeAsync(string title, string message, string yes, DialogKind kind = DialogKind.Standard) =>
        Dialogs.ConfirmCancel(owner, title, message, yes, kind);
    public Task<bool> ConfirmAsync(string title, string message, string yes, string no) =>
        Dialogs.Confirm(owner, title, message, yes, no);
    public void ChooseFolder(object anchor, string[] paths, Action<string> open)
    {
        var menu = new MenuFlyout();
        foreach (var path in paths)
        {
            var item = new MenuItem { Header = (path == paths[0] ? "默认 · " : "") + path };
            item.Click += (_, _) => open(path);
            menu.Items.Add(item);
        }
        menu.ShowAt((Control)anchor);
    }
}

internal static class DispatcherQueue
{
    internal static bool TryEnqueue(Action action)
    {
        Dispatcher.UIThread.Post(action);
        return true;
    }
}

internal sealed class SessionTimer : ISessionTimer
{
    private readonly DispatcherTimer timer = new();
    public SessionTimer() => timer.Tick += (_, args) =>
    {
        if (!IsRepeating) timer.Stop();
        Tick?.Invoke(this, args);
    };
    public bool IsRunning => timer.IsEnabled;
    public bool IsRepeating { get; set; } = true;
    public TimeSpan Interval { get => timer.Interval; set => timer.Interval = value; }
    public event EventHandler? Tick;
    public void Start() => timer.Start();
    public void Stop() => timer.Stop();
}
