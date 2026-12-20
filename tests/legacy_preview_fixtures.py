"""Seed an isolated history-thumbnails directory using the 1.9.0 disk format."""
import hashlib
import json
from pathlib import Path


def cache_legacy_thumbnail(data_dir: Path, record: dict, body: bytes,
                           base_url: str = "http://127.0.0.1:8188") -> Path:
    fields = ("id", "batch_id", "prompt_id", "created_at", "filename", "subfolder", "file_type")
    identity = {field: record[field] for field in fields}
    identity.update(backend=base_url.rstrip("/"), recipe="webp-512-q82-exif-icc-v1")
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    directory = data_dir / "history-thumbnails"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{record['id']}-{digest}.webp"
    path.write_bytes(body)
    return path
