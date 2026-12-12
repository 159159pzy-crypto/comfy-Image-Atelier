using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Anima.Launcher.Application;
using Anima.Launcher.Contracts;
using Microsoft.Data.Sqlite;

namespace Anima.Launcher.Infrastructure;

public sealed record LauncherTaskEntry(string Id, string Operation, string State, DateTimeOffset UpdatedAt, string? ErrorCode);

/// <summary>
/// Launcher-only state, kept separate from existing JSON settings, resumable downloads and the workbench database.
/// One writer owns recovery. SQLite calls are synchronous, so run them off the UI thread.
/// </summary>
public sealed class LauncherCatalog(string stateDirectory) : ILaunchPermissionStore, ILauncherTaskJournal, IDisposable
{
    private readonly string root = Path.GetFullPath(stateDirectory);
    private readonly Lock gate = new();
    private FileStream? lease;
    private bool disposed;
    public string DatabasePath => Path.Combine(root, "launcher-v2.sqlite");

    private SqliteConnection Open(SqliteOpenMode mode)
    {
        var db = new SqliteConnection(new SqliteConnectionStringBuilder
        {
            DataSource = DatabasePath, Mode = mode, Pooling = false, DefaultTimeout = 3
        }.ToString());
        try { db.Open(); return db; }
        catch { db.Dispose(); throw; }
    }

