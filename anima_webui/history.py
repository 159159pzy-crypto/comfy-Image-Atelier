from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import sqlite3
import stat
import time
import unicodedata
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import artwork_previews, batch_outputs, batch_requests, history_search, submission_models
from .artwork_originals import artwork_references, attach_artwork_identity, recorded_original
from .image_location import ImageLocationError
from .legacy_preview_source import eligible as legacy_eligible
from .persistence import StorageProtection, atomic_write_bytes
from .model_profiles import get_model_profile
from .workflow import WorkflowError, migrate_settings, normalize_lora_path, validate_settings


logger = logging.getLogger(__name__)


class HistoryMigrationError(RuntimeError):
    """Raised when legacy history cannot be migrated without risking data."""


def _read_library_marker(marker: Path) -> str:
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 35:
        raise HistoryMigrationError("资料标记损坏或版本不支持")
    with marker.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise HistoryMigrationError("读取期间资料标记已更换")
        value = stream.read(36)
    if len(value) != 35 or not value.startswith(b"v1:") or any(c not in b"0123456789abcdef" for c in value[3:]):
        raise HistoryMigrationError("资料标记损坏或版本不支持")
    return value[3:].decode("ascii")


def _inspect_history(path: Path, marker: Path) -> str | None:
    """Probe before SQLite can create a file, roll back a journal or run DDL."""
    if any(p.is_symlink() or p.exists() and p.stat().st_nlink != 1 for p in (path, marker)):
        raise HistoryMigrationError("历史库或资料标记存在其他链接，请核对原目录")
    identity = _read_library_marker(marker) if marker.exists() else None
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")]
    if any(item.exists() or item.is_symlink() for item in sidecars):
        raise HistoryMigrationError("发现未核对的数据库旁文件，请连同历史库一起保留并在副本中恢复")
    if not path.exists():
        previous = ("history-thumbnails", "pool_draw_state.json", "artwork-previews", "creative.sqlite3",
                    "input-images", "prompt-images", "custom_prompts.json", "favorite_extensions.json",
                    "krea_motifs.json", "resource_usages.json", "style_presets.json", "style-preset-covers",
                    "catalog_natural_text.json", "lora_library.json", "prompt_replacements.json",
                    "lora_trigger_overrides.json", "favorites-lifecycle-anima.json", "favorites-lifecycle-krea2.json")
        if (identity or any(path.parent.glob(path.name + ".*.bak"))
                or path.name == "history.sqlite3" and any((path.parent / name).exists() for name in previous)):
            raise HistoryMigrationError("已有资料中的历史库缺失，请恢复匹配的历史库")
        return None
    if not path.is_file() or not path.stat().st_size:
        raise HistoryMigrationError("历史库为空或不是普通文件")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 0:
            raise HistoryMigrationError("历史库版本不支持，请使用与资料匹配的程序")
        paired = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='atelier_library'").fetchone()
        if paired or identity:
            if not paired or not identity or db.execute("SELECT id, version FROM atelier_library LIMIT 2").fetchall() != [(identity, 1)]:
                raise HistoryMigrationError("历史库与当前资料标记不匹配，请一起恢复同一份备份")
        for table, required in (
            ("batches", {"id", "settings_json", "status", "total", "completed", "created_at", "updated_at", "error"}),
            ("images", {"id", "settings_json", "batch_id", "sequence", "prompt_id", "filename", "sample_seed",
                        "prompt_seed", "positive_prompt", "negative_prompt", "created_at", "subfolder", "file_type"}),
        ):
            if not required.issubset(row[1] for row in db.execute(f"PRAGMA table_info({table})")):
                raise HistoryMigrationError("无法认回完整历史库，请核对资料来源")
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise HistoryMigrationError("历史库完整性检查未通过")
    return identity


