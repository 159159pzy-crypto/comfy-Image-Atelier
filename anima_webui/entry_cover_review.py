"""Match only whole names in the chosen pool, independently of file order."""
from __future__ import annotations

import hashlib
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from .entry_identity import EntryConflict, digest, revision
from .style_preset_covers import StylePresetCoverStore
from .workflow import WorkflowError


@dataclass(frozen=True)
class Upload:
    name: str
    original: str
    encoded: bytes
    error: str

    @property
    def identity(self) -> str:
        return hashlib.sha256(self.encoded).hexdigest()


def prepare(files: list[tuple[str, bytes]]) -> list[Upload]:
    images = []
    for name, raw in files:
        original = hashlib.sha256(raw).hexdigest()
        try:
            stem, _, extension = name.rpartition(".")
            if (not stem.strip() or extension.casefold() not in ("png", "jpg", "jpeg", "webp")
                    or any(ch in name for ch in ("/", "\\", "\x00"))):
                raise WorkflowError("请选择带有 PNG、JPEG 或 WebP 扩展名的本地图片")
            encoded = StylePresetCoverStore.encode(raw)
            images.append(Upload(name, original, encoded, ""))
        except WorkflowError as error:
            images.append(Upload(name, original, b"", str(error)))
    return images


def _key(name: str) -> str:
    return unicodedata.normalize("NFC", name.strip()).casefold()


def _names(entry: dict) -> set[str]:
    names = {entry["title"], entry.get("title_zh")}
    # Non-character bundled records keep the original, untranslated name in
    # subtitle. For people that field is the series, for custom items a note.
    if entry.get("builtin") and entry.get("section") != "character":
        names.add(entry.get("subtitle"))
    return {_key(name) for name in names if name and name.strip()}


def review(section, entries, images, target, covers, version, nonce):
    """Bind the decision to names, versions, exact file bytes and previous covers."""
    by_id = {item["id"]: item for item in entries}
    aliases = defaultdict(set)
    if target is not None:
        item = by_id.get(target["id"])
        if item is None or (item.get("entry_revision") or revision(item)) != target["entry_revision"]:
            raise EntryConflict()
    else:
        for item in entries:
            for name in _names(item):
                aliases[name].add(item["id"])

    hits = defaultdict(list)
    rows, identities, matched = [], {}, []
    for index, image in enumerate(images):
        ids = {target["id"]} if target else aliases.get(_key(image.name.rpartition(".")[0]), set())
        for identity in ids:
            hits[identity].append(index)
        row = {"filename": image.name}
        if image.error:
            row.update(status="invalid", reason=image.error)
        elif not ids:
            row.update(status="unmatched", reason="没有同名词条")
        elif len(ids) > 1:
            row.update(status="ambiguous", reason="名称或别名对应多个词条，请单条配图")
        else:
            identities[index], = ids
        rows.append(row)

    signature = []
    for index, identity in identities.items():
        row = rows[index]
        item = by_id[identity]
        row.update(id=identity, title=item["title"])
        if len(hits[identity]) > 1:
            row.update(status="multiple", reason="多张图片命中同一词条，请单条配图")
            continue
        current = covers.get(section + ":" + identity)
        row.update(status="matched", replaces=bool(current))
        signature.append((identity, item.get("entry_revision") or revision(item), current, images[index].identity))
        matched.append((item, images[index]))
    token = digest([nonce, section, target, version, [(f.name, f.original) for f in images],
                    [row["status"] for row in rows], signature])
    missing = [] if target else [item["title"] for item in entries if item["id"] not in hits]
    return {"rows": rows, "missing": missing, "matches": len(matched), "token": token}, matched
