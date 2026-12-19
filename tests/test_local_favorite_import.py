"""Personal membership is kept independently of the remote plugin."""
import json
from unittest.mock import AsyncMock

from test_catalog_identity import CatalogCase
from test_server import _write_fake_tools


class LocalFavoriteTests(CatalogCase):
    async def test_no_legacy_endpoint_or_remote_reads_during_local_use(self):
        await self.start()
        url = "/api/favorites/pose"
        self.comfy.favorites = AsyncMock(side_effect=AssertionError("unexpected plugin read"))
        self.comfy.save_favorites = AsyncMock(side_effect=AssertionError("unexpected plugin write"))
        for action in ("preview", "apply"):
            response = await self.client.post(url + "/legacy-import", json={"action": action})
            self.assertEqual(response.status, 404)
        self.assertEqual((await self.request("GET", url))["items"], [])
        await self.request("PUT", url + "/item", json={
            "id": "pose:stand", "favorite": True, "nickname": "直立", "groupIds": ["default"]})
        self.comfy.favorites.assert_not_awaited()
        self.comfy.save_favorites.assert_not_awaited()
        await self.stop()
        await self.start()
        saved = (await self.request("GET", url))["items"]
        self.assertEqual([(item["nickname"], item["groupIds"]) for item in saved], [("直立", ["default"])])
        await self.request("PUT", url + "/item", json={"id": "pose:stand", "favorite": False})
        self.assertEqual((await self.request("GET", url))["items"], [])
        await self.stop()
        await self.start(_write_fake_tools(self.root / "replacement"))
        pools = await self.get_pool("pose")
        kept = [item for item in pools if item.get("retained")]
        self.assertEqual([(x["id"], x["prompt"]) for x in kept], [("pose:stand", "standing")])
        self.assertNotIn("pose:sit", {x["id"] for x in pools})
        await self.stop()
        await self.start()
        current = [x for x in await self.get_pool("pose") if x["id"] == "pose:stand"]
        self.assertEqual(len(current), 1)
        self.assertFalse(current[0]["retained"])

    async def test_only_adapted_plugin_entry_follows_switch_and_original_source_updates(self):
        await self.start()
        old = (await self.get_pool("clothing"))[0]
        await self.request("PUT", "/api/catalog/natural-text", json={
            "id": old["id"], "entry_revision": old["entry_revision"], "natural_text": "A coat."})
        await self.stop()
        rows = [{"id": "coat", "name": "Coat", "tags": "blue coat"}]
        (self.tools / "js/clothing_data.js").write_text("const data = " + json.dumps(rows) + ";")
        await self.start()
        self.assertEqual((await self.get_pool("clothing"))[0]["prompt"], "blue coat")
        await self.stop()
        await self.start(_write_fake_tools(self.root / "other"))
        entries = await self.get_pool("clothing")
        self.assertEqual(len(entries), 2)
        kept = next(x for x in entries if x["retained"])
        self.assertEqual((kept["prompt"], kept["natural_text"]), ("blue coat", "A coat."))
        self.assertFalse(next(x for x in entries if not x["retained"])["natural_text"])
