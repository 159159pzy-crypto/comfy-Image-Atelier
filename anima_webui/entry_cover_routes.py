"""Bounded, local-only uploads for the five pools and shared motifs."""
from __future__ import annotations

import asyncio

from aiohttp import BodyPartReader, MultipartReader, web
from aiohttp.http_exceptions import BadHttpMessage

from .catalog import SECTIONS
from .entry_cover_review import prepare
from .entry_covers import HASH, EntryCovers
from .http_security import LimitedMultipartStream, strict_json_loads
from .input_images import MAX_IMAGE_BYTES
from .workflow import WorkflowError

MAX_FILES = 128


async def _fields(request: web.Request, applying: bool):
    if request.content_type != "multipart/form-data":
        raise WorkflowError("请上传本地封面文件")
    if request.content_length is not None and request.content_length > request.client_max_size:
        raise web.HTTPRequestEntityTooLarge(max_size=request.client_max_size, actual_size=request.content_length)
    stream = LimitedMultipartStream(request.content, request.client_max_size)
    files, total, decision = [], 0, None
    try:
        async for part in MultipartReader(request.headers, stream):
            if not isinstance(part, BodyPartReader) or part.name not in ("review", "image"):
                raise WorkflowError("封面上传字段无效")
            image = part.name == "image"
            if image and (not part.filename or len(part.filename) > 512 or len(files) >= MAX_FILES):
                raise WorkflowError("请提供完整文件名，每批最多 128 张")
            limit = MAX_IMAGE_BYTES - total if image else 8192
            data = bytearray()
            while chunk := await part.read_chunk():
                if len(data) + len(chunk) > limit:
                    raise WorkflowError("同批封面总大小不能超过 20 MiB，确认信息不能超过 8 KiB")
                data.extend(chunk)
            if image:
                total += len(data)
                files.append((part.filename, bytes(data)))
            else:
                if decision is not None:
                    raise WorkflowError("封面确认信息重复")
                decision = strict_json_loads(bytes(data).decode("utf8"))
                if not isinstance(decision, dict):
                    raise WorkflowError("封面确认信息无效")
        while await stream.read(64 * 1024):
            pass
    except WorkflowError:
        raise
    except (ValueError, AssertionError, EOFError, RuntimeError, BadHttpMessage) as error:
        raise WorkflowError("封面上传数据无效") from error
    allowed = {"target", "token"} if applying else {"target"}
    if not files or decision is None or set(decision) - allowed:
        raise WorkflowError("缺少封面文件或确认信息无效")
    target = decision.get("target")
    if "target" in decision and (
        len(files) != 1 or not isinstance(target, dict) or set(target) != {"id", "entry_revision"}
        or not all(isinstance(value, str) and value for value in target.values())
    ):
        raise WorkflowError("单条配图需要一张图片、目标 ID 和修订")
    token = decision.get("token")
    if applying and (not isinstance(token, str) or not HASH.fullmatch(token)):
        raise WorkflowError("请先预览配对结果再确认")
    return files, target, token


def register_entry_cover_routes(app: web.Application, store: EntryCovers):
    decode = asyncio.Semaphore(2)

    async def upload(request: web.Request):
        section = request.match_info["section"]
        if section not in (*SECTIONS, "motif"):
            raise WorkflowError("封面分类无效")
        applying = request.match_info["operation"] == "apply"
        async with decode:
            files, target, token = await _fields(request, applying)
            images = await asyncio.to_thread(prepare, files)
            result = (await store.apply(section, images, target, token) if applying
                      else await store.plan(section, images, target))
        return web.json_response(result)

    async def image(request: web.Request):
        data = await store.read(request.match_info["identity"])
        if data is None:
            raise web.HTTPNotFound(text="本地封面不存在或校验失败")
        return web.Response(body=data, content_type="image/webp",
                            headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"})

    app.router.add_post("/api/entry-covers/{section}/{operation:preview|apply}", upload)
    app.router.add_get("/api/entry-covers/{identity}.webp", image)
