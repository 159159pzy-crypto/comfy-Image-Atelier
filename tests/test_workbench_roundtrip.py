"""Keep one accepted job, artwork and original binding across an environment change."""
import asyncio
import uuid

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.server import ARTWORK_PREVIEWS_KEY, HISTORY_KEY, MANAGER_KEY, create_app
from test_catalog_identity import CatalogCase
from test_entry_covers import EntryCoverCase
from test_history_protection import HistoryComfy, HistoryFixture
from tests.test_data_pair import _switch


class WorkbenchRoundtrip(HistoryFixture):
    request = CatalogCase.request
    create = CatalogCase.create
    get_pool = CatalogCase.get_pool
    covers = EntryCoverCase.covers
    replace_cover = EntryCoverCase.replace
    check_file = EntryCoverCase.check_file

    async def start(self, peer="studio-A"):
        self.data.mkdir(exist_ok=True)
        self.active = _switch(self.data)
        self.comfy = HistoryComfy()
        self.comfy.environment_id = peer
        if not hasattr(self, "prompts"):
            self.prompts = {}
        self.comfy.submissions = self.prompts.setdefault(peer, [])
        self.client = None
        app = create_app(data_dir=self.data, comfy=self.comfy, anima_tools_dir=self.tools,
                         shutdown_token="local-owner", witness_root=self.root / "state")
        self.manager = app[MANAGER_KEY]
        self.history = app[HISTORY_KEY]
        self.previews = app[ARTWORK_PREVIEWS_KEY]
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.assertEqual(self.history.path.parent, self.active)

    async def test_frozen_batch_survives_a_cover_change_switch_reopen_and_history_actions(self):
        room = await self.create("study", "ceramic teapot")
        settings = {"count": 3, "random_pose": True, "random_background": True,
                    "pools": {"pose": {"mode": "all"}, "background": {"mode": "include", "ids": [room["id"]]}},
                    "input_revision": {"entries": {room["id"]: room["entry_revision"]}},
                    "negative_prompt": "blur", "seeds": {"sample_seed": 123, "prompt_seed": 456}}
        health = await self.request("GET", "/api/launcher-health")
        self.comfy.release.clear()
        batch = await self.submit("teapots", **settings)
        await asyncio.wait_for(self.comfy.entered.wait(), 10)
        cover = await self.replace_cover(room, color="blue")
        original_cover = await self.check_file(cover)
        revised = next(entry for entry in await self.get_pool() if entry["id"] == room["id"])
        await self.request("PUT", "/api/custom-prompts/" + room["id"], json={
            "section": "background", "title": "study", "prompt": "brass clock",
            "entry_revision": revised["entry_revision"]})
        switch = dict(token="local-owner", action="wait", instance_id=health["instance_id"], switch_id=uuid.uuid4().hex)
        waiting = await self.request("POST", "/api/launcher-switch", json=switch)
        self.assertEqual(waiting["status"], "waiting")
        self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual((await self.request("POST", "/api/launcher-switch", json=switch))["status"], "ready")
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.close()

        await self.start("studio-B")
        self.assertEqual(await self.check_file(cover), original_cover)
        paused, = self.manager.recovery
        path = f"/api/batches/{batch['id']}/resume"
        self.assertFalse(paused["can_resume"])
        await self.request("POST", path, 503, json={"revision": paused["revision"]})
        self.assertFalse(self.comfy.submissions)
        await self.close()

        await self.start()
        paused, = self.manager.recovery
        self.assertEqual((paused["id"], paused["completed"], paused["can_resume"]), (batch["id"], 1, True))
        self.assertEqual(len(self.comfy.submissions), 1)
        recalled = await self.submit("teapots", **settings)
        self.assertTrue(recalled["recalled"])
        self.assertEqual(recalled["id"], batch["id"])
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.request("POST", path, 201, json={"revision": paused["revision"]})
        self.assertEqual((await self.manager.wait())["completed"], 3)
        await self.previews.idle()
        works = (await self.history.list_images())["items"]
        self.assertEqual(sorted(row["sequence"] for row in works), [1, 1, 2, 2, 3, 3])
        self.assertEqual(len(self.comfy.submissions), 3)
        for row in works:
            self.assertIn("ceramic teapot", row["positive_prompt"])
            self.assertNotIn("brass clock", row["positive_prompt"])
            self.assertEqual(row["model_load"]["status"], "verified")
            graph = self.comfy.submissions[row["sequence"] - 1]["prompt"]
            self.assertIn(row["positive_prompt"], [node["inputs"].get("text") for node in graph.values()])

        # Use a work produced *after* resuming, not the one from the first process.
        self.item = next(row for row in works if row["sequence"] == 3)
        self.base, self.ref = f"/api/history/{self.item['id']}", self.item["artwork_ref"]
        actions = await self.options()
        for mode, options in (("replay", {}), ("prompt_variant", {"count": 1}),
                              ("content_redraw", {"count": 1, "sections": ["pose"]}),
                              ("settings_reroll", {"count": 1})):
            self.assertTrue(actions[mode]["available"], actions[mode])
            response = await self.action(mode, request_id="history-" + mode, **options)
            self.assertEqual(response.status, 201, await response.text())
            self.assertEqual((await self.manager.wait())["status"], "completed")
            latest = (await self.history.list_images())["items"][0]
            self.assertEqual(latest["model_load"]["sha256"], self.item["model_load"]["sha256"])
            self.assertEqual(latest["negative_prompt"], "blur")
            if mode == "settings_reroll":
                self.assertIn("brass clock", latest["positive_prompt"])
                self.assertNotIn("ceramic teapot", latest["positive_prompt"])
            else:
                self.assertIn("ceramic teapot", latest["positive_prompt"])
                if mode == "content_redraw":
                    self.assertNotEqual(latest["resolved_selection"]["pose"], self.item["resolved_selection"]["pose"])
                else:
                    self.assertEqual(latest["positive_prompt"], self.item["positive_prompt"])
                    self.assertEqual(latest["prompt_seed"], self.item["prompt_seed"])
                    self.assertEqual(latest["sample_seed"] == self.item["sample_seed"], mode == "replay")
        self.assertEqual(await self.history.get_image(self.item["id"]), self.item)
        self.assertEqual(await self.check_file(cover), original_cover)
        self.assertEqual([len(self.prompts[p]) for p in ("studio-A", "studio-B")], [7, 0])