class ArtworkCollectionConflict(WorkflowError):
    """A complete collection mutation was rejected because its inputs changed."""

    def __init__(self, message: str, *, missing_image_ids: list[int] | None = None,
                 missing_folder_ids: list[str] | None = None, current_folder_ids: list[str] | None = None):
        super().__init__(message)
        self.payload = {"error": message, "code": "artwork_collection_changed",
                        "missing_image_ids": missing_image_ids or [], "missing_folder_ids": missing_folder_ids or []}
        if current_folder_ids is not None:
            self.payload["current_folder_ids"] = current_folder_ids


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class HistoryStore(StorageProtection):
    """sqlite 持久化。

    所有数据库操作都在一个专用单线程 executor 上执行:
    - 单线程天然串行化,连接不会被并发使用;
    - commit/fsync 的耗时不再冻结事件循环(批次中每张图都要落库)。
    构造函数在调用方线程完成建表迁移,此后连接只被 executor 线程使用,
    因此 check_same_thread=False 是安全的。
    """

    store_name = "history"

    def __init__(self, path: str | Path, *, recover: bool = True, expected: str | None = None):
        destination = Path(path)
        self.path = destination
        self.read_only_reason = None
        self.available = True
        self.load_warnings: list[str] = []
        self.library_id: str | None = None
        self.notify_previews: Callable[[], None] | None = None
        self.preview_sources: artwork_previews.PreviewSources | None = None
        self._identity = None
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            marker = destination.with_name(f".{destination.name}.atelier")
            memory = str(path) == ":memory:"
            identity = None if memory else _inspect_history(destination, marker)
            if expected is not None and identity != expected:
                raise HistoryMigrationError("历史库与当前配对不符，请恢复同一份备份")
            self.connection = self._open(destination)
            try:
                if not identity:
                    identity = uuid.uuid4().hex
                    with self.connection as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("CREATE TABLE atelier_library(id TEXT PRIMARY KEY, version INTEGER NOT NULL)")
                        db.execute("INSERT INTO atelier_library VALUES (?, 1)", (identity,))
                        if not memory:
                            atomic_write_bytes(marker, f"v1:{identity}".encode("ascii"))
                if recover:
                    self._recover_interrupted()
                self.library_id = identity
                self._identity = None if memory else destination.lstat()
            except BaseException:
                self.connection.close()
                raise
        except HistoryMigrationError as error:
            self._use_unavailable_view(f"历史数据库迁移失败({error})，未替换原数据库")
        except (OSError, sqlite3.Error) as error:
            self._use_unavailable_view(f"历史数据库无法打开({error})，未替换原数据库")
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="anima-history")

    def _use_unavailable_view(self, reason: str) -> None:
        self.available = False
        self._protect_storage(reason)
        # This database only supplies an empty read view. All write methods
        # and generation entry points must pass ensure_writable first.
        self.connection = sqlite3.connect(":memory:", check_same_thread=False)
        self._initialize(self.connection)

    def check_identity(self, *, read_only: bool = False) -> None:
        """Run on the history worker in the same transaction as a guarded write."""
        if not read_only or not self.available:
            self.ensure_writable()
        path = self.path
        marker = path.with_name(f".{path.name}.atelier")
        try:
            if self._identity is not None:
                current = path.lstat()
                if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                        or not os.path.samestat(self._identity, current)
                        or _read_library_marker(marker) != self.library_id):
                    raise ValueError("历史库或标记已更换")
            if (not self.library_id or self.connection.execute("PRAGMA user_version").fetchone()[0] != 0
                    or [tuple(row) for row in self.connection.execute(
                    "SELECT id,version FROM atelier_library LIMIT 2")] != [(self.library_id, 1)]):
                raise ValueError("历史库身份或版本已变化")
        except (ValueError, OSError, HistoryMigrationError) as error:
            self._protect_storage(f"历史库身份核对失败 ({error})")
            self.ensure_writable()

    def storage_status(self) -> dict[str, Any]:
        return {**super().storage_status(), "available": self.available}

    @staticmethod
    def _open(destination: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(destination, check_same_thread=False)
        try:
            HistoryStore._backup_before_schema_changes(connection)
            HistoryStore._initialize(connection)
        except Exception:
            connection.close()
            raise
        return connection

    @staticmethod
    def _backup_before_schema_changes(connection: sqlite3.Connection) -> None:
        """Back up legacy data before ALTER/CREATE can modify its source file."""
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not tables.intersection({"batches", "images"}):
            return
        if "images" in tables:
            identity = {"work_id", "original_json"} & {row[1] for row in connection.execute("PRAGMA table_info(images)")}
            if len(identity) == 1:
                raise HistoryMigrationError("作品身份字段不完整，请保留原库并核对备份")
            if not identity:
                HistoryStore._backup_before_single_workbench(
                    connection, suffix="artwork-originals-v1", label="作品归属",
                )
            elif "legacy_originals" not in tables:
                HistoryStore._backup_before_single_workbench(
                    connection, suffix="legacy-originals-v1", label="旧作品原图",
                )
        if "images" in tables and history_search.needs_upgrade(connection):
            HistoryStore._backup_before_single_workbench(
                connection, suffix=f"history-content-v{history_search.INDEX_VERSION}", label="作品内容筛选",
            )
        if any(table not in tables or column not in {
            row[1] for row in connection.execute(f"PRAGMA table_info({table})")
        } for table, column in (("artwork_folders", "sort_position"), ("artwork_memberships", "added_at"))):
            HistoryStore._backup_before_artwork_favorites(connection)
        needs_backup = not {"batches", "images"}.issubset(tables)
        needs_single_backup = "prompt_jobs" not in tables
        needs_execution_backup = False
        needs_lora_backup = False
        needs_assembly_backup = False
        for table in ("batches", "images"):
            if table not in tables:
                continue
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if table == "images" and not {
                "resolved_selection_json", "resolved_prompt", "bound_resources_json"
            }.issubset(columns):
                needs_backup = True
            if table == "images" and "prompt_assembly_json" not in columns:
                needs_assembly_backup = True
            if table == "images" and "single_runtime_json" not in columns:
                needs_single_backup = True
            if table == "images" and "execution_context_json" not in columns:
                needs_execution_backup = True
            if table == "images" and "lora_runtime_json" not in columns:
                needs_lora_backup = True
            if "settings_json" not in columns:
                continue
            for row in connection.execute(f"SELECT settings_json FROM {table}"):
                try:
                    settings = json.loads(row[0])
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(settings, dict):
                    profile = settings.get("model_profile")
                    if profile is None or isinstance(profile, str) and not profile.strip():
                        needs_backup = True
                        break
        if needs_single_backup:
            HistoryStore._backup_before_single_workbench(connection)
        if needs_backup:
            HistoryStore._backup_before_migration(connection)
        if needs_execution_backup:
            HistoryStore._backup_before_single_workbench(connection, suffix="execution-context", label="执行上下文")
        if needs_assembly_backup:
            HistoryStore._backup_before_single_workbench(connection, suffix="prompt-assembly", label="提示词编排快照")
        if needs_lora_backup:
            HistoryStore._backup_before_single_workbench(connection, suffix="lora-bindings", label="人物 LoRA 绑定")

    @staticmethod
    def _backup_before_artwork_favorites(connection: sqlite3.Connection) -> Path | None:
        row = connection.execute("PRAGMA database_list").fetchone()
        if not row or not row[2]:
            return None
        base = str(row[2])
        number, reserved = 1, False
        destination = Path(f"{base}.pre-artwork-favorites-v2.bak")
        try:
            while True:
                try:
                    with destination.open("xb"):
                        reserved = True
                    break
                except FileExistsError:
                    number += 1
                    destination = Path(f"{base}.pre-artwork-favorites-v2-{number}.bak")
            backup = sqlite3.connect(destination)
            try:
                connection.backup(backup)
            finally:
                backup.close()
        except (OSError, sqlite3.Error) as error:
            if reserved:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
            raise HistoryMigrationError("作品收藏升级前无法创建数据库备份") from error
        return destination

    @staticmethod
    def _backup_before_single_workbench(connection: sqlite3.Connection, *, suffix: str = "single-workbench",
                                      label: str = "单图工作台") -> Path | None:
        """Snapshot this upgrade independently of an older profile migration.

        A previously restored database may have accumulated new images since
        its earlier upgrade attempt, so existing single-workbench snapshots
        are preserved and a new numbered snapshot is created when necessary.
        """
        row = connection.execute("PRAGMA database_list").fetchone()
        database_path = str(row[2]) if row is not None else ""
        if not database_path:
            return None
        backup_path = Path(f"{database_path}.pre-{suffix}.bak")
        number = 2
        while backup_path.exists():
            backup_path = Path(f"{database_path}.pre-{suffix}-{number}.bak")
            number += 1
        reserved = False
        try:
            # Exclusive reservation also prevents overwriting a snapshot made
            # by another starting process between the existence check and open.
            with backup_path.open("xb"):
                reserved = True
            backup = sqlite3.connect(backup_path)
            try:
                connection.backup(backup)
            finally:
                backup.close()
        except (OSError, sqlite3.Error) as error:
            if reserved:
                try:
                    backup_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise HistoryMigrationError(
                f"{label}升级前无法创建数据库备份: {backup_path.name}"
            ) from error
        return backup_path

    @staticmethod
    def _initialize(connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY,
                total INTEGER NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                settings_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS output_path_reservations (
                path TEXT PRIMARY KEY NOT NULL,
                batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                sequence INTEGER NOT NULL,
                prompt_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                subfolder TEXT NOT NULL DEFAULT '',
                file_type TEXT NOT NULL DEFAULT 'output',
                positive_prompt TEXT NOT NULL DEFAULT '',
                negative_prompt TEXT NOT NULL DEFAULT '',
                sample_seed INTEGER NOT NULL,
                prompt_seed INTEGER NOT NULL,
                settings_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                work_id TEXT NOT NULL,
                original_json TEXT NOT NULL DEFAULT '{}',
                bound_resources_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_images_created ON images(id DESC);
            CREATE INDEX IF NOT EXISTS idx_images_batch ON images(batch_id, sequence);
            CREATE TABLE IF NOT EXISTS prompt_jobs (
                id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                input_fingerprint TEXT NOT NULL,
                settings_json TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT 'null',
                prompt_id TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        image_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(images)").fetchall()
        }
        if "work_id" not in image_columns:
            # Mint a local record identity without deriving any original-file
            # evidence from a path, port, filename or the current environment.
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ALTER TABLE images ADD COLUMN work_id TEXT NOT NULL DEFAULT ''")
                connection.execute("ALTER TABLE images ADD COLUMN original_json TEXT NOT NULL DEFAULT '{}'")
                connection.execute("UPDATE images SET work_id=lower(hex(randomblob(16)))")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_images_work_id ON images(work_id)")
        if "resolved_selection_json" not in image_columns:
            connection.execute(
                "ALTER TABLE images ADD COLUMN resolved_selection_json TEXT NOT NULL DEFAULT '{}'"
            )
        if "resolved_prompt" not in image_columns:
            connection.execute(
                "ALTER TABLE images ADD COLUMN resolved_prompt TEXT NOT NULL DEFAULT ''"
            )
        if "bound_resources_json" not in image_columns:
            connection.execute(
                "ALTER TABLE images ADD COLUMN bound_resources_json TEXT NOT NULL DEFAULT '{}'"
            )
        if "prompt_assembly_json" not in image_columns:
            connection.execute("ALTER TABLE images ADD COLUMN prompt_assembly_json TEXT NOT NULL DEFAULT '{}'")
        if "single_runtime_json" not in image_columns:
            connection.execute("ALTER TABLE images ADD COLUMN single_runtime_json TEXT NOT NULL DEFAULT '{}'")
        if "execution_context_json" not in image_columns:
            connection.execute("ALTER TABLE images ADD COLUMN execution_context_json TEXT NOT NULL DEFAULT '{}'")
        if "lora_runtime_json" not in image_columns:
            connection.execute("ALTER TABLE images ADD COLUMN lora_runtime_json TEXT NOT NULL DEFAULT '{}'")
        # Migrate before the normal restart-status update so the pre-migration
        # backup contains the exact legacy database state.
        HistoryStore._migrate_unprofiled_history(connection)
        HistoryStore._initialize_artwork_collections(connection)
        # Match the legacy-aware filter exactly so both counts and descending
        # cursor pages avoid parsing every saved settings document. Build before
        # restart-status writes: an index failure must leave existing data intact.
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_images_workbench_id ON images "
            "(COALESCE(json_extract(settings_json, '$.workbench'), 'random'), id DESC)"
        )
        history_search.initialize(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            artwork_previews.initialize(connection)
            connection.execute("""CREATE TABLE IF NOT EXISTS legacy_originals (
                image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
                artwork_ref TEXT NOT NULL, environment_id TEXT NOT NULL, directory_id TEXT NOT NULL,
                size INTEGER NOT NULL, sha256 TEXT NOT NULL
            )""")
        batch_requests.initialize(connection)
        if batch_requests.supported(connection):
            submission_models.initialize(connection)
        connection.commit()

    async def recover_interrupted(self) -> None:
        await self._call(self._recover_interrupted)

    def _recover_interrupted(self) -> None:
        """Called once before serving, after the application is safe to start."""
        self.ensure_writable()
        connection = self.connection
        if batch_requests.supported(connection):
            # A crash after the last output transaction can precede the runner's final status update.
            connection.execute("""UPDATE batches AS b SET status='completed',error='',updated_at=?
                WHERE status='running' AND completed=total AND total>0 AND total=(
                    SELECT COUNT(DISTINCT a.sequence) FROM batch_attempts a
                    JOIN batch_requests r ON r.batch_id=a.batch_id AND r.environment_id=a.environment_id
                        AND r.input_digest=a.input_digest AND r.request_id=b.request_key
                    JOIN attempt_outputs o ON o.attempt_id=a.attempt_id
                    WHERE a.batch_id=b.id AND a.sequence BETWEEN 1 AND b.total AND a.status='completed')
                AND NOT EXISTS(SELECT 1 FROM batch_attempts a WHERE a.batch_id=b.id
                    AND a.status IN ('sending','submitted','unknown'))""", (_now(),))
            connection.execute("""UPDATE batch_attempts SET status='unknown',updated_at=CURRENT_TIMESTAMP,
                error='工作台重启，远端结果尚未核对' WHERE status IN ('sending','submitted')""")
            connection.execute("""UPDATE batches SET status='unknown',error='工作台重启，远端结果尚未核对',updated_at=?
                WHERE status IN ('running','stopping','interrupted') AND EXISTS(
                    SELECT 1 FROM batch_attempts a JOIN batch_requests r ON r.batch_id=a.batch_id
                    AND r.environment_id=a.environment_id AND r.input_digest=a.input_digest
                    WHERE a.batch_id=batches.id AND r.request_id=batches.request_key AND a.status='unknown')""", (_now(),))
            connection.execute(
                "UPDATE batches SET status = 'interrupted', error = 'WebUI 重启，未完成批次未自动恢复', updated_at = ? "
                "WHERE status IN ('running', 'stopping') AND (request_key IS NULL OR EXISTS("
                "SELECT 1 FROM batch_requests r WHERE r.batch_id=batches.id AND r.request_id=batches.request_key))",
                (_now(),),
            )
            connection.execute(
                "UPDATE batches SET status='paused',error='工作台重启，等待批次未自动派发',updated_at=? "
                "WHERE status='queued' AND EXISTS(SELECT 1 FROM batch_requests r "
                "WHERE r.batch_id=batches.id AND r.request_id=batches.request_key)", (_now(),),
            )
        connection.execute(
            "UPDATE prompt_jobs SET status='interrupted',error='工作台重启，提示词任务未自动恢复',updated_at=? WHERE status IN ('queued','running','stopping')",
            (_now(),),
        )
        connection.commit()

    @staticmethod
    def _initialize_artwork_collections(connection: sqlite3.Connection) -> None:
        """Preserve legacy memberships; unknown collection times remain zero."""
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS artwork_folders (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
                "created_at TEXT NOT NULL, sort_position INTEGER NOT NULL DEFAULT 0)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS artwork_memberships ("
                "folder_id TEXT NOT NULL REFERENCES artwork_folders(id) ON DELETE CASCADE, "
                "image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE, "
                "added_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(folder_id, image_id))"
            )
            if "sort_position" not in {row[1] for row in connection.execute("PRAGMA table_info(artwork_folders)")}:
                connection.execute("ALTER TABLE artwork_folders ADD COLUMN sort_position INTEGER NOT NULL DEFAULT 0")
                ids = [row[0] for row in connection.execute(
                    "SELECT id FROM artwork_folders ORDER BY CASE WHEN id='default' THEN 0 ELSE 1 END, created_at, id"
                )]
                connection.executemany("UPDATE artwork_folders SET sort_position=? WHERE id=?", enumerate(ids))
            if "added_at" not in {row[1] for row in connection.execute("PRAGMA table_info(artwork_memberships)")}:
                connection.execute("ALTER TABLE artwork_memberships ADD COLUMN added_at INTEGER NOT NULL DEFAULT 0")
            connection.execute("CREATE INDEX IF NOT EXISTS idx_artwork_memberships_image ON artwork_memberships(image_id, folder_id)")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_artwork_memberships_recent "
                "ON artwork_memberships(folder_id, added_at DESC, image_id DESC)"
            )
            connection.commit()
        except sqlite3.Error as error:
            connection.rollback()
            raise HistoryMigrationError("作品收藏升级失败，收藏数据已回滚") from error

    @staticmethod
    def _unprofiled_rows(
        connection: sqlite3.Connection,
    ) -> tuple[list[tuple[str, Any]], list[tuple[int, Any, str]]]:
        """Only a missing marker is a pre-profile record. Never rewrite an explicit one."""

        def is_unprofiled(raw_json: Any) -> bool:
            try:
                value = json.loads(raw_json)
            except (TypeError, json.JSONDecodeError):
                return False
            if not isinstance(value, dict):
                return False
            return "model_profile" not in value

        batches = [
            (str(row[0]), row[1])
            for row in connection.execute("SELECT id, settings_json FROM batches")
            if is_unprofiled(row[1])
        ]
        images = [
            (int(row[0]), row[1], str(row[2] or "{}"))
            for row in connection.execute(
                "SELECT id, settings_json, bound_resources_json FROM images"
            )
            if is_unprofiled(row[1]) and is_unprofiled(row[2])
        ]
        return batches, images

    @staticmethod
    def _backup_before_migration(connection: sqlite3.Connection) -> Path | None:
        """Create a stable SQLite snapshot before changing legacy records."""

        row = connection.execute("PRAGMA database_list").fetchone()
        database_path = str(row[2]) if row is not None else ""
        if not database_path:
            # In-memory databases are used by a few integrations and cannot
            # have a durable backup. The surrounding transaction still keeps
            # their migration atomic.
            return None
        backup_path = Path(f"{database_path}.pre-anima-v2.bak")
        if backup_path.exists():
            return backup_path
        try:
            backup = sqlite3.connect(backup_path)
            try:
                connection.backup(backup)
            finally:
                backup.close()
        except (OSError, sqlite3.Error) as error:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise HistoryMigrationError(
                f"旧历史记录迁移前无法创建数据库备份: {backup_path.name}"
            ) from error
        return backup_path

    @staticmethod
    def _canonical_settings(raw_json: Any) -> dict[str, Any]:
        source = json.loads(raw_json)
        if not isinstance(source, dict):
            raise ValueError("settings_json 必须是 JSON 对象")
        # Old, untagged settings always belong to Anima. Injecting the profile
        # before migration also prevents migrate_settings from guessing Krea 2
        # from an old model filename.
        source["model_profile"] = "anima"
        migrated = migrate_settings(source)
        return validate_settings(migrated)

    @staticmethod
    def _canonical_bound_resources(
        raw_json: Any, settings: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            bound = json.loads(raw_json or "{}")
        except (TypeError, json.JSONDecodeError):
            bound = {}
        if not isinstance(bound, dict):
            bound = {}

        profile = get_model_profile("anima")
        defaults = {
            "unet": profile["model_name"],
            "clip": profile["clip_name"],
            "vae": profile["vae_name"],
            "seedvr2_model": profile["seedvr2_model"],
            "seedvr2_vae": profile["seedvr2_vae"],
        }
        for key, default in defaults.items():
            value = bound.get(key)
            bound[key] = str(value or default).replace("\\", "/")
        existing_loras = bound.get("loras")
        if isinstance(existing_loras, list):
            normalized_loras = []
            for filename in existing_loras:
                try:
                    normalized_loras.append(normalize_lora_path(filename))
                except (TypeError, ValueError):
                    continue
            bound["loras"] = normalized_loras
        else:
            bound["loras"] = [
                item["filename"]
                for item in settings.get("loras", [])
                if isinstance(item, dict) and item.get("enabled")
            ]
        bound["model_profile"] = "anima"
        return bound

    @staticmethod
    def _migrate_unprofiled_history(connection: sqlite3.Connection) -> None:
        batches, images = HistoryStore._unprofiled_rows(connection)
        if not batches and not images:
            return

        HistoryStore._backup_before_migration(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Re-read under the write lock in case another process changed the
            # database between the initial check and the backup.
            batches, images = HistoryStore._unprofiled_rows(connection)
            batch_updates: list[tuple[str, str]] = []
            for batch_id, settings_json in batches:
                try:
                    settings = HistoryStore._canonical_settings(settings_json)
                except (TypeError, ValueError, json.JSONDecodeError) as error:
                    logger.warning("跳过无法规范化的历史批次 %s: %s", batch_id, error)
                    continue
                batch_updates.append(
                    (json.dumps(settings, ensure_ascii=False, separators=(",", ":")), batch_id)
                )

            image_updates: list[tuple[str, str, int]] = []
            for image_id, settings_json, bound_json in images:
                try:
                    settings = HistoryStore._canonical_settings(settings_json)
                except (TypeError, ValueError, json.JSONDecodeError) as error:
                    logger.warning("跳过无法规范化的历史图片 %s: %s", image_id, error)
                    continue
                bound_resources = HistoryStore._canonical_bound_resources(bound_json, settings)
                image_updates.append(
                    (
                        json.dumps(settings, ensure_ascii=False, separators=(",", ":")),
                        json.dumps(bound_resources, ensure_ascii=False, separators=(",", ":")),
                        image_id,
                    )
                )

            connection.executemany(
                "UPDATE batches SET settings_json = ? WHERE id = ?", batch_updates
            )
            connection.executemany(
                "UPDATE images SET settings_json = ?, bound_resources_json = ? WHERE id = ?",
                image_updates,
            )
            connection.commit()
        except Exception as error:
            connection.rollback()
            if isinstance(error, HistoryMigrationError):
                raise
            raise HistoryMigrationError("历史数据库档案迁移事务失败，原记录已回滚") from error

    async def _call(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, functools.partial(self._execute, func, *args, **kwargs)
        )

    def _execute(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except Exception:
            # SQLite can leave a transaction open after execute/commit fails.
            # Roll it back on the same worker before another request can read
            # its uncommitted data or accidentally commit the failed write.
            # This boundary also covers PromptJobStore, which shares _call.
            try:
                if self.connection.in_transaction:
                    self.connection.rollback()
            except sqlite3.Error as rollback_error:
                self._protect_storage(f"历史数据库事务回滚失败({rollback_error})")
            raise

    async def create_batch(self, batch_id: str, total: int, settings: dict[str, Any]) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(self._create_batch, batch_id, total, settings)

    def _create_batch(self, batch_id: str, total: int, settings: dict[str, Any]) -> dict[str, Any]:
        self.ensure_writable()
        self._insert_batch(batch_id, total, settings)
        self.connection.commit()
        return self._get_batch(batch_id)

    def _insert_batch(self, batch_id: str, total: int, settings: dict[str, Any]) -> None:
        timestamp = _now()
        self.connection.execute(
            "INSERT INTO batches (id, total, completed, status, error, settings_json, created_at, updated_at) VALUES (?, ?, 0, 'running', '', ?, ?, ?)",
            (batch_id, total, json.dumps(settings, ensure_ascii=False), timestamp, timestamp),
        )

    def _try_reserve_output_path(self, batch_id: str, path: str) -> bool:
        cursor = self.connection.execute(
            "INSERT INTO output_path_reservations (path, batch_id) VALUES (?, ?) ON CONFLICT(path) DO NOTHING",
            (path, batch_id),
        )
        return cursor.rowcount == 1

    async def create_random_batch(self, batch_id: str, total: int, settings: dict[str, Any], base_folder: str) -> str:
        self.ensure_writable()
        return await self._call(self._create_random_batch, batch_id, total, settings, base_folder)

    def _create_random_batch(self, batch_id: str, total: int, settings: dict[str, Any], base_folder: str) -> str:
        self.ensure_writable()
        self._insert_batch(batch_id, total, settings)
        folder = self._reserve_random_folder(batch_id, base_folder)
        self.connection.commit()
        return folder

    def _reserve_random_folder(self, batch_id: str, base_folder: str) -> str:
        folder = base_folder
        ordinal = 1
        while not self._try_reserve_output_path(batch_id, folder):
            ordinal += 1
            folder = f"{base_folder}-{ordinal:02d}"
        return folder

    async def reserve_single_prefix(self, batch_id: str, directory: str, filename_time: datetime, sample_seed: int) -> str:
        self.ensure_writable()
        return await self._call(self._reserve_single_prefix, batch_id, directory, filename_time, sample_seed)

    def _reserve_single_prefix(self, batch_id: str, directory: str, filename_time: datetime, sample_seed: int) -> str:
        self.ensure_writable()
        # Even a repeated seed or resumed folder must have a unique SaveImage prefix.
        # A day's worth of HHMMSS values covers every possible prefix in the supplied directory.
        for offset in range(24 * 60 * 60):
            candidate_time = filename_time + timedelta(seconds=offset)
            prefix = f"{directory}/{candidate_time:%H%M%S}-s{sample_seed}"
            if self._try_reserve_output_path(batch_id, prefix):
                self.connection.commit()
                return prefix
        raise WorkflowError("单图台当天相同种子的所有时间文件名均已使用")

    async def update_batch(
        self,
        batch_id: str,
        *,
        completed: int | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(
            self._update_batch, batch_id, completed=completed, status=status, error=error
        )

    def _update_batch(
        self,
        batch_id: str,
        *,
        completed: int | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        self.ensure_writable()
        fields = ["updated_at = ?"]
        values: list[Any] = [_now()]
        if completed is not None:
            fields.append("completed = ?")
            values.append(completed)
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if error is not None:
            fields.append("error = ?")
            values.append(error)
        values.append(batch_id)
        self.connection.execute(f"UPDATE batches SET {', '.join(fields)} WHERE id = ?", values)
        self.connection.commit()
        return self._get_batch(batch_id)

    async def add_image(self, **kwargs: Any) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(self._add_image, **kwargs)

    def _add_image(self, **kwargs: Any) -> dict[str, Any]:
        image_id = self._insert_image(**kwargs)
        self.connection.commit()
        return self._get_image(image_id)

    def _insert_image(
        self,
        *,
        batch_id: str,
        sequence: int,
        prompt_id: str,
        image: dict[str, Any],
        positive_prompt: str,
        negative_prompt: str,
        sample_seed: int,
        prompt_seed: int,
        settings: dict[str, Any],
        resolved_selection: dict[str, Any] | None = None,
        resolved_prompt: str = "",
        bound_resources: dict[str, Any] | None = None,
        single_runtime: dict[str, Any] | None = None,
        execution_context: dict[str, Any] | None = None,
        lora_runtime: dict[str, Any] | None = None,
        prompt_assembly: dict[str, Any] | None = None,
        original: dict[str, Any] | None = None,
    ) -> int:
        """Write the image and its search document inside the caller's transaction."""
        self.ensure_writable()
        cursor = self.connection.execute(
            """
            INSERT INTO images (
                batch_id, sequence, prompt_id, filename, subfolder, file_type,
                positive_prompt, negative_prompt, sample_seed, prompt_seed,
                settings_json, created_at, resolved_selection_json, resolved_prompt,
                bound_resources_json, single_runtime_json, execution_context_json, lora_runtime_json, prompt_assembly_json,
                work_id, original_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                sequence,
                prompt_id,
                str(image["filename"]),
                str(image.get("subfolder") or ""),
                str(image.get("type") or "output"),
                positive_prompt,
                negative_prompt,
                sample_seed,
                prompt_seed,
                json.dumps(settings, ensure_ascii=False),
                _now(),
                json.dumps(resolved_selection or {}, ensure_ascii=False),
                str(resolved_prompt or ""),
                json.dumps(bound_resources or {}, ensure_ascii=False),
                json.dumps(single_runtime or {}, ensure_ascii=False),
                json.dumps(execution_context or {}, ensure_ascii=False),
                json.dumps(lora_runtime or {}, ensure_ascii=False),
                json.dumps(prompt_assembly or {}, ensure_ascii=False),
                uuid.uuid4().hex,
                json.dumps(recorded_original(image, original) if original else {}, ensure_ascii=False, sort_keys=True),
            ),
        )
        history_search.write_document(
            self.connection, cursor.lastrowid, positive_prompt, str(resolved_prompt or ""), resolved_selection,
        )
        self.connection.execute("INSERT INTO artwork_previews(image_id,status) VALUES (?,?)",
                                (cursor.lastrowid, "pending" if original else "unverified"))
        if self.notify_previews is not None:
            # Only a wake-up hint. The worker cannot read this connection
            # until the entire output transaction has committed or rolled back.
            self.notify_previews()
        return cursor.lastrowid

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        return await self._call(self._get_batch, batch_id)

    async def batch_result(self, batch_id: str) -> dict[str, Any]:
        return await self._call(self._batch_result, batch_id)

    def _batch_result(self, batch_id: str) -> dict[str, Any]:
        batch = self._get_batch(batch_id)
        images = self.connection.execute(
            "SELECT id, batch_id, prompt_id, filename, subfolder, file_type, work_id, original_json "
            "FROM images WHERE batch_id = ? AND file_type = 'output' ORDER BY sequence, id", (batch_id,)
        )
        artworks = {row["id"]: attach_artwork_identity(dict(row), self.library_id)["artwork_ref"] for row in images}
        return {key: batch[key] for key in ("id", "status", "completed", "total", "error")} | {
            "image_ids": list(artworks), "artworks": {str(key): value for key, value in artworks.items()},
        }

    def _get_batch(self, batch_id: str) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        if row is None:
            raise KeyError(batch_id)
        result = dict(row)
        if result.pop("request_key", None) and batch_requests.supported(self.connection):
            counts = batch_outputs.counts(self.connection, batch_id)
            result.update(output_count=counts["output_count"], unknown_count=counts["unknown_count"])
        result["settings"] = json.loads(result.pop("settings_json"))
        return result

    async def get_image(self, image_id: int) -> dict[str, Any]:
        return await self._call(self._get_image, image_id)

    async def get_image_file(self, image_id: int, *, read_only: bool = False) -> dict[str, Any]:
        """Read the /view locator without loading generation settings or prompt snapshots."""
        return await self._call(self._get_image_file, image_id, read_only=read_only)

    async def get_legacy_preview_record(self, image_id: int) -> dict[str, Any]:
        """Only the empty receipt on an old output is eligible, never a failed capture."""
        return await self._call(self._get_legacy_preview_record, image_id)

    def _get_legacy_preview_record(self, image_id: int) -> dict[str, Any]:
        self.check_identity(read_only=True)
        row = self.connection.execute("""
            SELECT i.id, i.batch_id, i.prompt_id, i.filename, i.subfolder, i.file_type,
                   i.created_at, i.work_id, i.original_json, i.sample_seed, i.prompt_seed,
                   i.sequence, i.execution_context_json, i.positive_prompt, i.negative_prompt, i.single_runtime_json,
                   m.sha256 AS matched_sha256,
                   CASE WHEN json_valid(i.settings_json) THEN
                       CASE json_extract(i.settings_json, '$.base_mode')
                           WHEN 'dual_sampler' THEN json_extract(i.settings_json, '$.single.dual.second_pipeline')
                           WHEN 'normal' THEN json_extract(i.settings_json, '$.single.normal_pipeline')
                       END
                   END AS active_pipeline,
                   CASE WHEN NOT json_valid(i.settings_json) THEN NULL
                        WHEN json_type(i.settings_json)!='object' THEN NULL
                        WHEN json_type(i.settings_json, '$.pipeline_version') IS NULL THEN 2
                        WHEN json_type(i.settings_json, '$.pipeline_version')='integer'
                        THEN json_extract(i.settings_json, '$.pipeline_version') END AS pipeline_version
            FROM images i JOIN batches b ON i.batch_id=b.id
            JOIN artwork_previews p ON p.image_id=i.id
            LEFT JOIN legacy_originals m ON m.image_id=i.id
            WHERE i.id=? AND i.file_type='output' AND i.original_json='{}'
              AND b.request_key IS NULL
        """, (image_id,)).fetchone()
        if row is None:
            raise ImageLocationError("暂无预览", code="preview_unavailable", status=404)
        record = attach_artwork_identity(dict(row), self.library_id)
        if legacy_eligible(record):
            record["legacy_access"] = True
        for field in ("execution_context", "single_runtime"):
            raw = record.pop(field + "_json")
            try:
                record[field] = json.loads(raw)
            except (ValueError, TypeError, RecursionError):
                record[field] = None
        return record

    def _get_image_file(self, image_id: int, *, read_only: bool = False) -> dict[str, Any]:
        # The record may still be readable on an open SQLite handle after the
        # operator has moved or restored the library. Re-check its live owner.
        self.check_identity(read_only=read_only)
        row = self.connection.execute(
            "SELECT id, batch_id, prompt_id, filename, subfolder, file_type, created_at, work_id, original_json "
            "FROM images WHERE id = ?", (image_id,)
        ).fetchone()
        if row is None:
            raise KeyError(image_id)
        record = attach_artwork_identity(dict(row), self.library_id)
        self._attach_legacy([record], include_match=True)
        return record

    def _attach_legacy(self, records: list[dict], *, include_match: bool = False) -> None:
        candidates = {r["id"]: r for r in records if r["original"].get("code") == "legacy" and legacy_eligible(r)}
        if not candidates:
            return
        ids = ",".join("?" for _ in candidates)
        for row in self.connection.execute(f"""
            SELECT i.id, m.artwork_ref, m.environment_id, m.directory_id, m.size, m.sha256
            FROM images i JOIN batches b ON b.id=i.batch_id
            LEFT JOIN legacy_originals m ON m.image_id=i.id
            WHERE i.id IN ({ids}) AND i.original_json='{{}}' AND b.request_key IS NULL
        """, tuple(candidates)):
            record = candidates[row["id"]]
            record["legacy_access"] = True
            if include_match and row["artwork_ref"] == record["artwork_ref"]:
                record["legacy_match"] = dict(row)

    def _get_image(self, image_id: int) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT images.*, batches.total AS batch_total FROM images JOIN batches ON batches.id = images.batch_id WHERE images.id = ?",
            (image_id,),
        ).fetchone()
        if row is None:
            raise KeyError(image_id)
        record = self._image_row(row)
        self._attach_outputs([record])
        return record

    def _attach_outputs(self, records: list[dict]) -> None:
        self._attach_legacy(records)
        artwork_previews.attach(self.connection, records)
        for record in records:
            record["model_load"] = {"status": "unverified"}
        if not records or not batch_requests.supported(self.connection):
            return
        items = {row["id"]: row for row in records}
        placeholders = ",".join("?" for _ in items)
        slots = {}
        for row in self.connection.execute(f"""SELECT image_id,work_id,attempt_id,node_id,position,receipt_digest
                FROM attempt_outputs WHERE image_id IN ({placeholders})""", tuple(items)):
            record = items[row["image_id"]]
            if record["work_id"] == row["work_id"]:
                record["output"] = {key: row[key] for key in ("attempt_id", "node_id", "position")}
                slots.setdefault(row["attempt_id"], []).append((row, record))
        batch_outputs.attach_loads(self.connection, slots)

    def _image_row(self, row: sqlite3.Row, folder_ids: list[str] | None = None) -> dict[str, Any]:
        result = attach_artwork_identity(dict(row), self.library_id)
        result["settings"] = json.loads(result.pop("settings_json"))
        result["resolved_selection"] = json.loads(result.pop("resolved_selection_json", "{}") or "{}")
        result["bound_resources"] = json.loads(result.pop("bound_resources_json", "{}") or "{}")
        result["prompt_assembly"] = json.loads(result.pop("prompt_assembly_json", "{}") or "{}")
        result["single_runtime"] = json.loads(result.pop("single_runtime_json", "{}") or "{}")
        result["execution_context"] = json.loads(result.pop("execution_context_json", "{}") or "{}")
        result["lora_runtime"] = json.loads(result.pop("lora_runtime_json", "{}") or "{}")
        result["workbench"] = result["settings"].get("workbench", "random")
        result["folder_ids"] = folder_ids if folder_ids is not None else self._artwork_memberships([result["id"]])[result["id"]]
        return result

    async def list_images(
        self, page: int = 1, limit: int = 24, workbench: str | None = None,
        *, before_id: int | None = None, folder_id: str | None = None,
        q: str = "", content_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._call(self._list_images, page, limit, workbench, before_id=before_id,
                                folder_id=folder_id, q=q, content_filter=content_filter)

    def _list_images(
        self, page: int = 1, limit: int = 24, workbench: str | None = None,
        *, before_id: int | None = None, folder_id: str | None = None,
        q: str = "", content_filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if before_id is not None and (
            type(before_id) is not int or not 1 <= before_id <= 2**63 - 1
        ):
            raise ValueError("before_id 必须为正整数图片 ID")
        if folder_id is not None and before_id is not None:
            raise WorkflowError("收藏夹按收藏时间分页，不能与 before_id 同时使用")
        page = max(1, page)
        limit = min(60, max(1, limit))
        conditions, params = [], ()
        collection_join = ""
        if folder_id is not None:
            self._require_artwork_folder(folder_id)
            collection_join = " JOIN artwork_memberships membership ON membership.image_id=images.id"
            conditions.append("membership.folder_id = ?")
            params += (folder_id,)
        if workbench:
            conditions.append("COALESCE(json_extract(images.settings_json, '$.workbench'), 'random') = ?")
            params += (workbench,)
        content_conditions, content_parameters = history_search.query_conditions(q, content_filter)
        conditions.extend(content_conditions)
        params += content_parameters
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        total = int(self.connection.execute("SELECT COUNT(*) FROM images" + collection_join + where, params).fetchone()[0])
        if before_id is not None:
            where += (" AND " if where else " WHERE ") + "images.id < ?"
            params += (before_id,)
        # Fetch one extra matching row, so an exact-size last page reports no
        # further results. Cursor requests never use a shifting row offset.
        pagination = " LIMIT ?" if before_id is not None else " LIMIT ? OFFSET ?"
        pagination_params = (limit + 1,) if before_id is not None else (limit + 1, (page - 1) * limit)
        rows = self.connection.execute(
            """
            SELECT images.*, batches.total AS batch_total
            FROM images JOIN batches ON batches.id = images.batch_id
            """ + collection_join + where
            + (" ORDER BY membership.added_at DESC, membership.image_id DESC" if folder_id is not None else " ORDER BY images.id DESC")
            + pagination,
            (*params, *pagination_params),
        ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        memberships = self._artwork_memberships([row["id"] for row in rows])
        items = [self._image_row(row, memberships[row["id"]]) for row in rows]
        self._attach_outputs(items)
        return {
            "items": items,
            "page": page,
            "limit": limit,
            "total": total,
            "pages": max(1, (total + limit - 1) // limit),
            "next_before_id": int(rows[-1]["id"]) if rows and folder_id is None else None,
            "has_more": has_more,
        }

    async def archived_pools(self, live: tuple[str, ...]) -> dict[str, str]:
        return await self._call(history_search.archived_pools, self.connection, live)

    async def content_filter_options(
        self, section: str, *, q: str = "", page: int = 1, limit: int = 40,
        term_ids: list[str] | None = None, attribute: str | None = None,
    ) -> dict[str, Any]:
        return await self._call(history_search.filter_options, self.connection, section,
                                q=q, page=page, limit=limit, term_ids=term_ids, attribute=attribute)

    @staticmethod
    def _artwork_id_chunks(values: list[Any]):
        # Stay below older SQLite variable limits without splitting the transaction.
        for offset in range(0, len(values), 500):
            yield values[offset:offset + 500]

    def _artwork_memberships(self, image_ids: list[int]) -> dict[int, list[str]]:
        memberships: dict[int, list[str]] = {image_id: [] for image_id in image_ids}
        for chunk in self._artwork_id_chunks(image_ids):
            placeholders = ",".join("?" for _ in chunk)
            for row in self.connection.execute(
                f"SELECT image_id,folder_id FROM artwork_memberships WHERE image_id IN ({placeholders}) ORDER BY folder_id", chunk
            ):
                memberships[row[0]].append(row[1])
        return memberships

    def _artwork_versions(self, image_ids: list[int]) -> dict[int, str]:
        found: dict[int, str] = {}
        for chunk in self._artwork_id_chunks(image_ids):
            placeholders = ",".join("?" for _ in chunk)
            for row in self.connection.execute(
                "SELECT id, batch_id, prompt_id, filename, subfolder, file_type, work_id, original_json "
                f"FROM images WHERE id IN ({placeholders})", chunk
            ):
                found[row["id"]] = attach_artwork_identity(dict(row), self.library_id)["artwork_ref"]
        return found

    @staticmethod
    def _membership_payload(memberships: dict[int, list[str]], versions: dict[int, str]) -> dict:
        return {"artworks": {str(image_id): versions[image_id] for image_id in memberships},
                "items": [{"id": image_id, "folder_ids": folders} for image_id, folders in memberships.items()]}

    async def read_artwork_memberships(self, image_ids: list[int]) -> dict[str, Any]:
        ids = [] if image_ids == [] else self.artwork_image_ids(image_ids)
        return await self._call(self._read_artwork_memberships, ids)

    def _read_artwork_memberships(self, image_ids: list[int]) -> dict[str, Any]:
        found = self._artwork_versions(image_ids)
        memberships = self._artwork_memberships([image_id for image_id in image_ids if image_id in found])
        return {**self._list_artwork_folders(), **self._membership_payload(memberships, found),
                "missing_image_ids": [image_id for image_id in image_ids if image_id not in found]}

    @staticmethod
    def artwork_image_ids(image_ids: Any) -> list[int]:
        if not isinstance(image_ids, list) or not image_ids:
            raise WorkflowError("请至少选择一张作品")
        if any(type(value) is not int or not 1 <= value <= 2**63 - 1 for value in image_ids):
            raise WorkflowError("作品 ID 必须为正整数")
        return list(dict.fromkeys(image_ids))

    @staticmethod
    def _artwork_folder_ids(folder_ids: Any, *, allow_empty: bool = False) -> list[str]:
        if not isinstance(folder_ids, list) or (not folder_ids and not allow_empty):
            raise WorkflowError("请至少选择一个收藏夹")
        if any(not isinstance(value, str) or not value or len(value) > 100
               or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value) for value in folder_ids):
            raise WorkflowError("收藏夹 ID 无效")
        return list(dict.fromkeys(folder_ids))

    def _require_artwork_folder(self, folder_id: str) -> sqlite3.Row:
        self._artwork_folder_ids([folder_id])
        row = self.connection.execute("SELECT * FROM artwork_folders WHERE id=?", (folder_id,)).fetchone()
        if row is None:
            raise KeyError(folder_id)
        return row

    def _artwork_folder_name(self, name: Any, folder_id: str | None = None) -> str:
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or any(unicodedata.category(char) in {"Cc", "Cs"} for char in name):
            raise WorkflowError("收藏夹名称需要 1-80 个字符，不能包含控制字符")
        name = name.strip()
        if any(row["id"] != folder_id and row["name"].casefold() == name.casefold()
               for row in self.connection.execute("SELECT id,name FROM artwork_folders")):
            raise WorkflowError("已存在同名作品收藏夹")
        return name

    async def list_artwork_folders(self) -> dict[str, Any]:
        return await self._call(self._list_artwork_folders)

    def _list_artwork_folders(self) -> dict[str, Any]:
        rows = self.connection.execute(
            "SELECT f.*,COUNT(m.image_id) AS count FROM artwork_folders f "
            "LEFT JOIN artwork_memberships m ON m.folder_id=f.id GROUP BY f.id ORDER BY f.sort_position,f.id"
        )
        return {"folders": [{**dict(row), "is_system": False} for row in rows],
                "total": self.connection.execute("SELECT COUNT(DISTINCT image_id) FROM artwork_memberships").fetchone()[0]}

    async def create_artwork_folder(self, name: str) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(self._create_artwork_folder, name)

    def _begin_collection_write(self) -> None:
        self.ensure_writable()
        self.connection.execute("BEGIN IMMEDIATE")
        self.check_identity()

    def _create_artwork_folder(self, name: str) -> dict[str, Any]:
        self._begin_collection_write()
        name = self._artwork_folder_name(name)
        folder_id = uuid.uuid4().hex
        position = self.connection.execute("SELECT COALESCE(MAX(sort_position),-1)+1 FROM artwork_folders").fetchone()[0]
        self.connection.execute("INSERT INTO artwork_folders(id,name,created_at,sort_position) VALUES(?,?,?,?)",
                                (folder_id, name, _now(), position))
        self.connection.commit()
        payload = self._list_artwork_folders()
        return {**payload, "folder": next(item for item in payload["folders"] if item["id"] == folder_id)}

    async def rename_artwork_folder(self, folder_id: str, name: str) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(self._rename_artwork_folder, folder_id, name)

    def _rename_artwork_folder(self, folder_id: str, name: str) -> dict[str, Any]:
        self._begin_collection_write()
        self._require_artwork_folder(folder_id)
        name = self._artwork_folder_name(name, folder_id)
        self.connection.execute("UPDATE artwork_folders SET name=? WHERE id=?", (name, folder_id))
        self.connection.commit()
        payload = self._list_artwork_folders()
        return {**payload, "folder": next(item for item in payload["folders"] if item["id"] == folder_id)}

    async def reorder_artwork_folders(self, folder_ids: list[str]) -> dict[str, Any]:
        self.ensure_writable()
        ids = self._artwork_folder_ids(folder_ids, allow_empty=True)
        if len(ids) != len(folder_ids):
            raise WorkflowError("收藏夹排序不能包含重复 ID")
        return await self._call(self._reorder_artwork_folders, ids)

    def _reorder_artwork_folders(self, folder_ids: list[str]) -> dict[str, Any]:
        self._begin_collection_write()
        current = [row[0] for row in self.connection.execute("SELECT id FROM artwork_folders ORDER BY sort_position,id")]
        if set(current) != set(folder_ids):
            raise ArtworkCollectionConflict("收藏夹列表已变化，请刷新后重新排序", current_folder_ids=current,
                                            missing_folder_ids=[item for item in folder_ids if item not in set(current)])
        self.connection.executemany("UPDATE artwork_folders SET sort_position=? WHERE id=?", enumerate(folder_ids))
        self.connection.commit()
        return self._list_artwork_folders()

    async def delete_artwork_folder(self, folder_id: str) -> dict[str, Any]:
        self.ensure_writable()
        return await self._call(self._delete_artwork_folder, folder_id)

    def _delete_artwork_folder(self, folder_id: str) -> dict[str, Any]:
        self._begin_collection_write()
        self._require_artwork_folder(folder_id)
        affected = [row[0] for row in self.connection.execute(
            "SELECT image_id FROM artwork_memberships WHERE folder_id=? ORDER BY image_id", (folder_id,)
        )]
        self.connection.execute("DELETE FROM artwork_folders WHERE id=?", (folder_id,))
        versions = self._artwork_versions(affected)
        self.connection.commit()
        memberships = self._artwork_memberships(affected)
        return {**self._list_artwork_folders(), "deleted": True, "affected_image_ids": affected,
                "changed_image_ids": affected, "changed_count": len(affected),
                **self._membership_payload(memberships, versions)}

    async def update_artwork_memberships(self, image_ids: list[int], folder_ids: list[str], action: str = "add",
                                         *, artworks: dict | None = None) -> dict[str, Any]:
        self.ensure_writable()
        ids = self.artwork_image_ids(image_ids)
        folders = self._artwork_folder_ids(folder_ids)
        if not isinstance(action, str) or action not in {"add", "remove"}:
            raise WorkflowError("收藏操作必须为 add 或 remove")
        expected = artwork_references(ids, artworks) if artworks is not None else None
        return await self._call(self._update_artwork_memberships, ids, folders, action, expected)

    def _update_artwork_memberships(self, image_ids: list[int], folder_ids: list[str], action: str,
                                    expected: dict[int, str] | None) -> dict[str, Any]:
        self._begin_collection_write()
        available_folders = {row[0] for row in self.connection.execute("SELECT id FROM artwork_folders")}
        missing_folders = [folder_id for folder_id in folder_ids if folder_id not in available_folders]
        found = self._artwork_versions(image_ids)
        missing_images = [image_id for image_id in image_ids if image_id not in found]
        if missing_folders or missing_images:
            raise ArtworkCollectionConflict("部分作品或收藏夹已不存在，本次收藏未修改，请刷新后重试",
                                            missing_image_ids=missing_images, missing_folder_ids=missing_folders)
        if expected is not None and expected != found:
            raise ImageLocationError("作品版本已变化，收藏未修改，请重新选择作品", code="artwork_changed")
        before = self._artwork_memberships(image_ids)
        change_start = self.connection.total_changes
        if action == "add":
            latest = self.connection.execute("SELECT COALESCE(MAX(added_at),0) FROM artwork_memberships").fetchone()[0]
            timestamp = max(time.time_ns() // 1000, latest + 1)
            self.connection.executemany(
                "INSERT INTO artwork_memberships(folder_id,image_id,added_at) VALUES(?,?,?) "
                "ON CONFLICT(folder_id,image_id) DO NOTHING",
                ((folder_id, image_id, timestamp) for folder_id in folder_ids for image_id in image_ids),
            )
        else:
            self.connection.executemany("DELETE FROM artwork_memberships WHERE folder_id=? AND image_id=?",
                                        ((folder_id, image_id) for folder_id in folder_ids for image_id in image_ids))
        changed_count = self.connection.total_changes - change_start
        self.connection.commit()
        memberships = self._artwork_memberships(image_ids)
        changed_image_ids = [image_id for image_id in image_ids if before[image_id] != memberships[image_id]]
        return {**self._list_artwork_folders(), **self._membership_payload(memberships, found),
                "changed_count": changed_count, "updated_count": len(changed_image_ids),
                "changed_image_ids": changed_image_ids}

    async def delete_image(self, image_id: int) -> bool:
        self.ensure_writable()
        return await self._call(self._delete_image, image_id)

    def _delete_image(self, image_id: int) -> bool:
        self.ensure_writable()
        cursor = self.connection.execute("DELETE FROM images WHERE id = ?", (image_id,))
        self.connection.commit()
        return cursor.rowcount > 0

    def close_unstarted(self) -> None:
        """Synchronous construction failed before an event loop owned this store."""
        self._executor.shutdown(wait=True)
        self.connection.close()

    async def close(self) -> None:
        await self._call(self.connection.close)
        self._executor.shutdown(wait=True)
