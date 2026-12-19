"""The local file inspector feeds the normal selector, bindings and library without Manager."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from anima_webui.comfy import ComfyClient, ComfyHTTPError
from anima_webui.comfy_extension.atelier_resources.inspection_cache import cache_for
from anima_webui.comfy_extension.atelier_resources.inspector import inspect_lora_files, lora_sha256
from anima_webui.lora_binding import validate_frozen_resources
from anima_webui.lora_library import LoraLibraryService, LoraLibraryStore
from anima_webui.lora_triggers import LoraTriggerOverrideStore
from anima_webui.resource_usage import ResourceUsageStore
from anima_webui.workflow import WorkflowError


class LocalOnlyPeer(ComfyClient):
    """Real Comfy client and inspector, with an in-process transport and one tiny adapter."""
    filename = "artist.safetensors"

    def __init__(self, directory: Path):
        super().__init__()
        self.directory = directory
        self.file = directory / self.filename
        self.manager_rows = None
        self.digest_requests = 0
        header = {"__metadata__": {"ss_base_model_version": "anima"},
                  "layer.lora_A.weight": {"shape": [1, 2], "dtype": "F32", "data_offsets": [0, 8]},
                  "layer.lora_B.weight": {"shape": [2, 1], "dtype": "F32", "data_offsets": [8, 16]}}
        data = json.dumps(header).encode()
        self.file.write_bytes(len(data).to_bytes(8, "little") + data + bytes(16))
        Path(str(self.file) + ".rgthree-info.json").write_text(json.dumps({
            "name": "Local artist", "trainedWords": [{"word": "artist-style", "user": True},
                                                       {"word": "sky", "metadata": True, "count": 43}]}))

    def get_filename_list(self, category):
        return [self.filename] if category == "loras" else []

    def get_folder_paths(self, category):
        return [str(self.directory)]

    def get_user_directory(self):
        return str(self.directory / "user")

    async def _json(self, method, path, **kwargs):
        if path == "/object_info/LoraLoader":
            return {"LoraLoader": {"input": {"required": {"lora_name": [[self.filename]]}}}}
        if path == "/anima/resources/inspect":
            return {"version": 1, "items": [], "capabilities": {}, "lora_detection_version": 1,
                    "lora_files": inspect_lora_files(self)}
        if method == "POST" and path == "/anima/resources/lora-sha256":
            self.digest_requests += 1
            return lora_sha256(self, kwargs["json"]["name"], kwargs["json"]["fingerprint"])
        if self.manager_rows is not None:
            if path == "/api/lm/loras/roots":
                return {"success": True, "roots": [str(self.directory)]}
            if path.startswith("/api/lm/loras/list?"):
                return {"items": self.manager_rows, "total_pages": 1}
        raise ComfyHTTPError("not installed", 404)

    async def close(self):
        cache_for(self).close()
        await super().close()


class LocalLoraCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.peer = LocalOnlyPeer(directory)
        self.addAsyncCleanup(self.peer.close)
        self.usage = ResourceUsageStore(directory / "usage.json")
        self.library = LoraLibraryService(self.peer, LoraLibraryStore(directory / "library.json"),
                                          LoraTriggerOverrideStore(directory / "triggers.json"), None, self.usage)

    async def test_local_selector_and_usage_survive_manager_transitions(self):
        row, = await self.library.inventory()
        self.assertTrue(row["available"])
        self.assertIs(row["manager_indexed"], False)
        self.assertIs(row["manager_available"], False)
        self.assertEqual((row["display_name"], row["trigger_words"]), ("Local artist", ["artist-style"]))
        self.assertEqual(row["automatic_roles"], ["anima.lora"])
        self.assertEqual(self.peer.digest_requests, 0)
        await self.usage.set_usage("loras", row["name"], [], row["fingerprint"])
        excluded = await self.library.item(row["id"])
        self.assertEqual(excluded["manual_roles"], [])
        self.assertFalse(excluded["available"])
        self.peer.manager_rows = [{"file_path": str(self.peer.file), "model_name": "Indexed artist",
                                   "base_model": "Krea 2", "civitai": {"trainedWords": ["extra"]}}]
        await self.usage.remove_usage("loras", row["name"])
        indexed = await self.library.item(row["id"], refresh=True)
        self.assertEqual(indexed["model_profile"], "anima")
        self.assertEqual((indexed["base_model"], indexed["manager_base_model"]), ("Anima", "Krea 2"))
        self.assertEqual(indexed["trigger_words"], ["extra", "artist-style"])
        self.assertIn("Krea 2", indexed["classification_reason"])
        self.assertTrue(indexed["manager_indexed"])

    async def test_loader_only_lora_can_have_a_name_scoped_role_without_forging_plugin_data(self):
        with patch.object(self.peer, "resource_inspection", AsyncMock(return_value={"supported": False})):
            result = await self.library.classifications(refresh=True)
            self.assertEqual(result["source"], "loader")
            self.assertFalse(result["manager_available"])
            self.assertTrue(result["manager_error"])
            item, = result["items"]
            self.assertEqual(item["name"], self.peer.filename)
            self.assertTrue(item["can_assign"])
            self.assertFalse(item["fingerprint"])
            await self.usage.set_usage("loras", item["name"], ["anima.lora"], "", item=item, usage_token=item["usage_token"])
            self.usage.reload()
            current, = (await self.library.classifications(refresh=True))["items"]
            self.assertEqual(current["model_profile"], "anima")
            self.assertEqual(current["classification_source"], "manual")
            self.assertFalse(current["sha256"])
            self.assertFalse(current["file_path"])
            self.assertEqual(self.peer.digest_requests, 0)

    async def test_legacy_binding_verifies_actual_bytes_after_manager_is_removed(self):
        filename = self.peer.filename
        digest = hashlib.sha256(self.peer.file.read_bytes()).hexdigest()
        applied = [{"filename": filename, "sha256": digest}]
        settings = {"loras": [{"filename": filename, "enabled": True}]}
        current = await self.library.available_bindings(applied)
        validate_frozen_resources(settings, {"applied": applied}, current)
        self.assertEqual(self.peer.digest_requests, 1)
        await self.library.available_bindings(applied)
        self.assertEqual(self.peer.digest_requests, 1)
        data = self.peer.file.read_bytes()
        self.peer.file.write_bytes(data[:-1] + b"x")
        current = await self.library.available_bindings(applied)
        with self.assertRaisesRegex(WorkflowError, "已变化"):
            validate_frozen_resources(settings, {"applied": applied}, current)

    async def test_stale_manager_row_does_not_hide_the_local_file_or_supply_words(self):
        self.peer.manager_rows = [{"file_path": str(self.peer.file), "file_size": self.peer.file.stat().st_size + 42,
                                   "model_name": "Old artist", "base_model": "Krea 2",
                                   "civitai": {"trainedWords": ["stale"]}}]
        row, = await self.library.inventory()
        self.assertEqual((row["display_name"], row["base_model"], row["trigger_words"]),
                         ("Local artist", "Anima", ["artist-style"]))
        self.assertFalse(row["manager_indexed"])
        self.assertIn("已忽略旧资料", " ".join(row["evidence"]))
