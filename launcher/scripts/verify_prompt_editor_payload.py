"""Exercise the prompt editor shipped inside a candidate EXE with all sockets disabled."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter
from zipfile import ZipFile


def verify(payload: Path, directory: Path) -> dict:
    app = directory / "workbench"
    with ZipFile(payload) as archive:
        for name in archive.namelist():
            if not (app / name).resolve().is_relative_to(app.resolve()):
                raise ValueError("Unexpected payload path")
        archive.extractall(app)
    assets = app / "anima_webui/prompt_editor_assets"
    manifest = json.loads((assets / "manifest.json").read_bytes())
    page = (app / "static/index.html").read_text(encoding="utf-8")
    frontend_hashes = {}
    for name in ("prompt-editor.js", "prompt-editor.css", "atelier-mark.png"):
        if f'"/static/{name}' not in page:
            raise ValueError(f"Embedded WebUI does not load {name}")
        frontend_hashes[name] = hashlib.sha256((app / "static" / name).read_bytes()).hexdigest()
    packed = assets / "tags.sqlite.gz"
    with packed.open("rb") as stream:
        packed_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    with gzip.open(packed, "rb") as stream:
        sqlite_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    if (packed_hash, sqlite_hash) != (manifest["compressed_sha256"], manifest["sqlite_sha256"]):
        raise ValueError("Dictionary payload hash mismatch")
    license_hashes = {}
    for source in manifest["sources"]:
        content = (assets / source["license_file"]).read_bytes()
        notice = content.decode("utf-8")
        if "Permission is hereby granted" not in notice or "Copyright" not in notice:
            raise ValueError(f'Missing copyright notice for {source["name"]}')
        license_hashes[source["license_file"]] = hashlib.sha256(content).hexdigest()
    if set(license_hashes) != {"LICENSE-ffdkj.txt", "LICENSE-TagComplete.txt"}:
        raise ValueError("Both upstream licenses must be present")

    def offline(event, args):
        if event.startswith("socket."):
            raise RuntimeError("Prompt editor attempted to open a network connection")

    sys.addaudithook(offline)
    sys.path.insert(0, str(app))
    from anima_webui.prompt_editor import PromptEditorDictionary

    data = directory / "offline-data"
    started = perf_counter()
    dictionary = PromptEditorDictionary(data)
    results = dictionary.search("蓝眼")
    cold_ms = round((perf_counter() - started) * 1000, 1)
    if "blue_eyes" not in {item["name"] for item in results}:
        raise ValueError("Embedded dictionary failed Chinese search")
    if not dictionary.accept("blue_eyes") or not dictionary.search("longhair"):
        raise ValueError("Embedded dictionary failed confirmation or alias search")
    settings_dir = data / "prompt-editor"
    custom = settings_dir / "custom"
    custom.mkdir(exist_ok=True, parents=True)
    identifier = "1be3421858004c518a687ce7aec992c7"
    filename = f"custom/{identifier}.json"
    (settings_dir / filename).write_text(json.dumps([{"tag": "blue_eyes", "zh": "晨光蓝色眼睛"}]), encoding="utf-8")
    index = settings_dir / "dictionaries.json"
    listing = {"schema_version": 1, "dictionaries": [
        {"id": identifier, "name": "color.csv", "file": filename, "kind": "translations", "count": 1}]}
    index.write_text(json.dumps(listing), encoding="utf-8")
    for instance in (dictionary, PromptEditorDictionary(data)):
        hits = instance.search("晨光蓝色眼睛")
        if not hits or hits[0]["name"] != "blue_eyes":
            raise ValueError("Custom translation was lost on reload")
    index.write_text('{"schema_version":1,"dictionaries":[]}', encoding="utf-8")
    if dictionary.search("晨光蓝色眼睛") or not dictionary.search("蓝眼"):
        raise ValueError("Removing a dictionary did not restore the bundled translation")
    return {"version": manifest["version"], "entries": manifest["entry_count"],
            "compressed_sha256": packed_hash, "sqlite_sha256": sqlite_hash, "cold_search_ms": cold_ms,
            "frontend_sha256": frontend_hashes, "license_sha256": license_hashes,
            "checks": ["webui", "licenses", "no-sockets", "chinese", "alias", "confirm", "custom-reload", "remove"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    args.report.write_text(json.dumps(verify(args.payload, args.work_dir), ensure_ascii=False, indent=2), encoding="utf-8")
