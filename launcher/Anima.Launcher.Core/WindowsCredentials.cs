using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

namespace Anima.Launcher.Core;

/// <summary>Windows-user Credential Manager storage for official-source tokens.</summary>
public static class WindowsCredentials
{
    private const uint GenericCredential = 1;
    private const uint LocalMachinePersistence = 2;

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct Credential
    {
        public uint Flags, Type;
        public string TargetName, Comment;
        public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist, AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias, UserName;
    }

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredWrite(ref Credential credential, uint flags);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredRead(string target, uint type, uint flags, out IntPtr credential);

    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredDelete(string target, uint type, uint flags);

    [DllImport("advapi32.dll")]
    private static extern void CredFree(IntPtr buffer);

    public static string? Read(string host)
    {
        var target = Target(host);
        if (!OperatingSystem.IsWindows() || !CredRead(target, GenericCredential, 0, out var pointer)) return null;
        try
        {
            var credential = Marshal.PtrToStructure<Credential>(pointer);
            return Marshal.PtrToStringUni(credential.CredentialBlob, checked((int)credential.CredentialBlobSize / 2));
        }
        finally { CredFree(pointer); }
    }

    public static void Save(string host, string token)
    {
        if (!OperatingSystem.IsWindows()) throw new PlatformNotSupportedException("Windows Credential Manager is unavailable.");
        var target = Target(host);
        if (string.IsNullOrWhiteSpace(token))
        {
            if (!CredDelete(target, GenericCredential, 0))
            {
                var error = Marshal.GetLastWin32Error();
                if (error != 1168) throw new Win32Exception(error);
            }
            return;
        }

        var pointer = Marshal.StringToCoTaskMemUni(token);
        try
        {
            var credential = new Credential
            {
                Type = GenericCredential,
                TargetName = target,
                UserName = host,
                CredentialBlob = pointer,
                CredentialBlobSize = (uint)Encoding.Unicode.GetByteCount(token),
                Persist = LocalMachinePersistence,
                Comment = "Comfy Image Atelier official source credential",
            };
            if (!CredWrite(ref credential, 0)) throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        finally { Marshal.ZeroFreeCoTaskMemUnicode(pointer); }
    }

    private static string Target(string host)
    {
        var normalized = (host ?? string.Empty).Trim().ToLowerInvariant();
        if (normalized.Length is < 1 or > 253 || normalized.Any(ch => !(char.IsAsciiLetterOrDigit(ch) || ch is '.' or '-')))
            throw new ArgumentException("Credential host is invalid.", nameof(host));
        return "AnimaRandomStudio/" + normalized;
    }
}