    public Task InitializeAsync(CancellationToken ct = default) => Task.Run(() =>
    {
        lock (gate)
        {
            ObjectDisposedException.ThrowIf(disposed, this);
            if (lease is not null) return;
            ct.ThrowIfCancellationRequested();
            Directory.CreateDirectory(root);
            var exclusive = new FileStream(DatabasePath + ".lock", FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
            try
            {
                using var db = Open(SqliteOpenMode.ReadWriteCreate);
                using var cmd = db.CreateCommand();
                cmd.CommandText = "PRAGMA user_version";
                var version = Convert.ToInt32(cmd.ExecuteScalar());
                if (version is not (0 or 1)) throw new InvalidDataException("本机记录由其他版本写入，请使用兼容的启动器。");
                using var tx = db.BeginTransaction();
                cmd.Transaction = tx;
                cmd.CommandText = """
                    CREATE TABLE IF NOT EXISTS launch_permissions(
                        identity TEXT PRIMARY KEY NOT NULL, granted_ms INTEGER NOT NULL);
                    CREATE TABLE IF NOT EXISTS check_cache(
                        fingerprint TEXT PRIMARY KEY NOT NULL, checked_ms INTEGER NOT NULL, result TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS task_events(
                        seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL, operation TEXT NOT NULL,
                        state TEXT NOT NULL, updated_ms INTEGER NOT NULL, error_code TEXT);
                    CREATE INDEX IF NOT EXISTS task_events_history ON task_events(task_id, seq);
                    CREATE VIEW IF NOT EXISTS latest_tasks AS
                        SELECT * FROM task_events WHERE seq IN (SELECT MAX(seq) FROM task_events GROUP BY task_id);
                    INSERT INTO task_events(task_id, operation, state, updated_ms)
                        SELECT task_id, operation, 'interrupted', $now FROM latest_tasks WHERE state IN ('queued','running');
                    DELETE FROM task_events WHERE task_id IN
                        (SELECT task_id FROM latest_tasks ORDER BY seq DESC LIMIT -1 OFFSET 1000);
                    PRAGMA user_version=1;
                    """;
                cmd.Parameters.AddWithValue("$now", Now());
                cmd.ExecuteNonQuery();
                ct.ThrowIfCancellationRequested();
                tx.Commit();
                lease = exclusive;
            }
            catch { exclusive.Dispose(); throw; }
        }
    }, ct);

    private Task<T> ExecuteAsync<T>(Func<SqliteCommand, T> execute, CancellationToken ct) => Task.Run(() =>
    {
        lock (gate)
        {
            ct.ThrowIfCancellationRequested();
            ObjectDisposedException.ThrowIf(disposed, this);
            if (lease is null) throw new InvalidOperationException("启动器记录尚未初始化。");
            using var db = Open(SqliteOpenMode.ReadWrite);
            using var cmd = db.CreateCommand();
            return execute(cmd);
        }
    }, ct);

    private static long Now() => DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
    private static bool ValidIdentity(string? identity) => identity is { Length: 64 } && identity.All(char.IsAsciiHexDigit);

    public async Task<bool> IsGrantedAsync(string identity, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        if (!ValidIdentity(identity)) return false;
        try
        {
            return await ExecuteAsync(cmd =>
            {
                cmd.CommandText = "SELECT 1 FROM launch_permissions WHERE identity=$identity";
                cmd.Parameters.AddWithValue("$identity", identity.ToUpperInvariant());
                return cmd.ExecuteScalar() is not null;
            }, ct).ConfigureAwait(false);
        }
        catch (Exception e) when (e is SqliteException or IOException or InvalidOperationException or UnauthorizedAccessException)
        {
            // Permission is affirmative only when the exact fingerprint was just read successfully.
            return false;
        }
    }

    public Task GrantAsync(string identity, CancellationToken ct = default) => SetGrantAsync(identity, true, ct);
    public Task RevokeAsync(string identity, CancellationToken ct = default) => SetGrantAsync(identity, false, ct);

    private Task SetGrantAsync(string identity, bool grant, CancellationToken ct)
    {
        if (!ValidIdentity(identity)) throw new ArgumentException("无效的启动授权指纹。", nameof(identity));
        return ExecuteAsync(cmd =>
        {
            cmd.CommandText = grant
                ? "INSERT OR REPLACE INTO launch_permissions VALUES ($identity, $time)"
                : "DELETE FROM launch_permissions WHERE identity=$identity";
            cmd.Parameters.AddWithValue("$identity", identity.ToUpperInvariant());
            if (grant) cmd.Parameters.AddWithValue("$time", Now());
            return cmd.ExecuteNonQuery();
        }, ct);
    }

    private static string Fingerprint(string key)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(key);
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(key)));
    }

    /// <summary>Cached display hints only. Never use a cache hit to grant permission or assert service readiness.</summary>
    public Task<T?> GetCheckAsync<T>(string key, TimeSpan maxAge, CancellationToken ct = default) where T : class =>
        ExecuteAsync(cmd =>
        {
            cmd.CommandText = "SELECT result FROM check_cache WHERE fingerprint=$key AND ($now-checked_ms) BETWEEN 0 AND $age";
            cmd.Parameters.AddWithValue("$key", Fingerprint(key));
            cmd.Parameters.AddWithValue("$now", Now());
            cmd.Parameters.AddWithValue("$age", (long)maxAge.TotalMilliseconds);
            if (maxAge <= TimeSpan.Zero || cmd.ExecuteScalar() is not string json) return null;
            try { return JsonSerializer.Deserialize<T>(json); }
            catch (JsonException) { return null; }
        }, ct);

    public Task SaveCheckAsync<T>(string key, T value, CancellationToken ct = default) where T : class =>
        ExecuteAsync(cmd =>
        {
            ArgumentNullException.ThrowIfNull(value);
            cmd.CommandText = """
                INSERT OR REPLACE INTO check_cache VALUES ($key, $now, $result);
                DELETE FROM check_cache WHERE rowid IN
                    (SELECT rowid FROM check_cache ORDER BY checked_ms DESC, rowid DESC LIMIT -1 OFFSET 256);
                """;
            cmd.Parameters.AddWithValue("$key", Fingerprint(key));
            cmd.Parameters.AddWithValue("$now", Now());
            cmd.Parameters.AddWithValue("$result", JsonSerializer.Serialize(value));
            return cmd.ExecuteNonQuery();
        }, ct);

    public Task ClearChecksAsync(CancellationToken ct = default) => ExecuteAsync(cmd =>
    {
        cmd.CommandText = "DELETE FROM check_cache";
        return cmd.ExecuteNonQuery();
    }, ct);

    Task ILauncherTaskJournal.RecordAsync(string id, string operation, string state, string? errorCode) =>
        ExecuteAsync(cmd =>
        {
            cmd.CommandText = """
                INSERT INTO task_events(task_id,operation,state,updated_ms,error_code)
                VALUES($id,$operation,$state,$time,$error);
                """;
            cmd.Parameters.AddWithValue("$id", id);
            cmd.Parameters.AddWithValue("$operation", operation);
            cmd.Parameters.AddWithValue("$state", state);
            cmd.Parameters.AddWithValue("$time", Now());
            cmd.Parameters.AddWithValue("$error", (object?)errorCode ?? DBNull.Value);
            return cmd.ExecuteNonQuery();
        }, CancellationToken.None);

    public Task<IReadOnlyList<LauncherTaskEntry>> GetRecentTasksAsync(int limit = 50, CancellationToken ct = default) =>
        ExecuteAsync<IReadOnlyList<LauncherTaskEntry>>(cmd =>
        {
            cmd.CommandText = """
                SELECT task_id,operation,state,updated_ms,error_code FROM latest_tasks
                ORDER BY seq DESC LIMIT $limit
                """;
            cmd.Parameters.AddWithValue("$limit", Math.Clamp(limit, 1, 1000));
            using var rows = cmd.ExecuteReader();
            var entries = new List<LauncherTaskEntry>();
            while (rows.Read())
                entries.Add(new(rows.GetString(0), rows.GetString(1), rows.GetString(2),
                    DateTimeOffset.FromUnixTimeMilliseconds(rows.GetInt64(3)), rows.IsDBNull(4) ? null : rows.GetString(4)));
            return entries;
        }, ct);

    public void Dispose()
    {
        lock (gate)
        {
            disposed = true;
            lease?.Dispose();
            lease = null;
        }
    }
}
