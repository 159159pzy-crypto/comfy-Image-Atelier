"""Local, queryable AnimaDex metadata and Studio-owned artist entries."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote

from . import artist_catalog
from .character_labels import character_attributes, translated_names


def _csv_rows(value: str | bytes, label: str) -> list[dict[str, str]]:
    try:
        text = value.decode("utf-8-sig") if isinstance(value, bytes) else value
        rows = list(csv.DictReader(text.splitlines()))
    except (UnicodeError, csv.Error) as error:
        raise ValueError(f"AnimaDex {label} CSV 无法解析") from error
    if not rows:
        raise ValueError(f"AnimaDex {label} CSV 为空")
    return [{str(key or "").strip(): str(item or "").strip() for key, item in row.items()} for row in rows]


def _integer(value: Any, *, default: int = 0) -> int:
    try:
        result = int(str(value or "").strip())
    except (TypeError, ValueError):
        return default
    return max(0, result)


def _score(value: Any) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if 0 <= score <= 1 else None


def _list_field(row: dict[str, str], *names: str) -> list[str]:
    value = next((row[name] for name in names if row.get(name)), "")
    return list(dict.fromkeys(part.strip() for part in value.replace(";", "|").split("|") if part.strip()))


def _character_fields(row: dict[str, str]) -> dict[str, Any]:
    slug = row.get("character", "").strip()
    trigger = row.get("trigger", "").strip()
    copyright_slug = row.get("copyright", "").strip()
    if not slug or not trigger or not copyright_slug:
        raise ValueError("AnimaDex 人物记录缺少 character、trigger 或 copyright")
    tags = [part.strip() for part in row.get("core_tags", "").split(",") if part.strip()]
    pieces = trigger.split(",", 1)
    name = row.get("name", "").strip() or pieces[0].strip()
    series_name = row.get("copyright_name", "").strip() or (pieces[1].strip() if len(pieces) > 1 else copyright_slug)
    return {
        "slug": slug,
        "title": name,
        "copyright": copyright_slug,
        "subtitle": series_name,
        "prompt": ", ".join(dict.fromkeys([trigger, *tags])),
        "trigger": trigger,
        "tags": tags,
        **character_attributes(tags),
        "post_count": _integer(row.get("count")),
        "url": row.get("url", ""),
        "thumb_name": row.get("thumbname", "").strip(),
        "image_version": 0,
        "raw": row,
    }


def _artist_fields(row: dict[str, str]) -> dict[str, Any]:
    slug = row.get("artist", "").strip()
    trigger = row.get("trigger", "").strip() or slug.replace("_", " ")
    if not slug or not trigger:
        raise ValueError("AnimaDex 画师记录缺少 artist 或名称")
    categories = _list_field(row, "categories", "category", "classification")
    rating: dict[str, int] | None = None
    try:
        up, down = row.get("rating_up"), row.get("rating_down")
        if up not in (None, "") and down not in (None, ""):
            rating = {"up": _integer(up), "down": _integer(down)}
    except (TypeError, ValueError):
        rating = None
    return {
        "slug": slug,
        "name": row.get("name", "").strip() or trigger,
        "trigger": trigger,
        "count": _integer(row.get("count")),
        "url": row.get("url", ""),
        "score": _score(row.get("score")),
        "fav_count": _optional_integer(row.get("fav_count")),
        "rating": rating,
        "categories": categories,
        "thumb_name": row.get("thumbname", "").strip(),
        "image_version": 0,
        "raw": row,
    }


class AnimaDexDirectory:
    """SQLite snapshot used for offline metadata browsing and local artist entries."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()
        self.register_triggers()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS characters (
                    slug TEXT PRIMARY KEY, title TEXT NOT NULL, copyright TEXT NOT NULL, subtitle TEXT NOT NULL,
                    prompt TEXT NOT NULL, trigger TEXT NOT NULL, tags_json TEXT NOT NULL,
                    gender TEXT NOT NULL, hair TEXT NOT NULL, hair_length TEXT NOT NULL, eye TEXT NOT NULL,
                    post_count INTEGER NOT NULL, url TEXT NOT NULL, thumb_name TEXT NOT NULL,
                    image_version INTEGER NOT NULL, raw_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_characters_title ON characters(title COLLATE NOCASE, slug);
                CREATE INDEX IF NOT EXISTS ix_characters_copyright ON characters(copyright, post_count DESC);
                CREATE INDEX IF NOT EXISTS ix_characters_filters ON characters(gender, hair, hair_length, eye);
                CREATE TABLE IF NOT EXISTS artists (
                    slug TEXT PRIMARY KEY, name TEXT NOT NULL, trigger TEXT NOT NULL, count INTEGER NOT NULL,
                    url TEXT NOT NULL, score REAL, categories_json TEXT NOT NULL, thumb_name TEXT NOT NULL,
                    image_version INTEGER NOT NULL, raw_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_artists_count ON artists(count DESC, name COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS ix_artists_score ON artists(score DESC, count DESC);
                CREATE INDEX IF NOT EXISTS ix_artists_name ON artists(name COLLATE NOCASE, slug);
                CREATE TABLE IF NOT EXISTS artist_categories (slug TEXT NOT NULL, category TEXT NOT NULL,
                    PRIMARY KEY (slug, category), FOREIGN KEY(slug) REFERENCES artists(slug) ON DELETE CASCADE);
                CREATE INDEX IF NOT EXISTS ix_artist_category ON artist_categories(category, slug);
                CREATE TABLE IF NOT EXISTS artist_metrics (
                    slug TEXT PRIMARY KEY, fav_count INTEGER, rating_json TEXT, updated_at TEXT NOT NULL,
                    FOREIGN KEY(slug) REFERENCES artists(slug) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS custom_artists (
                    id TEXT PRIMARY KEY, normalized_name TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                    nickname TEXT NOT NULL, preview_path TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS legacy_character_items (
                    id TEXT PRIMARY KEY, item_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS character_legacy_aliases (
                    slug TEXT PRIMARY KEY, legacy_id TEXT NOT NULL, item_json TEXT NOT NULL,
                    FOREIGN KEY(slug) REFERENCES characters(slug) ON DELETE CASCADE
                );
            """)

            artist_catalog.initialize(db)

    def special_triggers(self, db=None) -> list[str]:
        if db is None:
            with self._connect() as db:
                return self.special_triggers(db)
        return [row[0] for row in db.execute("""
            SELECT trigger FROM artists WHERE instr(trigger,'@')
            UNION SELECT name FROM custom_artists WHERE instr(name,'@') ORDER BY 1""")]

    def register_triggers(self):
        from .prompt_lex import register_artist_triggers
        register_artist_triggers(self.special_triggers())

    def has_snapshot(self) -> bool:
        return bool(self.snapshot_version())

    def snapshot_version(self) -> str:
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key='catalog_version'").fetchone()
            return str(row[0]) if row else ""

    def meta(self, key: str, default: str = "") -> str:
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (str(key),)).fetchone()
            return str(row[0]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (str(key), str(value)))

    def apply_export(self, characters_csv: str | bytes, artists_csv: str | bytes,
                     index: dict[str, Any], version: str, *, prefixes: dict[str, str]) -> dict[str, int]:
        if not isinstance(index, dict) or not version:
            raise ValueError("AnimaDex 导出清单缺少版本索引或目录版本")
        character_rows = [_character_fields(row) for row in _csv_rows(characters_csv, "人物")]
        artist_rows = [_artist_fields(row) for row in _csv_rows(artists_csv, "画师")]
        for rows, key, label in ((character_rows, "slug", "人物"), (artist_rows, "slug", "画师")):
            slugs = [row[key] for row in rows]
            if len(slugs) != len(set(slugs)):
                raise ValueError(f"AnimaDex {label}导出包含重复标识")
        char_versions = index.get("chars") or index.get("characters") or {}
        artist_versions = index.get("artists") or {}
        if not isinstance(char_versions, dict) or not isinstance(artist_versions, dict):
            raise ValueError("AnimaDex 版本索引格式无效")
        for row in character_rows:
            row["image_version"] = _integer(char_versions.get(row["slug"]))
            if not row["thumb_name"]:
                row["thumb_name"] = _sanitize_filename(row["trigger"] or row["slug"])
        for row in artist_rows:
            row["image_version"] = _integer(artist_versions.get(row["slug"]))
            if not row["thumb_name"]:
                row["thumb_name"] = _sanitize_filename(row["trigger"] or row["slug"])
        encoded_prefixes = json.dumps(prefixes, ensure_ascii=False, sort_keys=True)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old_metrics = {
                    str(row["slug"]): (row["fav_count"], row["rating_json"], str(row["updated_at"]))
                    for row in db.execute("SELECT slug,fav_count,rating_json,updated_at FROM artist_metrics")
                }
                old_categories = {}
                for slug, category in db.execute("SELECT slug,category FROM artist_categories ORDER BY slug,category"):
                    old_categories.setdefault(slug, []).append(category)
                db.execute("DELETE FROM characters")
                db.execute("DELETE FROM artists")
                for row in character_rows:
                    db.execute("""INSERT INTO characters VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                        row["slug"], row["title"], row["copyright"], row["subtitle"], row["prompt"], row["trigger"],
                        json.dumps(row["tags"], ensure_ascii=False), row["gender"], row["hair"], row["hair_length"],
                        row["eye"], row["post_count"], row["url"], row["thumb_name"], row["image_version"],
                        json.dumps(row["raw"], ensure_ascii=False),
                    ))
                for row in artist_rows:
                    categories = row["categories"] or old_categories.get(row["slug"], [])
                    db.execute("""INSERT INTO artists VALUES (?,?,?,?,?,?,?,?,?,?)""", (
                        row["slug"], row["name"], row["trigger"], row["count"], row["url"], row["score"],
                        json.dumps(categories, ensure_ascii=False), row["thumb_name"], row["image_version"],
                        json.dumps(row["raw"], ensure_ascii=False),
                    ))
                    db.executemany("INSERT INTO artist_categories(slug,category) VALUES (?,?)",
                                   [(row["slug"], category) for category in categories])
                    saved_metrics = old_metrics.get(row["slug"])
                    metric_count = row.get("fav_count")
                    metric_rating = row.get("rating")
                    if metric_count is None and saved_metrics:
                        metric_count = saved_metrics[0]
                    if metric_rating is None and saved_metrics and saved_metrics[1]:
                        metric_rating = json.loads(saved_metrics[1])
                    if metric_count is not None or metric_rating is not None:
                        db.execute("INSERT OR REPLACE INTO artist_metrics(slug,fav_count,rating_json,updated_at) VALUES (?,?,?,?)",
                                   (row["slug"], metric_count,
                                    json.dumps(metric_rating, ensure_ascii=False) if metric_rating is not None else None,
                                    saved_metrics[2] if saved_metrics else "export"))
                db.executemany("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", [
                    ("catalog_version", str(version)), ("prefixes", encoded_prefixes),
                    ("index", json.dumps(index, ensure_ascii=False, separators=(",", ":"))),
                ])
                db.commit()
            except BaseException:
                db.rollback()
                raise
        self.register_triggers()
        return {"characters": len(character_rows), "artists": len(artist_rows)}

    def has_artist_categories(self) -> bool:
        with self._connect() as db:
            return bool(db.execute("SELECT 1 FROM artist_categories LIMIT 1").fetchone())

    def replace_artist_categories(self, values: dict[str, Iterable[str]], *, source: str = "api-cache") -> int:
        clean = {str(slug): list(dict.fromkeys(str(value).strip() for value in categories
                                               if str(value).strip()))
                 for slug, categories in values.items() if isinstance(categories, (list, tuple, set))}
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM artist_categories")
            db.execute("UPDATE artists SET categories_json='[]'")
            for slug, categories in clean.items():
                if not categories:
                    continue
                cursor = db.execute("UPDATE artists SET categories_json=? WHERE slug=?",
                                    (json.dumps(categories, ensure_ascii=False), slug))
                if cursor.rowcount:
                    db.executemany("INSERT OR IGNORE INTO artist_categories(slug,category) VALUES (?,?)",
                                   [(slug, category) for category in categories])
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('artist_categories_source',?)", (source,))
        return sum(bool(categories) for categories in clean.values())

    def match_artist_name(self, value: Any) -> dict[str, Any] | None:
        key = artist_catalog.artist_key(value)
        with self._connect() as db:
            candidates = [key]
            if key.startswith(("@", "by ")):
                candidates.append(key[1 if key.startswith("@") else 3:].strip())
            resolved = artist_catalog.resolve_names(db, candidates, remote_only=True)
            for name in candidates:
                if item_id := resolved.get(name):
                    return artist_catalog.paged_details(db, self, [item_id]).get(item_id)
        return None

    def filtered_artist_names(self, **options: Any) -> list[dict[str, str]]:
        options = {**options, "page": 1, "all_results": True, "names_only": True}
        return self.query_artists(**options)["items"]

    def character_items(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM characters ORDER BY post_count DESC,title COLLATE NOCASE,slug").fetchall()
            prefixes = self._prefixes(db)
            aliases = {str(row["slug"]): row for row in db.execute("SELECT slug,legacy_id,item_json FROM character_legacy_aliases")}
            return [self._character_item(row, prefixes, aliases.get(str(row["slug"]))) for row in rows]

    @staticmethod
    def _character_item(row: sqlite3.Row, prefixes: dict[str, str], alias: sqlite3.Row | None = None) -> dict[str, Any]:
        slug = str(row["slug"])
        preview = _thumbnail_url(prefixes.get("char_thumb", ""), row["thumb_name"], row["image_version"])
        legacy = json.loads(alias["item_json"]) if alias else {}
        title_zh, subtitle_zh = translated_names(slug, row["title"], row["copyright"], legacy)
        tags = json.loads(row["tags_json"])
        return {
            "id": str(alias["legacy_id"]) if alias else "animadex:" + slug,
            "raw_id": slug, "favorite_key": str(legacy.get("favorite_key") or legacy.get("raw_id")
                                                   or alias["legacy_id"] if alias else slug), "section": "character",
            "title": row["title"], "subtitle": row["subtitle"], "copyright": row["copyright"],
            "title_zh": title_zh, "subtitle_zh": subtitle_zh,
            "prompt": row["prompt"], "trigger": [row["trigger"]], "tags": tags,
            # Derive from the original tags even on an old, offline snapshot.
            **character_attributes(tags),
            "post_count": row["post_count"], "preview": preview, "preview_url": preview, "source": "AnimaDex",
            "source_id": "animadex", "origin": "animadex", "builtin": True, "animaDexId": slug,
            "url": row["url"], "image_version": row["image_version"],
            "legacy_favorite_key": str(legacy.get("favorite_key") or legacy.get("raw_id") or ""),
        }

    def preserve_legacy_characters(self, items: Iterable[dict[str, Any]]) -> dict[str, int]:
        """Keep old character records and IDs, mapping exact name/work matches to AnimaDex."""
        legacy: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict) or item.get("origin") not in {"plugin", "legacy"}:
                continue
            item_id = str(item.get("id") or "").strip()
            if item_id and item_id.startswith("custom:"):
                continue
            if item_id:
                legacy[item_id] = dict(item)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for item_id, item in legacy.items():
                db.execute("INSERT INTO legacy_character_items(id,item_json) VALUES (?,?) "
                           "ON CONFLICT(id) DO UPDATE SET item_json=excluded.item_json",
                           (item_id, json.dumps(item, ensure_ascii=False)))
            characters = db.execute("SELECT slug,title,subtitle,copyright FROM characters").fetchall()
            legacy_rows = db.execute("SELECT id,item_json FROM legacy_character_items").fetchall()
            remote_by_work: dict[tuple[str, str], set[str]] = {}
            for row in characters:
                slug = str(row["slug"])
                title_key = _name_key(row["title"])
                works = {_name_key(row["subtitle"]), _name_key(row["copyright"])} - {""}
                for work in works:
                    remote_by_work.setdefault((title_key, work), set()).add(slug)
            db.execute("DELETE FROM character_legacy_aliases")
            matched = 0
            unmatched: list[dict[str, Any]] = []
            aliased_slugs: set[str] = set()
            for row in sorted(legacy_rows, key=lambda value: str(value["id"]).casefold()):
                item = json.loads(row["item_json"])
                title_key = _name_key(item.get("title") or item.get("name"))
                works = sorted({_name_key(item.get("subtitle")), _name_key(item.get("copyright"))} - {""})
                candidates = set().union(*(remote_by_work.get((title_key, work), set()) for work in works))
                slug = next(iter(candidates)) if len(candidates) == 1 else ""
                if slug in aliased_slugs:
                    slug = ""
                if slug:
                    db.execute("INSERT INTO character_legacy_aliases(slug,legacy_id,item_json) VALUES (?,?,?)",
                               (slug, str(row["id"]), row["item_json"]))
                    aliased_slugs.add(slug)
                    matched += 1
                else:
                    item["origin"] = "legacy"
                    item["source_id"] = "legacy-local"
                    item["source"] = "旧人物条目"
                    item["legacy_retained"] = True
                    unmatched.append(item)
        return {"matched": matched, "unmatched": len(unmatched)}

    def unmatched_legacy_characters(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""SELECT item_json FROM legacy_character_items l
                WHERE NOT EXISTS (SELECT 1 FROM character_legacy_aliases a WHERE a.legacy_id=l.id)
                ORDER BY l.id COLLATE NOCASE""").fetchall()
        items = []
        for row in rows:
            try:
                item = json.loads(row["item_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            item["origin"] = "legacy"
            item["source_id"] = "legacy-local"
            item["source"] = "旧人物条目"
            item["legacy_retained"] = True
            items.append(item)
        return items

    def thumbnail_source(self, kind: str, slug: str) -> tuple[str, int] | None:
        if kind not in {"character", "artist"}:
            return None
        table, key = ("characters", "slug") if kind == "character" else ("artists", "slug")
        with self._connect() as db:
            row = db.execute(f"SELECT thumb_name,image_version FROM {table} WHERE {key}=?", (slug,)).fetchone()
            if row is None:
                return None
            prefix_key = "char_thumb" if kind == "character" else "artist_thumb"
            prefix = self._prefixes(db).get(prefix_key, "")
            url = _thumbnail_url(prefix, str(row["thumb_name"]), int(row["image_version"]))
            return (url, int(row["image_version"])) if url else None

    def query_artists(self, **options: Any) -> dict[str, Any]:
        return artist_catalog.query_artists(self, **options)

    @staticmethod
    def _artist_item(row: sqlite3.Row) -> dict[str, Any]:
        categories = json.loads(row["categories_json"])
        return {
            "id": "animadex:" + str(row["slug"]), "slug": str(row["slug"]), "name": str(row["name"]),
            "trigger": str(row["trigger"]), "prompt": "@" + str(row["trigger"]), "count": int(row["count"]),
            "score": row["score"], "categories": categories, "url": str(row["url"]),
            "favorite_key": str(row["slug"]), "section": "artist", "origin": "animadex", "source_id": "animadex",
            "builtin": True, "animaDexId": str(row["slug"]), "fav_count": row["cached_fav_count"],
            "rating": json.loads(row["cached_rating"]) if row["cached_rating"] else None,
            "preview": "", "preview_url": "", "image_version": int(row["image_version"]),
        }

    @staticmethod
    def _custom_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]), "slug": "", "name": str(row["name"]), "nickname": str(row["nickname"]),
            "trigger": str(row["name"]), "prompt": "@" + str(row["name"]), "count": None, "score": None,
            "categories": [], "url": "", "favorite_key": str(row["name"]), "section": "artist",
            "origin": "custom", "source_id": "local", "builtin": False, "animaDexId": None,
            "fav_count": None, "rating": None, "preview": str(row["preview_path"]),
            "preview_url": str(row["preview_path"]), "image_version": 0,
        }

    def cache_artist_metrics(self, metrics: dict[str, dict[str, Any]], *, updated_at: str = "") -> None:
        with self._lock, self._connect() as db:
            db.executemany("""INSERT INTO artist_metrics(slug,fav_count,rating_json,updated_at) VALUES (?,?,?,?)
                ON CONFLICT(slug) DO UPDATE SET
                  fav_count=COALESCE(excluded.fav_count,artist_metrics.fav_count),
                  rating_json=COALESCE(excluded.rating_json,artist_metrics.rating_json),
                  updated_at=excluded.updated_at""",
                [(str(slug), _optional_integer(value.get("fav_count")),
                  json.dumps(value.get("rating"), ensure_ascii=False) if value.get("rating") is not None else None,
                  updated_at) for slug, value in metrics.items() if isinstance(value, dict)])

    def save_custom_artist(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.save_custom_artists([payload])[0]

    def get_custom_artist(self, item_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM custom_artists WHERE id=?", (item_id,)).fetchone()
            return self._custom_item(row) if row else None

    def save_custom_artists(self, payloads: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = [self._custom_item(artist_catalog.save_custom(db, fields, upsert=True)) for fields in payloads]
        self.register_triggers()
        return result

    def update_custom_artist(self, item_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            item = self._custom_item(artist_catalog.save_custom(db, payload, item_id=item_id))
        self.register_triggers()
        return item

    def delete_custom_artist(self, item_id: str) -> bool:
        with self._lock, self._connect() as db:
            db.execute("DELETE FROM artist_members WHERE artist_id=?", (item_id,))
            deleted = db.execute("DELETE FROM custom_artists WHERE id=?", (item_id,)).rowcount > 0
        self.register_triggers()
        return deleted

    def _prefixes(self, db: sqlite3.Connection) -> dict[str, str]:
        row = db.execute("SELECT value FROM meta WHERE key='prefixes'").fetchone()
        try:
            value = json.loads(row[0]) if row else {}
            return value if isinstance(value, dict) else {}
        except (TypeError, json.JSONDecodeError):
            return {}


def _name_key(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _optional_integer(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, result)


def _sanitize_filename(value: str) -> str:
    invalid = '<>:"/\\|?*'
    return value.translate({ord(char): "_" for char in invalid}).rstrip(". ")


def _thumbnail_url(prefix: str, name: str, version: int) -> str:
    if not prefix or not name:
        return ""
    return f"{prefix.rstrip('/')}/{quote(name + '.webp', safe='()')}?v={int(version)}"
