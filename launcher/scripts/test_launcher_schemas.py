"""Run with python launcher/scripts/test_launcher_schemas.py."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from jsonschema.exceptions import ValidationError

from validate_manifests import ROOT, validate_config, validate_manifests


class LauncherSchemaTests(unittest.TestCase):
    def test_legacy_mode_and_extra_keys(self):
        validate_config({"schemaVersion": 1, "comfyRoot": "D:/ComfyUI", "extra": True})
        validate_config({"externalEnvironmentMode": None})
        validate_config({"externalEnvironmentMode": "readOnly", "comfyArguments": ["--cpu"]})

    def test_invalid_privilege_and_ports(self):
        for cfg in (
            {"externalEnvironmentMode": "launchOnly"},
            {"externalEnvironmentMode": "admin"},
            {"schemaVersion": 2},
            {"webPort": 8188},
            {"comfyPort": 65536},
            {"comfyArguments": "--cpu"},
        ):
            with self.subTest(cfg=cfg), self.assertRaises((ValidationError, ValueError)):
                validate_config(cfg)

    def test_v1_profile_aliases_and_unrecognized_values(self):
        samples = json.loads((ROOT.parent / "tests/fixtures/model-profile-v1.json").read_text(encoding="utf-8"))
        for name in samples["valid"]:
            with self.subTest(name=name):
                validate_config({"schemaVersion": 1, "selectedProfile": name})
        for name in samples["invalid"]:
            with self.subTest(name=name), self.assertRaises((ValidationError, ValueError)):
                validate_config({"schemaVersion": 1, "selectedProfile": name})

    def test_export_requires_unambiguous_aliases_supported_modes_and_stable_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = shutil.copytree(ROOT / "manifests", Path(tmp) / "inputs")
            for section in ("aliases", "random", "single", "model", "clip", "vae"):
                with self.subTest(section=section), self.assertRaises(ValueError):
                    data = json.loads((ROOT / "manifests/model-profiles.json").read_text(encoding="utf-8"))
                    if section in {"model", "clip", "vae"}:
                        data["profiles"][0]["resourceIds"][section] = "moss-sft"
                    else:
                        data["capabilities"]["anima"][section] = ["moss"] if section == "aliases" else []
                    (tree / "model-profiles.json").write_text(json.dumps(data), encoding="utf-8")
                    validate_manifests(tree)

    def test_new_install_wheels_agree_with_the_runtime_and_constraints(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = shutil.copytree(ROOT / "manifests", Path(tmp) / "inputs")
            source = (ROOT / "manifests/launcher-manifest.json").read_text(encoding="utf-8")
            for field in ("index", "torch", "vision", "audio", "pin", "extra_pin", "url", "abi", "count", "sha256", "size"):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    runtime = json.loads(source)
                    wheel = runtime["torchWheels"][0]
                    if field == "index":
                        runtime["torchIndex"] = "https://download.pytorch.org/whl/cu128"
                    elif field in ("torch", "vision", "audio"):
                        name = {"torch": "torch", "vision": "torchVision", "audio": "torchAudio"}[field]
                        runtime[name + "Version"] = "1.0.0"
                    elif field == "pin":
                        runtime["pythonConstraints"] = [
                            pin for pin in runtime["pythonConstraints"] if not pin.startswith("torchvision==")
                        ]
                    elif field == "extra_pin":
                        runtime["pythonConstraints"].append("Torch==2.11.0+cu128")
                    elif field == "url":
                        wheel["url"] = runtime["torchWheels"][1]["url"]
                    elif field == "abi":
                        for name in ("url", "executable"):
                            wheel[name] = wheel[name].replace("cp311", "cp313")
                    elif field == "count":
                        runtime["torchWheels"].pop()
                    else:
                        wheel[field] = "invalid" if field == "sha256" else 0
                    (tree / "launcher-manifest.json").write_text(json.dumps(runtime), encoding="utf-8")
                    validate_manifests(tree)

    def test_contracts_and_pins(self):
        validate_manifests(ROOT / "manifests")
        with tempfile.TemporaryDirectory() as tmp:
            tree = shutil.copytree(ROOT / "manifests", Path(tmp) / "inputs")
            for key, value in (("sha256", "f" * 63), ("size", -1), ("relativePath", "../escape")):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    model = json.loads((ROOT / "manifests/model-manifest.json").read_text(encoding="utf-8"))
                    model["models"][0][key] = value
                    (tree / "model-manifest.json").write_text(json.dumps(model), encoding="utf-8")
                    validate_manifests(tree)


if __name__ == "__main__":
    unittest.main()
