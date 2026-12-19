"""Check versioned JSON inputs without fetching resources or loading the launcher."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from urllib.parse import unquote

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]


def read(file: Path) -> dict:
    return json.loads(file.read_text(encoding="utf-8-sig"))


def profile_aliases(manifest: dict) -> dict[str, str]:
    ids = {profile["id"] for profile in manifest["profiles"]}
    if manifest["defaultProfile"] not in ids or manifest["capabilities"].keys() != ids:
        raise ValueError("Unknown default model profile or missing profile capabilities")
    aliases = {}
    for profile, capabilities in manifest["capabilities"].items():
        for alias in (profile, *capabilities["aliases"]):
            if not alias or alias != alias.strip().lower() or alias in aliases:
                raise ValueError("Invalid or duplicate model profile alias")
            aliases[alias] = profile
    return aliases


def validate_config(config: dict) -> None:
    selected = config.get("selectedProfile")
    if isinstance(selected, str):
        aliases = profile_aliases(read(ROOT / "manifests/model-profiles.json"))
        config = {**config, "selectedProfile": aliases.get(selected.strip().lower())}
    validator = Draft202012Validator(read(ROOT / "schemas/launcher.schema.json"))
    validator.validate(config)
    if config.get("webPort", 8190) == config.get("comfyPort", 8188):
        raise ValueError("Workbench and ComfyUI ports must be distinct")


def validate_gpu_wheels(runtime: dict) -> None:
    """Validate the same Windows archives that the installer will download."""
    index = runtime["torchIndex"]
    if not re.fullmatch(r"https://download\.pytorch\.org/whl/cu[0-9]+", index):
        raise ValueError("Expected an official CUDA wheel index")
    build = index.rsplit("/", 1)[1]
    abi = "cp" + "".join(runtime["pythonVersion"].split(".")[:2])
    names = {"torch": "torchVersion", "torchvision": "torchVisionVersion", "torchaudio": "torchAudioVersion"}
    wheels = {wheel["id"]: wheel for wheel in runtime["torchWheels"]}
    if wheels.keys() != names.keys():
        raise ValueError("Missing or unexpected GPU wheel")
    for name, field in names.items():
        version = f"{runtime[field]}+{build}"
        pins = [pin for pin in runtime["pythonConstraints"] if pin.partition("==")[0].strip().lower() == name]
        if pins != [f"{name}=={version}"]:
            raise ValueError(f"{name} constraint does not match the CUDA build")
        expected = f"{name}-{version}-{abi}-{abi}-win_amd64.whl"
        wheel = wheels[name]
        if wheel.get("executable") != expected or unquote(wheel["url"]) != f"{index}/{expected}":
            raise ValueError(f"{name} wheel does not match the Windows runtime")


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
    profile_aliases(profiles)
    models = {model["id"]: model for model in manifests["model-manifest"]["models"]}
    for profile in profiles["profiles"]:
        for role, category in (("model", "diffusion_models"), ("clip", "text_encoders"), ("vae", "vae")):
            model = models.get(profile["resourceIds"][role])
            if not model or model["category"] != category or model["relativePath"] != profile[role + "Name"]:
                raise ValueError(f"{profile['id']}: missing or mismatched {role} resource")
    runtime = manifests["launcher-manifest"]
    validate_gpu_wheels(runtime)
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
