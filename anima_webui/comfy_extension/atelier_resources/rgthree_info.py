"""Read optional rgthree metadata beside the exact registered LoRA file."""
import json
from pathlib import Path
import re

from .inspection_cache import file_identity, fingerprint


MAX_SIDECAR_BYTES = 8 * 1024 * 1024


def _text(value, length=512):
    return value.strip()[:length] if isinstance(value, str) else ""


def _fields(data):
    words = []
    trained = data.get("trainedWords")
    if isinstance(trained, list):
        for row in trained:
            # metadata-only entries are frequencies from the training corpus.
            if isinstance(row, dict) and (row.get("user") is True or row.get("civitai") is True
                                          or not row.get("metadata") and "count" not in row):
                words.append(row.get("word"))
    old = data.get("triggerWords")
    if isinstance(old, list):
        words.extend(old)
    seen = set()
    normalized = []
    for word in words:
        if not isinstance(word, str) or len(word) > 500:
            continue
        word = word.strip()
        if word and word.casefold() not in seen:
            normalized.append(word)
            seen.add(word.casefold())
            if len(normalized) >= 256:
                break
    return {"display_name": _text(data.get("name")), "base_model": _text(data.get("baseModel")),
            "trigger_words": normalized, "trigger_metadata_available": isinstance(trained, list) or isinstance(old, list)}


def read_sidecar(path: Path, identity, cache):
    sidecar = Path(str(path) + ".rgthree-info.json")
    cache_id = None
    try:
        if not sidecar.is_file():
            return {}
        if sidecar.is_symlink() or sidecar.resolve().parent != path.parent.resolve():
            raise ValueError("伴随文件不在模型所在目录")
        side_identity = file_identity(sidecar)
        file_fp = fingerprint(path, identity)
        cache_id = [file_fp, side_identity]
        cached = cache.get("rgthree", path, cache_id)
        if cached is not None:
            return cached
        if side_identity[2] > MAX_SIDECAR_BYTES:
            raise ValueError("伴随文件超过读取上限")
        with sidecar.open("rb") as stream:
            raw = stream.read(MAX_SIDECAR_BYTES + 1)
        if len(raw) != side_identity[2] or file_identity(sidecar) != side_identity:
            raise ValueError("伴随文件在检查期间发生变化")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("伴随文件内容必须为对象")
        digest = data.get("sha256")
        if digest:
            if not isinstance(digest, str) or not re.fullmatch(r"[A-Fa-f0-9]{64}", digest):
                raise ValueError("伴随文件 SHA-256 格式无效")
            if cache.sha256(path.resolve(), identity) != digest.lower():
                raise ValueError("伴随文件 SHA-256 与当前模型不符")
        else:
            binding = cache.get("rgthree-file", path, side_identity)
            if binding and binding.get("fingerprint") != file_fp:
                raise ValueError("模型已替换，原伴随文件未更新")
            modified = data.get("modified")
            if type(modified) in {int, float} and abs(modified - identity[3] / 1_000_000) > 1:
                raise ValueError("伴随文件记录的修改时间与当前模型不符")
            cache.put("rgthree-file", path, side_identity, {"fingerprint": file_fp})
        result = {**_fields(data), "metadata_source": "rgthree"}
        cache.put("rgthree", path, cache_id, result)
        return result
    except (OSError, ValueError, OverflowError, RecursionError) as error:
        result = {"metadata_warning": str(error)}
        if cache_id is not None and not isinstance(error, OSError):
            cache.put("rgthree", path, cache_id, result)
        return result
