import json
import tempfile
import unittest
from pathlib import Path

from anima_webui.catalog import CatalogError
from anima_webui.custom_prompts import CUSTOM_DATA_VERSION, CustomPromptStore
from anima_webui.persistence import StorageReadOnlyError


class FakeCatalog:
    def __init__(self):
        self.items = []

    def set_custom_items(self, items):
        self.items = list(items)


class CustomGroupDeleteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.catalog = FakeCatalog()
        self.store = CustomPromptStore(Path(self.temp.name) / "custom.json", self.catalog)

    def tearDown(self):
        self.temp.cleanup()

    async def test_parent_counts_distinguish_siblings_from_cross_folder_memberships(self):
        groups = [
            {"id": "a", "name": "A", "parentId": "pack"},
            {"id": "b", "name": "B", "parentId": "pack"},
            {"id": "pack", "name": "Imported", "kind": "import"},
            {"id": "legacy", "name": "Legacy", "kind": "legacy"},
            {"id": "c", "name": "C", "parentId": "legacy"},
            {"id": "root", "name": "Root"},
            {"id": "empty", "name": "Empty", "kind": "import"},
        ]
        memberships = [["a"], ["a", "b"], ["b", "c"], ["a", "b", "root"], []]
        items = [
            {"id": f"custom:x{i}", "section": "pose", "title": f"Pose {i}", "prompt": "standing", "groupIds": ids}
            for i, ids in enumerate(memberships)
        ]
        items.append({"id": "custom:y", "section": "background", "title": "Park", "prompt": "park", "groupIds": ["a"]})
        self.store.path.write_text(json.dumps({
            "version": CUSTOM_DATA_VERSION, "groups": {"pose": groups, "background": [{"id": "a", "name": "Other"}]},
            "items": items,
        }), encoding="utf-8")
        self.store.reload()
        fields = ("id", "count", "directCount", "exclusiveCount", "childCount")
        self.assertEqual([tuple(group[key] for key in fields) for group in self.store.list_groups("pose")["groups"]], [
            ("a", 3, 3, 1, 0), ("b", 3, 3, 0, 0), ("pack", 4, 0, 2, 2),
            ("legacy", 1, 0, 0, 1), ("c", 1, 1, 0, 0), ("root", 1, 1, 0, 0), ("empty", 0, 0, 0, 0),
        ])
        result = await self.store.delete_group("pose", "pack", delete_mode="exclusive")
        self.assertEqual(result["deletedItemIds"], ["custom:x0", "custom:x1"])
        remaining = {group["id"]: group["exclusiveCount"] for group in result["groups"]}
        self.assertEqual(remaining, {"legacy": 1, "c": 1, "root": 1, "empty": 0})

    async def test_delete_group_can_remove_exclusive_items_and_detach_shared_items(self):
        first = (await self.store.create_group("pose", {"name": "First"}))["group"]
        second = (await self.store.create_group("pose", {"name": "Second"}))["group"]
        exclusive = await self.store.create(
            {"section": "pose", "title": "Exclusive", "prompt": "exclusive", "groupIds": [first["id"]]}
        )
        shared = await self.store.create(
            {
                "section": "pose",
                "title": "Shared",
                "prompt": "shared",
                "groupIds": [first["id"], second["id"]],
            }
        )
        counts = {group["id"]: group for group in self.store.list_groups("pose")["groups"]}
        self.assertEqual(counts[first["id"]]["exclusiveCount"], 1)
        self.assertEqual(counts[second["id"]]["exclusiveCount"], 0)

        payload = await self.store.delete_group("pose", first["id"], delete_items=True)
        self.assertEqual(payload["deletedItemIds"], [exclusive["id"]])
        self.assertEqual(payload["deletedItemCount"], 1)
        self.assertEqual(payload["detachedItemCount"], 1)
        remaining = {item["id"]: item for item in self.store.list("pose")}
        self.assertNotIn(exclusive["id"], remaining)
        self.assertEqual(remaining[shared["id"]]["groupIds"], [second["id"]])
        self.assertEqual({item["id"] for item in self.catalog.items}, {shared["id"]})

    def test_corrupt_file_is_preserved_and_read_only_across_restart(self):
        # Empty fallback data must never be treated as a trustworthy source for
        # deleting favorites, including after another process restart.
        path = Path(self.temp.name) / "custom.json"
        original = b'{"items": [{"section": "pose"}]}'
        path.write_bytes(original)
        for _ in range(2):
            store = CustomPromptStore(path, FakeCatalog())
            self.assertEqual(store.items, [])
            self.assertEqual(len(store.load_warnings), 1)
            self.assertFalse(store.load_trusted)
            self.assertEqual(store.load_state, "invalid")
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(StorageReadOnlyError):
                store.ensure_writable()
        backups = list(path.parent.glob(f"custom.json.v{CUSTOM_DATA_VERSION}*.bak"))
        self.assertEqual(len(backups), 2)
        self.assertTrue(all(backup.read_bytes() == original for backup in backups))

    async def test_default_delete_keeps_items_and_only_detaches_membership(self):
        group = (await self.store.create_group("expression", {"name": "Mood"}))["group"]
        item = await self.store.create(
            {"section": "expression", "title": "Calm", "prompt": "calm", "groupIds": [group["id"]]}
        )
        payload = await self.store.delete_group("expression", group["id"])
        self.assertEqual(payload["deletedItemIds"], [])
        self.assertEqual(payload["detachedItemCount"], 1)
        self.assertEqual(self.store.list("expression")[0]["id"], item["id"])
        self.assertEqual(self.store.list("expression")[0]["groupIds"], [])

    async def test_delete_all_removes_exclusive_and_shared_items(self):
        first = (await self.store.create_group("pose", {"name": "First"}))["group"]
        second = (await self.store.create_group("pose", {"name": "Second"}))["group"]
        exclusive = await self.store.create(
            {"section": "pose", "title": "Exclusive", "prompt": "exclusive", "groupIds": [first["id"]]}
        )
        shared = await self.store.create(
            {
                "section": "pose",
                "title": "Shared",
                "prompt": "shared",
                "groupIds": [first["id"], second["id"]],
            }
        )

        payload = await self.store.delete_group("pose", first["id"], delete_mode="all")

        self.assertEqual(payload["deleteMode"], "all")
        self.assertEqual(set(payload["deletedItemIds"]), {exclusive["id"], shared["id"]})
        self.assertEqual(payload["deletedItemCount"], 2)
        self.assertEqual(payload["detachedItemCount"], 0)
        self.assertEqual(self.store.list("pose"), [])
        self.assertEqual(self.catalog.items, [])

    async def test_delete_all_on_empty_group_and_invalid_mode(self):
        empty = (await self.store.create_group("background", {"name": "Empty"}))["group"]
        payload = await self.store.delete_group("background", empty["id"], delete_mode="all")
        self.assertEqual(payload["deletedGroupCount"], 1)
        self.assertEqual(payload["deletedItemCount"], 0)
        self.assertEqual(payload["deleteMode"], "all")

        other = (await self.store.create_group("background", {"name": "Other"}))["group"]
        with self.assertRaisesRegex(CatalogError, "deleteMode"):
            await self.store.delete_group("background", other["id"], delete_mode="invalid")


if __name__ == "__main__":
    unittest.main()
