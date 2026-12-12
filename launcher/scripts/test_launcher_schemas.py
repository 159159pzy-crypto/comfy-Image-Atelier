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
