import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_server as fixture


class PromptEditorApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.ServerTests.asyncSetUp
    asyncTearDown = fixture.ServerTests.asyncTearDown

    async def test_settings_refresh_and_feature_isolation(self):
        base = "/api/prompt-editor"
        initial = await (await self.client.get(base + "/settings")).json()
        self.assertEqual(initial["settings"]["max_results"], 5)
        self.assertEqual(initial["settings"]["models"], {"anima": True, "moss_image": True, "krea2": False})
        self.assertGreater(initial["dictionary"]["entry_count"], 0)
        search = base + "/search"
        disabled = await (await self.client.get(search, params={"q": "blue", "profile": "krea2"})).json()
        self.assertEqual(disabled["results"], [])
        folder = Path(self.temp.name) / "data/prompt-editor"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / "settings.json"
        file.write_text(json.dumps({"show_chinese": False, "models": {"krea2": True}, "max_results": 2}), encoding="utf-8-sig")
        updated = await (await self.client.get(search, params={"q": "蓝", "profile": "krea2"})).json()
        self.assertNotEqual(updated["revision"], initial["revision"])
        self.assertEqual(len(updated["results"]), 2)
        self.assertTrue(all(not row["zh"] for row in updated["results"]))
        accepted = await self.client.post(base + "/accept", json={"name": "blue_eyes", "negative": True})
        self.assertTrue((await accepted.json())["recorded"])
        file.write_text('{"enabled":false}', encoding="utf-8")
        self.assertEqual((await (await self.client.get(search, params={"q": "blue"})).json())["results"], [])
        self.assertFalse((await (await self.client.post(base + "/accept", json={"name": "blue_eyes"})).json())["recorded"])
        self.assertEqual(self.comfy.submissions, [])

    async def test_dictionary_entries_are_not_hidden_locally(self):
        base = "/api/prompt-editor"
        results = (await (await self.client.get(base + "/search", params={"q": "guro"})).json())["results"]
        self.assertTrue(any(row["name"] == "guro" for row in results))
        accepted = await self.client.post(base + "/accept", json={"name": "guro"})
        self.assertTrue((await accepted.json())["recorded"])

    async def test_rejects_invalid_queries_and_corrupt_settings(self):
        base = "/api/prompt-editor"
        for query in ({"q": "x" * 257}, {"q": "x", "artist": "bad"}, {"profile": "unknown"}):
            self.assertEqual((await self.client.get(base + "/search", params=query)).status, 400)
        self.assertEqual((await self.client.post(base + "/accept", json={"name": "sky", "negative": 1})).status, 400)
        directory = Path(self.temp.name) / "data/prompt-editor"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "settings.json").write_text('{"max_results":0}', encoding="utf-8")
        self.assertEqual((await self.client.get(base + "/settings")).status, 503)
        (directory / ".reset-pending").touch()
        defaults = await (await self.client.get(base + "/settings")).json()
        self.assertEqual(defaults["settings"]["max_results"], 5)

    async def test_missing_dictionary_is_confined_to_completion(self):
        with patch("anima_webui.prompt_editor.ASSETS", Path(self.temp.name) / "missing-assets"):
            self.assertEqual((await self.client.get("/api/prompt-editor/settings")).status, 503)
            self.assertEqual((await self.client.get("/api/config")).status, 200)
            self.assertEqual((await self.client.get("/")).status, 200)
