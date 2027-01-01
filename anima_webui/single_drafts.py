"""Revisioned workbench edits. Never re-use generation validation to mutate a draft."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from typing import Any

from aiohttp import web

from . import draft_pools, random_drafts
from .creative import CreativeStore, replace_asset_references
from .model_profiles import normalize_model_profile
from .moss_layout import validate_layout
from .numeric_drafts import validate_numeric_edits
from .persistence import StorageReadOnlyError
from .workflow import WorkflowError

Draft = dict[str, Any]
_WINDOW = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_MAX_DRAFT_BYTES = 2 * 1024 * 1024
# Two complete 50,000-item selections can exceed 6 MiB. Leave room for
# both editor snapshots in a single bounded request (21 MiB server limit).
_MAX_RANDOM_DRAFT_BYTES = 8 * 1024 * 1024
_MAX_COMMAND_BYTES = 2 * _MAX_RANDOM_DRAFT_BYTES + _MAX_DRAFT_BYTES


def _initialize(db: sqlite3.Connection) -> None:
    required = {"single_drafts", "single_draft_branches", "single_draft_receipts", "single_draft_imports"}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if required.intersection(tables) and not required.issubset(tables):
        raise ValueError("单图稿数据表缺失，请保留现有资料并核对备份")
    db.execute("""CREATE TABLE IF NOT EXISTS single_drafts(
        profile TEXT PRIMARY KEY, revision INTEGER NOT NULL,
        operation TEXT NOT NULL, contents TEXT NOT NULL, checksum TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS single_draft_branches(
        profile TEXT NOT NULL, source TEXT NOT NULL, contents TEXT NOT NULL, checksum TEXT NOT NULL,
        PRIMARY KEY(profile,source))""")
    db.execute("""CREATE TABLE IF NOT EXISTS single_draft_receipts(
        profile TEXT NOT NULL, source TEXT NOT NULL, sequence INTEGER NOT NULL, fingerprint TEXT NOT NULL,
        revision INTEGER NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(profile,source))""")
    db.execute("""CREATE TABLE IF NOT EXISTS single_draft_imports(
        profile TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(profile,fingerprint))""")


def _encode(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError) as error:
        raise WorkflowError("草稿格式无效") from error


def _digest(text: str, limit: int = _MAX_COMMAND_BYTES) -> str:
    try:
        encoded = text.encode()
    except UnicodeError as error:
        raise WorkflowError("草稿含有无效字符") from error
    if len(encoded) > limit:
        raise WorkflowError("草稿过大，请精简内容后重试")
    return hashlib.sha256(encoded).hexdigest()


def _valid_keys(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return False
    if isinstance(value, list):
        return all(_valid_keys(child, depth + 1) for child in value)
    if isinstance(value, dict):
        return all(key not in {"__proto__", "constructor", "prototype"} and _valid_keys(child, depth + 1)
                   for key, child in value.items())
    return True


def _validate(profile: str, value: Any) -> Draft:
    if not isinstance(value, dict) or not _valid_keys(value):
        raise WorkflowError("草稿格式无效")
    if profile == random_drafts.SCOPE:
        random_drafts.validate(value)
        for entry in value["settings"].get("profiles", {}).values():
            _validate_seed(entry)
        _digest(_encode(value), _MAX_RANDOM_DRAFT_BYTES)
        return value
    settings = value.get("settings")
    if (not isinstance(settings, dict) or settings.get("model_profile") != profile
            or settings.get("workbench") != "single" or not isinstance(settings.get("single"), dict)):
        raise WorkflowError("单图草稿与档案不符")
    single = settings["single"]
    if (not all(isinstance(single.get(key, ""), str) for key in ("positive_prompt", "prefix", "suffix", "input_image_id"))
            or not isinstance(settings.get("negative_prompt", ""), str)
            or not all(isinstance(value.get(key, {}), dict) for key in ("samplingModes", "poolText", "manualPromptPreviews"))):
        raise WorkflowError("单图草稿的编辑内容无效")
    # An editor can hold temporarily invalid generation choices. Validate the
    # structure needed to reopen it without trimming text or resolving models.
    if (not re.fullmatch(r"[A-Za-z0-9_-]{0,128}", single.get("input_image_id", ""))
            or settings.get("generation_mode", "txt2img") not in ("img2img", "txt2img")
            or not isinstance(settings.get("upscalers", {}), dict)
            or not isinstance(single.get("prompt_processing", {}), dict)):
        raise WorkflowError("单图稿中的参考图或参数格式无效")
    for stack in (settings.get("loras", []), single.get("loras_secondary", [])):
        if not isinstance(stack, list) or not all(isinstance(item, dict) for item in stack):
            raise WorkflowError("单图稿中的 LoRA 列表无效")
    if "moss_layout" in settings:
        validate_layout(settings["moss_layout"])
    if "layoutUndo" in value or "previousLayout" in value or "layoutFrame" in value:
        _validate_versions(profile, value)
    _validate_seed(value)
    _digest(_encode(value), _MAX_DRAFT_BYTES)
    return value


def _validate_seed(value: Draft) -> None:
    validate_numeric_edits(value)
    for mode in value.get("samplingModes", {}).values():
        if not isinstance(mode, dict):
            raise WorkflowError("采样草稿格式无效")
        validate_numeric_edits(mode, {"steps", "cfg", "base_denoise", "seed",
                                      "dual.switch_step", "dual.scale", "dual.second_cfg"})
    if (value.get("seedMode", "fixed") not in ("fixed", "random")
            or type(value.get("seed", "")) not in (str, int)
            or type(value.get("promptSeed", 0)) not in (str, int)
            or not re.fullmatch(r"[0-9]{0,16}", str(value.get("seed", "")))
            or not re.fullmatch(r"[0-9]{1,10}", str(value.get("promptSeed", 0)))):
        raise WorkflowError("草稿种子格式无效")


def _validate_versions(profile: str, draft: Draft) -> None:
    if profile != "moss_image":
        raise WorkflowError("此单图稿不支持布局版本")
    # Previous releases persisted a second composition. Keep its original
    # format readable without treating it as the user's latest undo action.
    frames = [draft.get("layoutFrame")]
    for key in ("previousLayout", "layoutUndo"):
        if key not in draft:
            continue
        prior = draft[key]
        allowed = {"caption", "layout", "pieces", "frame"}
        if key == "layoutUndo":
            allowed.add("action")
            if not isinstance(prior, dict) or prior.get("action") not in ("append", "replace"):
                raise WorkflowError("构图撤销操作无效")
        if (not isinstance(prior, dict) or set(prior) - allowed
                or not isinstance(prior.get("caption"), str) or len(prior["caption"]) > 20000
                or not isinstance(prior.get("pieces", []), list)):
            raise WorkflowError("已保存的构图不完整")
        validate_layout(prior.get("layout"))
        frames.append(prior.get("frame"))
    for frame in frames:
        if frame is None:
            continue
        if (not isinstance(frame, dict) or set(frame) != {"width", "height"}
                or any(type(size) is not int or not 0 < size <= 4096 for size in frame.values())):
            raise WorkflowError("布局原画幅无效")


def _references(value: Draft | None) -> list[tuple[str, str]]:
    image = value["settings"].get("single", {}).get("input_image_id") if value else None
    return [("input", image)] if image else []


# These are edit boundaries, not the fields of a generation request. The positive
# text, MOSS boxes and their anchors must always move together. The same applies
# to an input and its use, a LoRA and owned triggers, and sampler mode snapshots.
_GROUPS = {
    "画面描述与区域": {"positive_prompt", "single_positive_prompt", "moss_layout", "layoutFrame",
                   "previousLayout", "layoutUndo"},
    "负面词": {"negative_prompt", "singleNegative"},
    "前缀与 LoRA": {"prefix", "single_prefix", "loras", "loras_secondary", "lora_managed_triggers",
                   "lora_prefix_managed_triggers", "secondary_managed_triggers", "restored_lora_triggers"},
    "后缀": {"suffix", "single_suffix"},
    "参考图与用途": {"input_image_id", "generation_mode", "resize_mode", "denoise"},
    "画布": {"width", "height"},
    "模型": {"model_name", "clip_name", "clip_type", "vae_name", "moss_variant", "resource_replacements"},
    "采样与种子": {"seedMode", "seed", "promptSeed", "samplingModes", "base_mode", "base_denoise", "steps", "cfg",
                  "sampler_name", "scheduler", "dual", "krea_variance"},
    "后处理": {"upscalers", "latent", "dlss"},
}
_FIELD_GROUP = {key: group for group, keys in _GROUPS.items() for key in keys}
_CONTAINERS = {("settings",), ("settings", "single"), ("poolText",), ("manualPromptPreviews",)}
Parts = dict[str, dict[tuple[str, ...], Any]]


def _parts(draft: Draft) -> Parts:
    if draft.get("settings", {}).get("workbench") == "random":
        return random_drafts.parts(draft, _FIELD_GROUP)
    parts = defaultdict(dict)

    def visit(value: Draft, path: tuple[str, ...]) -> None:
        for key, item in value.items():
            new_path = (*path, key)
            if new_path == ("numericEdits",):
                for field, raw in item.items():
                    owner = field.removeprefix("single.").split(".")[0]
                    prefix = "settings.single." if field.startswith("single.") else "settings."
                    parts[_FIELD_GROUP.get(owner, prefix + owner)][(*new_path, field)] = raw
            elif new_path in _CONTAINERS:
                visit(item, new_path)
            else:
                parts[_FIELD_GROUP.get(key, ".".join(new_path))][new_path] = item

    visit(draft, ())
    return parts


def _combine(current: Draft, incoming: Draft, groups: set[str]) -> Draft:
    result: Draft = {}
    saved, proposed = _parts(current), _parts(incoming)
    if incoming["settings"]["workbench"] == "random":
        groups = groups | random_drafts.missing_defaults(saved, proposed, groups)
    for parts, take in ((saved, False), (proposed, True)):
        for group, values in parts.items():
            if (group in groups) != take:
                continue
            for path, value in values.items():
                node = result
                for key in path[:-1]:
                    node = node.setdefault(key, {})
                node[path[-1]] = value
    return result


def _decode(row: sqlite3.Row) -> Draft:
    if _digest(row["contents"]) != row["checksum"]:
        raise WorkflowError("草稿校验失败，原内容已保留")
    return json.loads(row["contents"])


def _read(db: sqlite3.Connection, profile: str) -> Draft:
    row = db.execute("SELECT * FROM single_drafts WHERE profile=?", (profile,)).fetchone()
    if row is None:
        if db.execute("""SELECT 1 FROM single_draft_branches WHERE profile=?
                          UNION ALL SELECT 1 FROM single_draft_receipts WHERE profile=? AND revision>0 LIMIT 1""",
                      (profile, profile)).fetchone():
            raise WorkflowError("主稿缺失，已保留现有副本，请核对备份")
        return {"revision": 0, "operation": "", "draft": None, "clocks": {}, "candidates": []}
    current = _decode(row)
    candidates = [_decode(item) for item in db.execute(
        "SELECT * FROM single_draft_branches WHERE profile=? ORDER BY rowid DESC", (profile,))]
    return {**current, "revision": row["revision"], "operation": row["operation"], "candidates": candidates}


def _receipt(db: sqlite3.Connection, profile: str, source: str) -> Draft | None:
    row = db.execute("SELECT * FROM single_draft_receipts WHERE profile=? AND source=?", (profile, source)).fetchone()
    return {**dict(row), "operation": f'{source}:{row["sequence"]}'} if row else None


def _save_head(db: sqlite3.Connection, profile: str, state: Draft) -> None:
    content = _encode({"draft": state["draft"], "clocks": state["clocks"]})
    db.execute("INSERT OR REPLACE INTO single_drafts VALUES(?,?,?,?,?)",
               (profile, state["revision"], state["operation"], content, _digest(content)))
    replace_asset_references(db, "draft", f"single:{profile}", _references(state["draft"]))


def _keep(db: sqlite3.Connection, profile: str, state: Draft, source: str, command: Draft,
          groups: set[str], reason: str) -> None:
    candidate = {"operation": command["operation"], "base": command["base"], "revision": state["revision"],
                 "source": source, "reason": reason, "groups": sorted(groups), "draft": command["draft"]}
    if reason == "legacy":
        candidate["origin"] = command["origin"]
    content = _encode(candidate)
    db.execute("INSERT OR REPLACE INTO single_draft_branches VALUES(?,?,?,?)",
               (profile, source, content, _digest(content)))
    replace_asset_references(db, "draft_branch", f"single:{profile}:{source}", _references(command["draft"]))


def _edit(db: sqlite3.Connection, profile: str, state: Draft, command: Draft) -> str:
    before = _validate(profile, command.get("before"))
    value = _validate(profile, command.get("draft"))
    prior, proposed, saved = _parts(before), _parts(value), _parts(state["draft"] or {})
    changed = {key for key in prior.keys() | proposed.keys() if prior.get(key) != proposed.get(key)}
    source, base, clocks = command["window"], command["base"], state["clocks"]
    whole = command["action"] == "replace"
    if not changed and not whole:
        return "unchanged"
    random = profile == random_drafts.SCOPE
    if whole:
        if random:
            changed.update(random_drafts.replacement(command.get("target"), value, saved, proposed))
        else:
            changed.update(saved.keys() | proposed.keys())
    # One timestamp per author action, recorded before debouncing or retry.
    # Old libraries have two-part clocks (revision, window). A causally later
    # edit already saw the previous value, so only compare concurrent changes.
    edited = command.get("edited_at", 0)
    if type(edited) is not int or not 0 <= edited < 2**53:
        raise WorkflowError("草稿的编辑时间无效")
    barrier = clocks.get("*", (0, ""))
    if barrier[0] > base and (state["draft"] is None or len(barrier) == 3):
        # A clear also fences delayed requests after fresh typing has started.
        return "unchanged"
    accepted = set()
    for key in changed:
        clock = clocks.get(key, barrier)
        revision, author = clock[:2]
        if revision > base and author != source:
            stamp = clock[2] if len(clock) == 3 else 0
            if stamp and (edited, source) <= (stamp, author):
                continue
            if whole and not edited:
                # A legacy queued history load has no trustworthy edit time.
                return "unchanged"
        accepted.add(key)
    # A whole history import owns its settings and seeds together.
    if not accepted or (whole and accepted != changed):
        return "unchanged"
    current = state["draft"]
    merged = value if current is None or whole and not random else _combine(current, value, accepted)
    state["draft"] = _validate(profile, merged)
    for key in accepted:
        clocks[key] = (state["revision"], source, edited)
    return "saved"


def _replace(state: Draft, value: Draft | None) -> None:
    state.update(draft=value, clocks={"*": (state["revision"], "", 0) if value is None else (state["revision"], "")})


def _import(db: sqlite3.Connection, profile: str, state: Draft, command: Draft) -> str:
    origin = command.get("origin")
    permitted = {"key", "version", "savedAt"}
    versions = {"anima-studio:workbenches:v1": 1}
    if profile == random_drafts.SCOPE:
        permitted.update({"source", "retiredExpression"})
        versions.update({f"anima-random-studio:draft:v{n}": n for n in range(1, 5)})
    if (not isinstance(origin, dict) or not isinstance(origin.get("key"), str)
            or type(origin.get("version")) is not int or origin["version"] != versions.get(origin["key"])
            or not isinstance(origin.get("savedAt", ""), str) or len(origin.get("savedAt", "")) > 80
            or set(origin) - permitted or not isinstance(origin.get("source", ""), str)
            or len(origin.get("source", "")) > 100):
        raise WorkflowError("旧稿的来源或版本无效")
    value = _validate(profile, command.get("draft"))
    fingerprint = _digest(_encode(value))
    inserted = db.execute("INSERT OR IGNORE INTO single_draft_imports VALUES(?,?)", (profile, fingerprint))
    if not inserted.rowcount or state["draft"] == value:
        return "unchanged"
    if state["revision"] == 1:
        _replace(state, value)
        return "imported"
    groups = {"*"}
    if profile == random_drafts.SCOPE and state["draft"]:
        saved = _parts(state["draft"])
        groups = {key for key, section in _parts(value).items() if saved.get(key) != section}
        if not groups:
            return "unchanged"
    _keep(db, profile, state, "legacy:" + fingerprint, command, groups, "legacy")
    return "conflict"


def _write(db: sqlite3.Connection, profile: str, command: Draft) -> Draft:
    current = _read(db, profile)
    source, seq = command["window"], command["sequence"]
    last = _receipt(db, profile, source)
    fingerprint = _digest(_encode(command))
    if last and seq <= last["sequence"]:
        if seq == last["sequence"] and last["fingerprint"] != fingerprint:
            raise web.HTTPConflict(reason="同一个操作标识不能提交不同编辑")
        return {**current, "receipt": last}
    if command["base"] > current["revision"]:
        raise web.HTTPConflict(reason="草稿基础版本不在当前创作库中")
    retired = draft_pools.sanitize_command(db, command)
    current.update(revision=current["revision"] + 1, operation=command["operation"])
    if command.get("action") in ("edit", "replace"):
        outcome = _edit(db, profile, current, command)
    elif command.get("action") == "import":
        outcome = _import(db, profile, current, command)
    elif command.get("action") == "clear":
        if command["base"] != current["revision"] - 1:
            raise web.HTTPConflict(reason="草稿已被其他窗口更新，请刷新后再清空")
        _replace(current, None)
        outcome = "cleared"
    else:
        raise WorkflowError("未知的草稿操作")
    if outcome == "unchanged":
        current["revision"] -= 1
    else:
        _save_head(db, profile, current)
        if retired and profile == random_drafts.SCOPE and outcome in ("saved", "imported"):
            draft_pools.record_notice(db)
    db.execute("INSERT OR REPLACE INTO single_draft_receipts VALUES(?,?,?,?,?,?)",
               (profile, source, seq, fingerprint, current["revision"], outcome))
    return {**_read(db, profile), "receipt": _receipt(db, profile, source)}


def register_single_drafts(app: web.Application, store: CreativeStore, json_body) -> None:
    # An unavailable library or broken draft table must not block browsing or the other editors.
    failure = ""
    if store.available and not store.read_only_reason:
        try:
            store.initialize(_initialize)
        except (StorageReadOnlyError, ValueError) as error:
            failure = str(error)

    async def drafts(request: web.Request) -> web.Response:
        profile = (normalize_model_profile(request.match_info["profile"]) if "profile" in request.match_info
                   else random_drafts.SCOPE)
        if failure:
            raise StorageReadOnlyError(store.path, "single_drafts", failure)
        if request.method == "GET":
            source = request.query.get("window", "")
            result = await store.read(lambda db: {**_read(db, profile), "receipt": _receipt(db, profile, source)})
        else:
            command = await json_body(request)
            window, sequence = command.get("window"), command.get("sequence")
            if (not isinstance(window, str) or not _WINDOW.fullmatch(window)
                    or type(sequence) is not int or not 0 < sequence < 2**53
                    or command.get("operation") != f"{window}:{sequence}"
                    or type(command.get("base")) is not int or not 0 <= command["base"] < 2**53):
                raise WorkflowError("草稿的操作标识、顺序或修订无效")
            if command.get("database_id") != store.database_id:
                raise web.HTTPConflict(reason="创作库已更换，请保留当前输入并重新打开")
            result = await store.write(lambda db: _write(db, profile, command))
        if profile == random_drafts.SCOPE and await store.read(draft_pools.has_notice):
            result["pool_notice"] = True
        result.pop("clocks", None)
        return web.json_response({"database_id": store.database_id, **result})

    async def notice(request: web.Request) -> web.Response:
        body = await json_body(request)
        if body.get("database_id") != store.database_id:
            raise web.HTTPConflict(reason="创作库已更换")
        return web.json_response({"show": await store.write(draft_pools.consume_notice)})

    app.router.add_post("/api/drafts/random/pool-notice", notice)
    app.router.add_get("/api/drafts/single/{profile}", drafts, allow_head=False)
    app.router.add_post("/api/drafts/single/{profile}", drafts)
    app.router.add_get("/api/drafts/random", drafts, allow_head=False)
    app.router.add_post("/api/drafts/random", drafts)
