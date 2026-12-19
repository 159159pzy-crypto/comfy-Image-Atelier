"""HTTP operations on the independent Krea motif library."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from .krea_motifs import KreaMotifStore, MotifImportError, import_template


def register_krea_motif_routes(
    app: web.Application, store: KreaMotifStore,
    read_json: Callable[[web.Request], Awaitable[dict[str, Any]]],
    read_editor: Callable,
) -> None:
    async def library(request: web.Request) -> web.Response:
        return web.json_response(store.list(request.query.get("q", "")))

    async def cover(request: web.Request) -> web.FileResponse:
        path = store.cover_path(request.match_info["filename"])
        if path is None:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Content-Type": "image/webp"})

    async def save_item(request: web.Request) -> web.Response:
        item_id = request.match_info.get("id")
        fields, save = await read_editor(request)
        item = await store.save_item(fields, item_id, save_with_cover=save)
        return web.json_response(item, status=200 if item_id else 201)

    async def delete_item(request: web.Request) -> web.Response:
        await store.delete_item(request.match_info["id"], expected=request.query.get("entry_revision"))
        return web.json_response({"deleted": True})

    async def favorite_text(request: web.Request) -> web.Response:
        return web.json_response(await store.favorite_text(await read_json(request)))

    async def save_group(request: web.Request) -> web.Response:
        group_id = request.match_info.get("id")
        group = await store.save_group(await read_json(request), group_id)
        return web.json_response(group, status=200 if group_id else 201)

    async def groups(request: web.Request) -> web.Response:
        return web.json_response({"groups": store.groups()})

    async def delete_group(request: web.Request) -> web.Response:
        removed = await store.delete_group(request.match_info["id"])
        return web.json_response({"deleted": True, "deletedGroupIds": removed})

    async def folders(request: web.Request) -> web.Response:
        return web.json_response({"folders": store.folders()})

    async def save_folder(request: web.Request) -> web.Response:
        folder_id = request.match_info.get("id")
        folder = await store.save_group(await read_json(request), folder_id, personal=True)
        return web.json_response(folder, status=200 if folder_id else 201)

    async def delete_folder(request: web.Request) -> web.Response:
        removed = await store.delete_group(request.match_info["id"], personal=True)
        return web.json_response({"deleted": True, "deletedFolderIds": removed})

    async def preview(request: web.Request) -> web.Response:
        return web.json_response(await asyncio.to_thread(store.preview_import, await read_json(request)))

    async def commit(request: web.Request) -> web.Response:
        try:
            result = await store.import_items(await read_json(request))
        except MotifImportError as error:
            return web.json_response({"error": str(error), **error.preview}, status=400)
        return web.json_response(result)

    async def template(request: web.Request) -> web.Response:
        file_format = request.query.get("format", "json")
        content = import_template(file_format)
        return web.Response(text=content, content_type="text/csv" if file_format == "csv" else "application/json",
                            headers={"Content-Disposition": f'attachment; filename="krea-motifs.{file_format}"'})

    prefix = "/api/krea-motifs"
    app.add_routes([
        web.get(prefix, library),
        web.get(prefix + "/covers/{filename}", cover),
        web.post(prefix + "/items", save_item),
        web.post(prefix + "/favorite-text", favorite_text),
        web.patch(prefix + "/items/{id}", save_item),
        web.delete(prefix + "/items/{id}", delete_item),
        web.get(prefix + "/groups", groups),
        web.post(prefix + "/groups", save_group),
        web.patch(prefix + "/groups/{id}", save_group),
        web.delete(prefix + "/groups/{id}", delete_group),
        web.get(prefix + "/folders", folders),
        web.post(prefix + "/folders", save_folder),
        web.patch(prefix + "/folders/{id}", save_folder),
        web.delete(prefix + "/folders/{id}", delete_folder),
        web.post(prefix + "/import/preview", preview),
        web.post(prefix + "/import", commit),
        web.get(prefix + "/template", template),
    ])
