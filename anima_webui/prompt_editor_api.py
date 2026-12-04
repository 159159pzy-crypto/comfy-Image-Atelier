"""Local tag completion. The launcher owns the editable settings and dictionary list."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import sqlite3

from aiohttp import web

from .model_profiles import MODEL_PROFILE_IDS
from .prompt_editor import PromptEditorDictionary
from .workflow import WorkflowError


def read_settings(directory: Path) -> tuple[dict, str]:
    defaults = {
        "enabled": True, "models": {"anima": True, "moss_image": True, "krea2": False},
        "show_chinese": True, "search_aliases": True, "max_results": 5,
        "weight_shortcuts": True, "weight_step": 0.1,
    }
    if (directory / ".reset-pending").exists():
        return defaults, "reset"
    try:
        data = (directory / "settings.json").read_bytes()
    except FileNotFoundError:
        data = b"{}"
    try:
        values = json.loads(data.decode("utf-8-sig"))
        if not isinstance(values, dict) or not isinstance(values.get("models", {}), dict):
            raise ValueError
        for key, default in defaults.items():
            if key == "models":
                for profile in MODEL_PROFILE_IDS:
                    enabled = values.get("models", {}).get(profile, default[profile])
                    if type(enabled) is not bool:
                        raise ValueError
                    default[profile] = enabled
            elif key in values:
                value = values[key]
                if type(default) is bool and type(value) is not bool:
                    raise ValueError
                if key == "max_results" and (type(value) is not int or not 1 <= value <= 30):
                    raise ValueError
                if key == "weight_step" and (type(value) not in (int, float) or not 0.01 <= value <= 1):
                    raise ValueError
                defaults[key] = value
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise web.HTTPServiceUnavailable(reason="提示词编辑设置无效，请在启动器设置中检查或恢复默认") from exc
    try:
        state = (directory / "dictionaries.json").stat()
        stamp = f"{state.st_mtime_ns},{state.st_size},{state.st_ino}"
    except FileNotFoundError:
        stamp = ""
    return defaults, hashlib.sha256(data + stamp.encode()).hexdigest()[:24]


def register_prompt_editor_routes(app, storage, json_body, query_bool):
    editor = PromptEditorDictionary(storage)
    directory = storage / "prompt-editor"

    async def local_read(function, *args, **kwargs):
        try:
            return await asyncio.to_thread(function, *args, **kwargs)
        except (OSError, EOFError, ValueError, KeyError, sqlite3.DatabaseError) as exc:
            logging.getLogger(__name__).warning("Unable to read prompt editor files: %s", exc)
            raise web.HTTPServiceUnavailable(reason="提示词编辑字典不可用，请检查启动器内的字典信息") from exc

    async def settings(request):
        options, revision = await local_read(read_settings, directory)
        manifest = await local_read(lambda: editor.manifest)
        return web.json_response({"settings": options, "revision": revision, "dictionary": manifest})

    async def search(request):
        profile = request.query.get("profile", "anima")
        query = request.query.get("q", "").strip()
        if profile not in MODEL_PROFILE_IDS or len(query) > 256:
            raise WorkflowError("模型或标签查询无效")
        negative, artist = query_bool(request, "negative"), query_bool(request, "artist")
        options, revision = await local_read(read_settings, directory)
        results = []
        if query and options["enabled"] and options["models"][profile]:
            results = await local_read(
                editor.search, query, profile, limit=options["max_results"], aliases=options["search_aliases"],
                show_chinese=options["show_chinese"], artist=artist, negative=negative,
            )
        return web.json_response({"results": results, "revision": revision})

    async def accept(request):
        body = await json_body(request)
        name, negative = body.get("name"), body.get("negative", False)
        profile = body.get("profile", "anima")
        if (not isinstance(name, str) or not 0 < len(name) <= 512 or type(negative) is not bool
                or profile not in MODEL_PROFILE_IDS):
            raise WorkflowError("标签确认参数无效")
        options, _ = await local_read(read_settings, directory)
        recorded = (options["enabled"] and options["models"][profile]
                    and await local_read(editor.accept, name, negative=negative))
        return web.json_response({"recorded": recorded})

    app.router.add_get("/api/prompt-editor/settings", settings)
    app.router.add_get("/api/prompt-editor/search", search)
    app.router.add_post("/api/prompt-editor/accept", accept)
