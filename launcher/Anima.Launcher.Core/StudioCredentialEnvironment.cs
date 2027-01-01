namespace Anima.Launcher.Core;

internal static class StudioCredentialEnvironment
{
    internal const string ExportTokenVariable = "ANIMADEX_EXPORT_TOKEN";

    internal static void Bind(IDictionary<string, string> environment, string? token)
    {
        if (string.IsNullOrWhiteSpace(token)) environment.Remove(ExportTokenVariable);
        else environment[ExportTokenVariable] = token;
    }

    internal static void BindFromCredentialManager(IDictionary<string, string> environment)
    {
        string? token = null;
        try { token = WindowsCredentials.Read("animadex.net"); }
        catch (Exception error) when (error is DllNotFoundException or EntryPointNotFoundException or
                                     System.ComponentModel.Win32Exception or UnauthorizedAccessException) { }
        Bind(environment, token);
    }
}
