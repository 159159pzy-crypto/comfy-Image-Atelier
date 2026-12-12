using Anima.Launcher.Core;

[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("AnimaRandomStudio")]
[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("Anima.Launcher.DesktopTests")]
[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("Anima.Launcher.UnitTests")]

namespace Anima.Launcher;

internal delegate Task SignalUpdate(bool success, string? error = null);
internal sealed record SessionRuntime(string StateDir, string Assets, string AppRoot, string Version,
    RuntimeManifest Runtime, ModelManifest Models, ModelProfilesManifest ModelProfiles,
    UpdateTransaction? UpdateContext, bool IsUpdateRecovery, SignalUpdate CompleteUpdateAsync,
    Action<string> WriteLog, Action<string> OpenPath, Func<string,string?> ReadCredential);

internal interface ISessionTimer
{
    event EventHandler? Tick;
    TimeSpan Interval { get; set; }
    bool IsRunning { get; }
    bool IsRepeating { get; set; }
    void Start();
    void Stop();
}

internal enum DialogKind { Standard, Destructive, Authorization, Error, Editor, Checklist }
internal enum MessageTone { Neutral, Success, Warning, Error }

internal interface ISessionInteraction
{
    bool TryEnqueue(Action action);
    ISessionTimer CreateTimer();
    Task<bool> ConfirmChangeAsync(string title, string message, string yes, DialogKind kind = DialogKind.Standard);
    Task<bool> ConfirmAsync(string title, string message, string yes, string no);
    void ChooseFolder(object anchor, string[] paths, Action<string> open);
}
