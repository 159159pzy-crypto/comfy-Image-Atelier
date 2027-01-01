"""Studio-local AnimaDex artist browsing, favorite migration, and preview caching."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from aiohttp import web
from PIL import Image

from . import artist_catalog as artists, artist_edits
from .async_utils import serialized_mutation
from .entry_cover_routes import _multipart
from .entry_identity import EntryConflict
from .animadex_directory import AnimaDexDirectory
from .animadex_sync import AnimaDexSync
from .animadex_thumbnails import ThumbnailCache
from .catalog import PromptCatalog
from .favorites import FavoritesService
from .thumbnails import encode_webp, MAX_SOURCE_PIXELS
from .workflow import WorkflowError


logger = logging.getLogger(__name__)


class ArtistLibrary:
    def __init__(self, directory: AnimaDexDirectory, catalog: PromptCatalog,
                 favorites: FavoritesService, client: Any, storage: str | Path):
        self.directory = directory
        self.catalog = catalog
        self.favorites = favorites
        self.client = client
        self.sync = AnimaDexSync(directory)
        self.cache = ThumbnailCache(Path(storage) / "animadex-thumbnails")
        self.preview_dir = Path(storage) / "animadex-artist-previews"
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        self._migration_lock = asyncio.Lock()
        self._lock = favorites._lock
        self._next_migration = 0.0
        self._favorite_slugs: set[str] = set()
        self._favorites_ready = False

    def apply_character_snapshot(self) -> None:
        if not self.directory.has_snapshot():
            return
        self.directory.preserve_legacy_characters(self.catalog.all_items("character"))
        self.catalog.use_animadex_characters(self.directory.character_items(),
                                             self.directory.unmatched_legacy_characters())

    async def startup_sync(self, token: str | None) -> None:
        await self.sync.start_on_startup(token)
        await asyncio.to_thread(self.apply_character_snapshot)

    def _read(self, fn, *args, **kwargs):
        with self.directory._connect() as db:
            db.execute("BEGIN")
            return fn(db, *args, **kwargs)

    @serialized_mutation
    async def _migrate(self, legacy):
        source, missing = await asyncio.to_thread(self._read, artist_edits.prepare_legacy, legacy)

        # The one-time marker and any unmatched local artists belong to the same
        # transaction as the merged favorite document, including on disk-full.
        def save_unmatched(db):
            if artists.resolve_names(db, [item["trigger"] for item in missing]):
                raise EntryConflict("画师目录已变化，请重试")
            for item in missing:
                artists.save_custom(db, {"name": item["trigger"], "nickname": item["nickname"]},
                                    create_id=item["id"], known_local=True)
            db.execute("INSERT OR REPLACE INTO directory.meta VALUES ('artist_favorites_imported','1')")

        stats = await self.favorites.expression_store.import_artist_favorites(
            source, catalog_path=self.directory.path, extra=save_unmatched)
        await asyncio.to_thread(self.directory.register_triggers)
        await self.refresh_favorite_priority()
        return {**stats, "available": True}

    async def ensure_favorites_migrated(self) -> dict[str, Any]:
        """Import old plugin favorites once. A missing plugin must not stall every page."""
        async with self._migration_lock:
            if self.directory.meta("artist_favorites_imported") == "1":
                if not self._favorites_ready:
                    await self.refresh_favorite_priority()
                return {"imported": 0, "already_done": True}
            if time.monotonic() < self._next_migration:
                return {"imported": 0, "available": False}
            try:
                source = await asyncio.wait_for(self.client.favorites(), timeout=5)
                legacy = source.get("artist", {}) if isinstance(source, dict) else None
                if not isinstance(legacy, dict) or not isinstance(legacy.get("items", []), list):
                    raise ValueError("旧收藏格式无效")
            except Exception as error:
                self._next_migration = time.monotonic() + 60
                logger.info("旧画师收藏暂不可读，保留本机收藏 (%s)", type(error).__name__)
                if not self._favorites_ready:
                    await self.refresh_favorite_priority()
                return {"imported": 0, "available": False}
            return await self._migrate(legacy)

    async def refresh_favorite_priority(self) -> None:
        current = self.favorites.expression_store.get("anima", "artist")
        bound = await asyncio.to_thread(self._read, artists.bind_favorites, current["items"])
        slugs = {key.removeprefix("animadex:") for key in bound if key.startswith("animadex:")}
        if self._favorites_ready and slugs == self._favorite_slugs:
            return
        self._favorite_slugs = slugs
        try:
            await asyncio.to_thread(self.cache.set_favorite_artists, slugs)
        except (OSError, sqlite3.Error):
            logger.warning("未能更新画师缩略图缓存优先级", exc_info=True)
            self._favorites_ready = False
        else:
            self._favorites_ready = True

    async def query(self, fields, names_only=False):
        await self.ensure_favorites_migrated()
        names_only = names_only or fields.get("names_only", False)
        params = {k: fields[k] for k in ("categories", "count_bucket", "sort", "page", "limit", "selected_names",
                  "selected_only", "favorites_only", "ids", "local_only", "custom_group", "collection") if k in fields}
        for key in ("names_only", "selected_only", "favorites_only", "local_only"):
            if key in fields and not isinstance(fields[key], bool):
                raise WorkflowError(f"{key} 必须是布尔值")
        for key in ("q", "count_bucket", "score", "sort", "custom_group", "collection"):
            if key in fields and not isinstance(fields[key], str):
                raise WorkflowError(f"{key} 必须是字符串")
        return await asyncio.to_thread(
            self.directory.query_artists, query=fields.get("q", ""), score_bucket=fields.get("score", ""),
            favorites=await self.favorites.get("artist"), names_only=names_only, all_results=names_only, **params)

    @serialized_mutation
    async def select_favorites(self, body, **mode):
        store = self.favorites.expression_store
        current = store.get("anima", "artist")
        with _validate():
            result = await asyncio.to_thread(self._read, artist_edits.favorite_selection, current, body, **mode)
        await store.save(current, "anima", "artist")
        await self.refresh_favorite_priority()
        return {**(await self.favorites.get("artist")), **result}

    @serialized_mutation
    async def edit_groups(self, fn, *args, **kwargs):
        def write():
            with self.directory._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                return fn(db, *args, **kwargs)
        self.favorites.expression_store.ensure_writable()
        return await asyncio.to_thread(write)

    @serialized_mutation
    async def edit_custom(self, fields, *, item_id=None, image=None, delete=False):
        if set(fields) - {"name", "nickname", "customGroupId", "removePreview"}:
            raise ValueError("画师信息字段无效，预览请上传本地图片")
        remove = fields.get("removePreview", False)
        if not isinstance(remove, bool) or remove and image is not None:
            raise ValueError("预览图操作无效")
        store = self.favorites.expression_store
        current = store.get("anima", "artist")
        key = item_id or "custom:artist:" + uuid.uuid4().hex
        if image is not None:
            token = hashlib.sha256(image).hexdigest()[:20]
            fields["preview_path"] = f"/api/animadex/artists/custom/{key}/preview?v={token}"
        elif remove:
            fields["preview_path"] = ""
        if item_id:
            bound = await asyncio.to_thread(self._read, artists.bind_favorites, current["items"])
            old = bound.get(item_id)
            if old is not None:
                if delete:
                    current["items"].remove(old)
                else:
                    name, nickname = artists.validate_custom({**old, **fields})
                    old.update(name=name, nickname=nickname, artistId=key, isCustom=True)
        result = {}

        def persist(db):
            if delete:
                if not db.execute("DELETE FROM custom_artists WHERE id=?", (key,)).rowcount:
                    raise KeyError(key)
                db.execute("DELETE FROM artist_members WHERE artist_id=?", (key,))
                result["deleted"] = True
                return
            saved = artists.save_custom(db, fields, item_id=item_id, create_id=key)
            if image is not None:
                db.execute("INSERT OR REPLACE INTO artist_images VALUES (?,?)", (key, image))
            if remove:
                db.execute("DELETE FROM artist_images WHERE artist_id=?", (key,))
            result.update(self.directory._custom_item(saved))
            group = db.execute("SELECT group_id FROM artist_members WHERE artist_id=?", (key,)).fetchone()
            result["customGroupId"] = group[0] if group else ""

        await store.save(current, "anima", "artist", catalog_path=self.directory.path, extra=persist)
        if delete or remove or image is not None:
            try:
                self._legacy_image(key).unlink(missing_ok=True)
            except OSError:
                logger.warning("旧画师预览文件未能清理", exc_info=True)
        await asyncio.to_thread(self.directory.register_triggers)
        return result

    @serialized_mutation
    async def import_custom(self, fields, *, preview):
        store = self.favorites.expression_store
        current = store.get("anima", "artist")
        summary, groups, changes = await asyncio.to_thread(self._read, artist_edits.prepare_import, fields, current)
        if preview:
            return summary
        if "revision" in fields and fields["revision"] != summary["revision"]:
            raise EntryConflict("画师库或导入内容已变化，请重新预览")
        if summary["errorCount"]:
            bad = next(item for item in summary["rows"] if item["action"] == "error")
            raise WorkflowError(f"第 {bad['row']} 条：{bad['message']}")
        saved = []

        def persist(db):
            saved.extend(artist_edits.apply_import(db, self.directory, groups, changes))

        if changes:
            await store.save(current, "anima", "artist", catalog_path=self.directory.path, extra=persist)
            await asyncio.to_thread(self.directory.register_triggers)
        return {**summary, "items": saved, "importedCount": len(saved)}

    def _legacy_image(self, item_id):
        return self.preview_dir / (hashlib.sha256(item_id.encode("utf-8")).hexdigest() + ".webp")

    def read_custom_preview(self, item_id):
        with self.directory._connect() as db:
            row = db.execute("""SELECT c.preview_path, i.webp FROM custom_artists c
                LEFT JOIN artist_images i ON c.id=i.artist_id WHERE c.id=?""", (item_id,)).fetchone()
            if not row or not row["preview_path"]:
                raise KeyError(item_id)
            if row["webp"]:
                return row["webp"]
        path = self._legacy_image(item_id)
        if not path.is_file():
            raise KeyError(item_id)
        return path.read_bytes()

    async def thumbnail(self, kind: str, slug: str) -> Path:
        async with self.cache.request_lock(kind, slug):
            info = await asyncio.to_thread(self.directory.thumbnail_source, kind, slug)
            if not info:
                raise KeyError(slug)
            url, version = info
            return await self.cache.fetch(kind, slug, version, url)

    async def close(self) -> None:
        await self.cache.close()


@contextmanager
def _validate():
    try:
        yield
    except EntryConflict:
        raise
    except (TypeError, ValueError, OverflowError) as error:
        raise WorkflowError(str(error)) from error


def _encode_preview(body):
    if not body or len(body) > 8 * 1024 * 1024:
        raise WorkflowError("画师预览图为空或超过 8 MB")
    try:
        with Image.open(io.BytesIO(body)) as image:
            if image.width * image.height > MAX_SOURCE_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise WorkflowError("画师预览图尺寸或帧数超出限制")
            image.verify()
        return encode_webp(body, edge=1280, quality=84)
    except WorkflowError:
        raise
    except Exception as error:
        raise WorkflowError("画师预览图格式无效") from error


def _artist_filter_params(request: web.Request) -> dict[str, Any]:
    fields = dict(request.query)
    fields["categories"] = request.query.getall("category", [])
    fields["selected_names"] = [x for x in fields.get("selected", "").split("|") if x]
    for key in ("selected_only", "favorites_only", "local_only", "names_only"):
        fields[key] = fields.get(key) in ("1", "true")
    return fields


def register_artist_routes(app: web.Application, library: ArtistLibrary, read_json: Callable,
                           read_uploaded_image: Callable) -> None:
    decode = asyncio.Semaphore(2)

    async def status(_: web.Request) -> web.Response:
        return web.json_response({"snapshot_ready": library.directory.has_snapshot(),
                                  "version": library.directory.snapshot_version(),
                                  "sync": library.sync.public_status(),
                                  "special_triggers": await asyncio.to_thread(library.directory.special_triggers),
                                  "cache": await asyncio.to_thread(library.cache.stats)})

    async def list_artists(request: web.Request) -> web.Response:
        fields = await read_json(request) if request.method == "POST" else _artist_filter_params(request)
        with _validate():
            return web.json_response(await library.query(fields, request.path.endswith("/names")))

    async def favorite_selection(request: web.Request) -> web.Response:
        await library.ensure_favorites_migrated()
        body = await read_json(request)
        one_group = request.path.endswith("/favorite-group-selection")
        if "ids" in body:
            return web.json_response(await library.select_favorites(body, one_group=one_group))
        with _validate():
            names = artists.validated_strings(body.get("names"), "画师名称")
            if one_group:
                result = await library.favorites.update_artist_group_selection(names, body.get("groupId"), body.get("favorite"))
            else:
                result = await library.favorites.update_artist_selection(names, body.get("groupIds"))
            await library.refresh_favorite_priority()
            return web.json_response(result)

    async def edit_group(request: web.Request) -> web.Response:
        delete = request.method == "DELETE"
        body = {} if delete else await read_json(request)
        with _validate():
            result = await library.edit_groups(artists.change_group, request.match_info.get("group_id"), body, delete=delete)
            return web.json_response(result, status=201 if request.method == "POST" else 200)

    async def move(request: web.Request) -> web.Response:
        body = await read_json(request)
        if not isinstance(body.get("customGroupId"), str):
            raise WorkflowError("缺少自定义分组标识")
        with _validate():
            result = await library.edit_groups(artists.move_members, body.get("ids"), body["customGroupId"])
            return web.json_response(result)

    async def edit_custom(request: web.Request) -> web.Response:
        item_id = request.match_info.get("item_id")
        fields, image = {}, None
        delete = request.method == "DELETE"
        if not delete:
            if request.path.endswith("/preview"):
                async with decode:
                    image = await asyncio.to_thread(_encode_preview, (await read_uploaded_image(request))[0])
            elif request.content_type == "multipart/form-data":
                async with decode:
                    files, fields = await _multipart(request, "entry", 1, 1024 * 1024)
                    image = await asyncio.to_thread(_encode_preview, files[0][1])
            else:
                fields = await read_json(request)
        with _validate():
            result = await library.edit_custom(fields, item_id=item_id, image=image, delete=delete)
            return web.json_response(result, status=200 if item_id else 201)

    async def read_preview(request: web.Request) -> web.Response:
        data = await asyncio.to_thread(library.read_custom_preview, request.match_info["item_id"])
        return web.Response(body=data, content_type="image/webp", headers={"Cache-Control": "private, no-cache"})

    async def import_custom(request: web.Request) -> web.Response:
        fields = await read_json(request)
        preview = request.path.endswith("/preview")
        with _validate():
            result = await library.import_custom(fields, preview=preview)
        return web.json_response(result, status=200 if preview else 201)

    async def template(request: web.Request) -> web.Response:
        if request.path.endswith(".csv"):
            return web.Response(text=artist_edits.template_csv(), content_type="text/csv")
        return web.json_response([artist_edits.EXAMPLE])

    async def image(request: web.Request) -> web.FileResponse:
        # aiohttp normally lets handlers finish after a disconnect. Only abandon
        # this read when the browser leaves a page, never cancel a mutation.
        task = asyncio.create_task(library.thumbnail(request.match_info["kind"], request.match_info["slug"]))
        try:
            while not task.done():
                await asyncio.wait((task,), timeout=0.1)
                if not task.done() and (request.transport is None or request.transport.is_closing()):
                    raise asyncio.CancelledError
            return web.FileResponse(task.result(), headers={"Cache-Control": "private, max-age=86400"})
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def cache_status(_: web.Request) -> web.Response:
        return web.json_response(await asyncio.to_thread(library.cache.stats))

    async def clear_cache(_: web.Request) -> web.Response:
        return web.json_response({"cleared": await asyncio.to_thread(library.cache.clear)})

    app.router.add_get("/api/animadex/status", status)
    base = "/api/animadex/artists"
    app.router.add_get(base, list_artists)
    app.router.add_get(base + "/names", list_artists)
    app.router.add_post(base + "/query", list_artists)
    app.router.add_post(base + "/favorite-selection", favorite_selection)
    app.router.add_post(base + "/favorite-group-selection", favorite_selection)
    app.router.add_post(base + "/group-selection", move)
    app.router.add_post(base + "/groups", edit_group)
    app.router.add_put(base + "/groups/{group_id}", edit_group)
    app.router.add_delete(base + "/groups/{group_id}", edit_group)
    app.router.add_post(base + "/custom", edit_custom)
    app.router.add_put(base + "/custom/{item_id}", edit_custom)
    app.router.add_delete(base + "/custom/{item_id}", edit_custom)
    app.router.add_post(base + "/custom/{item_id}/preview", edit_custom)
    app.router.add_get(base + "/custom/{item_id}/preview", read_preview)
    app.router.add_get(base + "/import/template.json", template)
    app.router.add_get(base + "/import/template.csv", template)
    app.router.add_post(base + "/import/preview", import_custom)
    app.router.add_post(base + "/import", import_custom)
    app.router.add_get("/api/animadex/thumb/{kind:character|artist}/{slug}", image)
    app.router.add_get("/api/animadex/cache", cache_status)
    app.router.add_delete("/api/animadex/cache", clear_cache)
