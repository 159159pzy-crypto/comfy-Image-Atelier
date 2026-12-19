using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace Anima.Launcher.Core;

/// <summary>Legacy startup replays pending favorites before its first health response.</summary>
internal static class LegacyFavoriteJournal
{
    internal static void Validate(LauncherConfig target)
    {
        if (WorkbenchDataPair.Supported(target)) return;
        if (string.IsNullOrWhiteSpace(target.DataDir))
            throw new InvalidDataException("尚未选择工作台资料目录，无法核对旧收藏恢复记录。");
        foreach (var profile in new[] { "anima", "krea2" })
        {
            var name = $"favorites-lifecycle-{profile}.json";
            var message = $"旧收藏恢复记录尚未核对，不能交给旧版：{name}。请保留完整资料，在新版中核对原环境和收藏，或恢复已确认没有待处理记录的整套备份。";
            try
            {
                if (AbsentOrInert(Path.Combine(target.DataDir, name))) continue;
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or JsonException)
            {
                throw new InvalidDataException(message, error);
            }
            throw new InvalidDataException(message);
        }
    }

    private static bool AbsentOrInert(string path)
    {
        FileAttributes attributes;
        try { attributes = File.GetAttributes(path); }
        catch (Exception error) when (error is FileNotFoundException or DirectoryNotFoundException) { return true; }
        if ((attributes & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != 0) return false;
        using var file = File.OpenRead(path);
        if (OperatingSystem.IsWindows() &&
            (!GetFileInformationByHandleEx(file.SafeFileHandle, 1 /* FileStandardInfo */, out var info,
                                            (uint)Marshal.SizeOf<StandardInfo>()) || info.NumberOfLinks != 1))
            return false;
        // Keep the same narrow exception as Python: a header alone contains
        // no transaction, while an empty patch may express a deletion.
        if (file.Length > 16384) return false;
        var bytes = new byte[file.Length];
        file.ReadExactly(bytes);
        using var document = JsonDocument.Parse(bytes, WorkbenchDataPair.PairOptions);
        var root = document.RootElement;
        return root.ValueKind == JsonValueKind.Object && root.EnumerateObject().Count() == 1 &&
            root.TryGetProperty("version", out var version) && version.ValueKind == JsonValueKind.Number &&
            version.TryGetInt32(out var value) && value == 1;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StandardInfo
    {
        public long AllocationSize, EndOfFile;
        public uint NumberOfLinks;
        public byte DeletePending, Directory;
    }

    [DllImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandleEx(
        SafeFileHandle handle, int infoClass, out StandardInfo info, uint size);
}
