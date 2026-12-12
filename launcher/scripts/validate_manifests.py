"""Check versioned JSON inputs without fetching resources or loading the launcher."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]


def read(file: Path) -> dict:
    return json.loads(file.read_text(encoding="utf-8-sig"))


def validate_config(config: dict) -> None:
    validator = Draft202012Validator(read(ROOT / "schemas/launcher.schema.json"))
    validator.validate(config)
    if config.get("webPort", 8190) == config.get("comfyPort", 8188):
        raise ValueError("Workbench and ComfyUI ports must be distinct")


def validate_manifests(directory: Path) -> None:
    schema = read(ROOT / "schemas/manifests.schema.json")
    Draft202012Validator.check_schema(schema)
    names = {r["$ref"].split("/")[-1] for r in schema["anyOf"]}
    manifests = {file.stem: read(file) for file in directory.glob("*.json")}
    if names != manifests.keys():
        raise ValueError(f"Missing or unexpected manifests: {sorted(names ^ manifests.keys())}")
    for name, data in sorted(manifests.items()):
        validator = Draft202012Validator({
            "$defs": schema["$defs"], "$ref": f"#/$defs/{name}",
        })
        for error in validator.iter_errors(data):
            raise ValueError(f"{name}{error.json_path[1:]}: {error.message[:240]}")
        for key in ("tools", "nodes", "torchWheels", "profiles", "models"):
            items = data.get(key, [])
            if len({item["id"].casefold() for item in items}) != len(items):
                raise ValueError(f"{name}.{key}: duplicate id")
    profiles = manifests["model-profiles"]
    if profiles["defaultProfile"] not in {p["id"] for p in profiles["profiles"]}:
        raise ValueError("Unknown default model profile")
    runtime = manifests["launcher-manifest"]
    if runtime["version"] != (ROOT / "version.txt").read_text().strip():
        raise ValueError("Launcher version mismatch")
    if runtime["comfy"]["commit"] != manifests["comfy-pinned-requirements"]["comfyCommit"]:
        raise ValueError("ComfyUI pin mismatch")
    if (runtime["pythonRuntime"] != manifests["python-runtime"]
            or runtime["pythonVersion"] != runtime["pythonRuntime"]["version"]):
        raise ValueError("Python runtime mismatch")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Also check an existing launcher.json")
    args = parser.parse_args()
    validate_manifests(ROOT / "manifests")
    validate_config(read(args.config) if args.config else {"schemaVersion": 1})
    print("PASS: JSON schemas, launcher configuration and manifest pins")
