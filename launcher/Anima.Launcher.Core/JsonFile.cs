using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace Anima.Launcher.Core;

public static class JsonFile
{
    public static readonly JsonSerializerOptions Options = new()
    {
        PropertyNameCaseInsensitive = true, PropertyNamingPolicy = JsonNamingPolicy.CamelCase, WriteIndented = true
    };

    public static string PreviousPath(string path) => path + ".previous";

    public static T Read<T>(string path) => WithPathLock(path, ReadSnapshot<T>);

    private static T ReadSnapshot<T>(string path) => ReadSnapshot<T>(path, null);

    private static T ReadSnapshot<T>(string path, Func<string, T>? deserialize)
    {
        using var stream = OpenSnapshot(path);
        // Older records and hand-edited configurations may contain a UTF-8 BOM.
        using var reader = new StreamReader(stream, Encoding.UTF8, detectEncodingFromByteOrderMarks: true);
        var content = reader.ReadToEnd();
        return (deserialize is null ? JsonSerializer.Deserialize<T>(content, Options) : deserialize(content))
            ?? throw new InvalidDataException($"无效文件：{path}");
    }

    public static void Write<T>(string path, T value)
    {
        WithWriteLock(path, full => Publish(full, value));
    }

    internal static void WriteText(string path, string value)
    {
        var bytes = Encoding.UTF8.GetBytes(value);
        WithWriteLock(path, full => Publish(full, stream => stream.Write(bytes), null));
    }

    internal static (string? Current, string? Previous) CaptureCopies(string path)
    {
        static string? ReadOptional(string file) => File.Exists(file) ? File.ReadAllText(file) : null;
        return WithPathLock(path, full => (ReadOptional(full), ReadOptional(PreviousPath(full))));
    }

    internal static void RestoreCopies(string path, string? current, string? previous)
    {
        WithWriteLock(path, full =>
        {
            Restore(PreviousPath(full), previous);
            Restore(full, current);
        });

        static void Restore(string file, string? text)
        {
            if (text is null)
            {
                if (File.Exists(file)) File.Move(file, file + ".rollback-" + Guid.NewGuid().ToString("N"));
                return;
            }
            var bytes = Encoding.UTF8.GetBytes(text);
            Publish(file, stream => stream.Write(bytes), null);
        }
    }

    public static void WriteRecoverable<T>(string path, T value, Action<T>? validate = null, Action<T?>? checkCurrent = null,
        Func<string, T>? deserialize = null)
    {
        validate?.Invoke(value);
        WithWriteLock(path, full =>
        {
            string? previous = null;
            T? current = default;
            if (File.Exists(full))
            {
                try
                {
                    current = ReadSnapshot(full, deserialize);
                    validate?.Invoke(current);
                    previous = PreviousPath(full);
                }
                catch (Exception error) when (IsCorruption(error))
                {
                    if (checkCurrent is not null) throw new IOException($"当前记录无法校验，请重新加载后再保存：{full}", error);
                    PreserveRejected(full);
                }
            }
            checkCurrent?.Invoke(current);
            Publish(full, value, previous);
        });
    }

    public static T ReadRecoverable<T>(string path, Action<T>? validate, out string? rejectedCopy,
        Func<string, T>? salvage = null, Func<string, T>? deserialize = null)
    {
        T ReadValidated(string source)
        {
            var result = ReadSnapshot(source, deserialize);
            validate?.Invoke(result);
            return result;
        }

        rejectedCopy = null;
        try { return WithPathLock(path, ReadValidated); }
        catch (Exception error) when (IsCorruption(error) || error is FileNotFoundException) { }

        T recovered = default!;
        string? preserved = null;
        WithWriteLock(path, full =>
        {
            try { recovered = ReadValidated(full); return; }
            catch (Exception error) when (IsCorruption(error) || error is FileNotFoundException)
            {
                // Recheck under the writer lock before restoring. Another process may already have replaced it.
                var salvaged = false;
                if (salvage is not null && error is not FileNotFoundException)
                {
                    try
                    {
                        using var reader = new StreamReader(OpenSnapshot(full), Encoding.UTF8, detectEncodingFromByteOrderMarks: true);
                        recovered = salvage(reader.ReadToEnd());
                        validate?.Invoke(recovered);
                        salvaged = true;
                    }
                    catch (Exception failure) when (IsCorruption(failure)) { }
                }
                if (!salvaged)
                {
                    try { recovered = ReadValidated(PreviousPath(full)); }
                    catch (Exception failure) when (IsCorruption(failure) || failure is FileNotFoundException)
                    { throw new InvalidDataException($"记录无法恢复，已保留原文件及可用备份：{full}", new AggregateException(error, failure)); }
                }
                preserved = error is FileNotFoundException ? PreviousPath(full) : PreserveRejected(full);
                Publish(full, recovered);
            }
        });
        rejectedCopy = preserved;
        return recovered;
    }

    private static bool IsCorruption(Exception error) => error is JsonException or InvalidDataException or ArgumentException or FormatException;

    private static FileStream OpenSnapshot(string path) => new(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);

    private static string PreserveRejected(string path)
    {
        var rejected = path + ".corrupt-" + Guid.NewGuid().ToString("N");
        using var source = OpenSnapshot(path);
        using var copy = new FileStream(rejected, FileMode.CreateNew, FileAccess.Write, FileShare.None);
        source.CopyTo(copy);
        copy.Flush(flushToDisk: true);
        return rejected;
    }

    private static void Publish<T>(string path, T value, string? previous = null)
        => Publish(path, stream => JsonSerializer.Serialize(stream, value, Options), previous);

    private static void Publish(string path, Action<FileStream> write, string? previous)
    {
        var temporary = Path.Combine(Path.GetDirectoryName(path)!, ".anima-json-" + Guid.NewGuid().ToString("N") + ".tmp");
        try
        {
            using (var output = new FileStream(temporary, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                write(output);
                output.Flush(flushToDisk: true);
            }
            // Readers take the same lock on Windows, where ReplaceFile can briefly retire the old name.
            if (previous is not null) File.Replace(temporary, path, previous);
            else File.Move(temporary, path, overwrite: true);
        }
        finally
        {
            try { File.Delete(temporary); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        }
    }

    private static void WithWriteLock(string path, Action<string> action)
    {
        WithPathLock(path, full =>
        {
            Directory.CreateDirectory(Path.GetDirectoryName(full)!);
            action(full);
            return true;
        });
    }

    private static T WithPathLock<T>(string path, Func<string, T> action)
    {
        var full = Path.GetFullPath(path);
        var identity = OperatingSystem.IsWindows() ? full.ToUpperInvariant() : full;
        var name = (OperatingSystem.IsWindows() ? @"Global\" : "") + "AnimaLauncherJson-"
            + Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(identity)));
        using var mutex = new Mutex(false, name);
        bool acquired;
        try { acquired = mutex.WaitOne(TimeSpan.FromSeconds(15)); }
        catch (AbandonedMutexException) { acquired = true; }
        if (!acquired) throw new IOException($"记录正在写入，请稍后重试：{full}");
        try { return action(full); }
        finally { mutex.ReleaseMutex(); }
    }
}
