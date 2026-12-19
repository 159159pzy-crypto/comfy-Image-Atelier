"""Only a reviewed compatible auxiliary change can be accepted for a new random draw."""
import asyncio
import json
from dataclasses import replace
from unittest.mock import patch

from anima_webui.batch_requests import BatchRequest
from anima_webui.entry_identity import digest
from history_peer import archived_image
from test_history_protection import HistoryFixture, MODEL, VAE
from tests.test_data_pair import _switch


class HistoryRedrawTests(HistoryFixture):
    async def random_work(self):
        await self.submit("source", random_pose=True, random_background=True, pools={
            "pose": {"mode": "all"}, "background": {"mode": "all"}})
        self.assertEqual((await self.manager.wait())["status"], "completed")
        await self.previews.idle()
        self.item, self.other = (await self.history.list_images())["items"]
        self.base = f"/api/history/{self.item['id']}"
        self.ref = self.item["artwork_ref"]

    async def challenge(self):
        modes = await self.options()
        for mode in ("replay", "prompt_variant", "content_redraw"):
            self.assertFalse(modes[mode]["available"], modes[mode])
            self.assertNotIn("confirmation", modes[mode])
            self.assertIn("historical_resource_changed", {i["type"] for i in modes[mode]["resourceIssues"]})
        reroll = modes["settings_reroll"]
        self.assertTrue(reroll["available"], reroll)
        self.assertTrue(reroll["resourceChanged"])
        challenge = reroll["confirmation"]
        self.assertRegex(challenge["token"], "^[a-f0-9]{64}$")
        self.assertEqual(challenge["changes"], reroll["replacements"])
        return challenge

    async def test_lost_reroll_reply_survives_switch_then_restart_of_a_paired_library(self):
        await self.random_work()
        await self.close()
        current = _switch(self.data)
        await self.start()
        self.assertEqual(self.history.path.parent, current)
        self.comfy.vae = (VAE, "v2:" + "6" * 64)
        original = await self.challenge()
        status = await (await self.client.get("/api/batches/current")).json()
        owner = {"X-Atelier-Workbench": f"{status['instance_id']}.{status['switch_epoch']}"}
        path = self.base + "/regenerate"
        body = {"mode": "settings_reroll", "artwork": self.ref, "count": 1,
                "request_id": "lost-confirmed", "resource_confirmation": original["token"]}
        first = await self.client.post(path, headers=owner, json=body)
        self.assertEqual(first.status, 201, await first.text())
        batch_id = (await first.json())["id"]
        self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertEqual(len(self.comfy.submissions), 1)
        for action in ("wait", "cancel"):
            await self.manager.switch.act("a" * 32, action, lambda: False)
        changed = await self.challenge()
        self.assertEqual(original["changes"], changed["changes"])
        self.assertNotEqual(original["token"], changed["token"])
        retry = {**body, "resource_confirmation": changed["token"]}

        async def recalled():
            reply = await self.client.post(path, headers=owner, json=retry)
            self.assertEqual(reply.status, 201, await reply.text())
            received = await reply.json()
            self.assertTrue(received["recalled"])
            self.assertEqual((received["id"], received["status"]), (batch_id, "completed"))

        await recalled()
        for fields in ({"mode": "prompt_variant"}, {"count": 2}, {"artwork": self.other["artwork_ref"]},
                       {"sections": ["pose"]}, {"input_revision": {"motifs": {"item": "1" * 64}}}):
            response = await self.client.post(path, json={**retry, **fields})
            self.assertEqual(response.status, 409, await response.text())
            self.assertIn("另一份内容", (await response.json())["error"])
        invalid = await self.client.post(path, json={**body, "request_id": "new-intent"})
        self.assertEqual(invalid.status, 400, await invalid.text())
        self.assertEqual(len(self.comfy.submissions), 1)
        await self.previews.idle()
        await self.close()
        await self.start()
        self.assertEqual(self.history.path.parent, current)
        await recalled()
        self.assertFalse(self.comfy.submissions)
        self.assertEqual(len(self.records()), 2)

    async def test_earlier_receipt_including_confirmation_only_matches_exact_original(self):
        await self.random_work()
        self.comfy.vae = (VAE, "v2:" + "6" * 64)
        token = (await self.challenge())["token"]
        args = dict(count=1, request_id="earlier-receipt", resource_confirmation=token)
        take = BatchRequest.take

        def original_digest(body, origin):
            original = {k: v for k, v in body.items() if k != "request_id"}
            return replace(take(body, origin), content_digest=digest([origin, original]))

        with patch.object(BatchRequest, "take", side_effect=original_digest):
            first = await self.action("settings_reroll", **args)
        self.assertEqual(first.status, 201, await first.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        response = await self.action("settings_reroll", **args)
        self.assertTrue((await response.json())["recalled"])
        args["resource_confirmation"] = "b" * 64
        incompatible = await self.action("settings_reroll", **args)
        self.assertEqual(incompatible.status, 409)
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_same_name_change_is_visible_and_unconfirmed_clients_can_only_read(self):
        await self.random_work()
        previous = self.comfy.vae
        self.comfy.vae = (VAE, "v2:" + "6" * 64)
        challenge = await self.challenge()
        change, = challenge["changes"]
        self.assertEqual((change["field"], change["from"], change["to"]), ("vae_name", VAE, VAE))
        self.assertEqual(change["from_fingerprint"], previous[1])
        self.assertEqual(change["to_fingerprint"], self.comfy.vae[1])
        legacy = await self.client.get(self.base + "/regeneration-options")
        self.assertEqual(legacy.status, 200)
        self.assertEqual((await legacy.json())["modes"]["settings_reroll"]["confirmation"], challenge)
        for confirmation in ({}, {"resource_confirmation": True}, {"resource_confirmation": "a" * 64}):
            response = await self.action("settings_reroll", count=1, **confirmation)
            self.assertEqual(response.status, 400, await response.text())
            self.assertIn("刷新", (await response.json())["error"])
        self.assertEqual((len(self.records()), len(self.comfy.submissions)), (1, 1))

        approved = dict(count=1, request_id="same-name", resource_confirmation=challenge["token"])
        reply = await self.action("settings_reroll", **approved)
        self.assertEqual(reply.status, 201, await reply.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        new = (await self.history.list_images())["items"][0]
        self.assertEqual(new["model_load"]["status"], "verified")
        self.assertEqual(new["model_load"]["sha256"], self.item["model_load"]["sha256"])
        self.assertEqual(new["bound_resources"]["resource_resolution"]["replacements"], [change])
        self.assertNotIn(challenge["token"], json.dumps([new, self.comfy.submissions[-1], self.records()], default=str))
        self.assertEqual(await self.history.get_image(self.item["id"]), self.item)
        self.comfy.vae = (VAE, "v2:" + "5" * 64)
        recalled = await self.action("settings_reroll", **approved)
        self.assertEqual((await recalled.json())["id"], (await reply.json())["id"])
        self.assertTrue((await recalled.json())["recalled"])
        self.assertEqual(len(self.comfy.submissions), 2)

    async def test_an_approval_never_transfers_to_another_work_action_switch_or_file(self):
        await self.random_work()
        self.comfy.vae = ("replacement.safetensors", "v2:" + "6" * 64)
        token = (await self.challenge())["token"]
        for mode in ("replay", "prompt_variant", "content_redraw"):
            args = {"sections": ["pose"]} if mode == "content_redraw" else {}
            response = await self.action(mode, resource_confirmation=token, **args)
            self.assertEqual(response.status, 400, await response.text())
        other = await self.client.post(f"/api/history/{self.other['id']}/regenerate", json={
            "mode": "settings_reroll", "artwork": self.other["artwork_ref"], "count": 1, "resource_confirmation": token})
        self.assertEqual(other.status, 400, await other.text())
        self.manager.switch.epoch += 1
        rejected = await self.action("settings_reroll", count=1, resource_confirmation=token)
        self.assertEqual(rejected.status, 400, await rejected.text())
        token = (await self.challenge())["token"]
        self.comfy.vae = (self.comfy.vae[0], "v2:" + "8" * 64)
        rejected = await self.action("settings_reroll", count=1, resource_confirmation=token)
        self.assertEqual(rejected.status, 400, await rejected.text())
        self.assertIn("刷新", (await rejected.json())["error"])
        current = (await self.challenge())["token"]
        self.assertNotEqual(current, token)
        self.comfy.files[MODEL] = ("v2:" + "3" * 64, "c" * 64)
        blocked = (await self.options())["settings_reroll"]
        self.assertFalse(blocked["available"])
        self.assertNotIn("confirmation", blocked)
        response = await self.action("settings_reroll", count=1, resource_confirmation=current)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIn("换件", (await response.json())["error"])
        self.assertEqual((len(self.records()), len(self.comfy.submissions)), (1, 1))

    async def test_the_approved_replacement_is_the_one_submitted_and_recorded(self):
        await self.random_work()
        self.comfy.vae = ("next.safetensors", "v2:" + "6" * 64)
        challenge = await self.challenge()
        change, = challenge["changes"]
        self.assertEqual((change["from"], change["to"]), (VAE, "next.safetensors"))
        reply = await self.action("settings_reroll", count=1, resource_confirmation=challenge["token"])
        self.assertEqual(reply.status, 201, await reply.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        payload = self.comfy.submissions[-1]
        choices = [node["inputs"]["vae_name"] for node in payload["prompt"].values() if node["class_type"] == "VAELoader"]
        self.assertIn("next.safetensors", choices)
        new = (await self.history.list_images())["items"][0]
        self.assertEqual(new["settings"]["vae_name"], "next.safetensors")
        self.assertEqual(new["bound_resources"]["resource_resolution"]["replacements"], [change])
        self.assertEqual(new["model_load"]["status"], "verified")

    async def test_a_queued_approval_is_not_authority_for_a_later_replacement(self):
        await self.random_work()
        self.comfy.vae = ("next.safetensors", "v2:" + "6" * 64)
        token = (await self.challenge())["token"]
        self.comfy.entered.clear()
        self.comfy.release.clear()
        await self.submit("hold")
        await asyncio.wait_for(self.comfy.entered.wait(), 5)
        try:
            accepted = await self.action("settings_reroll", count=1, resource_confirmation=token)
            self.assertEqual(accepted.status, 201, await accepted.text())
            self.comfy.vae = ("next.safetensors", "v2:" + "3" * 64)
        finally:
            self.comfy.release.set()
        await self.manager.wait()
        self.assertEqual(len(self.comfy.submissions), 2)
        self.assertEqual((await self.history.get_batch((await accepted.json())["id"]))["status"], "error")

    async def test_new_entries_join_only_open_selections_and_never_rewrite_the_old_work(self):
        async def source(name, pool):
            await self.submit(name, random_pose=True, pools={"pose": pool}, extra_prompt="airplane",
                              negative_prompt="overcast", seeds={"prompt_seed": 0, "sample_seed": 0})
            self.assertEqual((await self.manager.wait())["status"], "completed")
            await self.previews.idle()
            item = (await self.history.list_images())["items"][0]
            self.assertEqual(item["resolved_selection"]["pose"][0]["id"], "pose:stand")
            return item

        open_set = await source("excluding", {"mode": "all", "excluded_ids": ["pose:sit"]})
        selected = await source("explicit", {"mode": "include", "ids": ["pose:stand"]})
        self.manager.catalog.set_custom_items([{"id": "custom:wave", "section": "pose",
                                                "title": "Waving", "prompt": "waving"}])
        for item, expected in ((open_set, {"pose:stand", "custom:wave"}), (selected, {"pose:stand"})):
            with self.subTest(pool=item["settings"]["pools"]["pose"]):
                self.base = f"/api/history/{item['id']}"
                self.ref = item["artwork_ref"]
                options = await self.options()
                self.assertTrue(options["settings_reroll"]["available"])
                self.assertNotIn("confirmation", options["settings_reroll"])
                reply = await self.action("settings_reroll", count=3)
                self.assertEqual(reply.status, 201, await reply.text())
                batch = await reply.json()
                self.assertEqual((await self.manager.wait())["status"], "completed")
                saved = [i for i in (await self.history.list_images(limit=30))["items"] if i["batch_id"] == batch["id"]]
                self.assertEqual(len(saved), 6)
                self.assertEqual({i["resolved_selection"]["pose"][0]["id"] for i in saved}, expected)
                self.assertTrue(all("airplane" in i["positive_prompt"] and i["negative_prompt"] == "overcast" for i in saved))
                self.assertEqual(len({i["sample_seed"] for i in saved}), 3)
                self.assertEqual(len({i["prompt_seed"] for i in saved}), 3)
                self.assertEqual(await self.history.get_image(item["id"]), item)

    async def test_missing_only_candidate_hides_reroll_without_disabling_replay(self):
        self.manager.catalog.set_custom_items([{"id": "custom:wave", "section": "pose",
                                                "title": "Waving", "prompt": "waving"}])
        await self.submit("one", random_pose=True, pools={"pose": {"mode": "include", "ids": ["custom:wave"]}})
        self.assertEqual((await self.manager.wait())["status"], "completed")
        item = (await self.history.list_images())["items"][0]
        self.manager.catalog.set_custom_items([])
        self.base = f"/api/history/{item['id']}"
        self.ref = item["artwork_ref"]
        options = await self.options()
        self.assertFalse(options["settings_reroll"]["available"])
        self.assertIn("随机池为空", "".join(options["settings_reroll"]["reasons"]))
        self.assertFalse(options["content_redraw"]["available"])
        self.assertTrue(options["replay"]["available"])
        self.assertTrue(options["prompt_variant"]["available"])
        declined = await self.action("settings_reroll", count=1)
        self.assertEqual(declined.status, 400, await declined.text())
        self.assertEqual(len(self.records()), 1)
        reply = await self.action()
        self.assertEqual(reply.status, 201, await reply.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        replay = (await self.history.list_images())["items"][0]
        self.assertEqual(replay["positive_prompt"], item["positive_prompt"])

    async def anchor(self, **fields):
        pools = {"pose": {"mode": "include", "ids": ["pose:stand", "pose:sit"]}}
        if fields.get("random_background"):
            pools["background"] = {"mode": "include", "ids": ["custom:stencil"]}
        await self.submit("anchor", random_pose=True, pools=pools, **fields)
        self.assertEqual((await self.manager.wait())["status"], "completed")
        await self.previews.idle()
        self.item = (await self.history.list_images())["items"][0]
        self.base, self.ref = f"/api/history/{self.item['id']}", self.item["artwork_ref"]

    async def check_duplicate(self, source):
        duplicate = "beacon, standing, sitting, tail"
        if source == "background":
            self.manager.catalog.set_custom_items([{"id": "custom:stencil", "section": "background", "title": "grid",
                                                    "prompt": duplicate}])
            await self.anchor(random_background=True)
        else:
            await self.anchor(extra_prompt=duplicate)
        previous = self.item["resolved_selection"]["pose"][0]["prompt"]
        self.assertTrue(any(row["source"] == source and not row["emitted"] and row["text"] == previous
                            for row in self.item["prompt_assembly"]["fragments"]))
        response = await self.action("content_redraw", sections=["pose"], count=1)
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        new = (await self.history.list_images())["items"][0]
        self.assertNotEqual(previous, new["resolved_selection"]["pose"][0]["prompt"])
        if source == "background":
            self.assertEqual(new["resolved_selection"]["background"], self.item["resolved_selection"]["background"])
        self.assertIn(duplicate, new["positive_prompt"])
        for word in ("standing", "sitting"):
            self.assertEqual(new["positive_prompt"].count(word), 1)

    async def test_redraw_keeps_deduplicated_extra_text(self):
        await self.check_duplicate("extra")

    async def test_redraw_keeps_deduplicated_unselected_dimension(self):
        await self.check_duplicate("background")

    async def test_first_auxiliary_substitution_at_admission_needs_its_own_review(self):
        inventory, inspect = self.comfy.resource_inventory, self.comfy.resource_inspection
        advertised = False

        async def legacy_inventory():
            result = await inventory()
            if not advertised:
                result.pop("vaes")
            return result

        async def legacy_inspection(**kwargs):
            result = await inspect(**kwargs)
            if not advertised:
                result["items"] = [entry for entry in result["items"] if entry["kind"] != "vaes"]
            return result

        self.comfy.resource_inventory = legacy_inventory
        self.comfy.resource_inspection = legacy_inspection
        await self.anchor()
        self.assertFalse(any(x["kind"] == "vaes" for x in self.item["bound_resources"]["resource_resolution"]["resources"]))
        self.assertNotIn("confirmation", (await self.options())["settings_reroll"])
        resolver = self.manager.resource_resolver

        async def changed_inventory(settings, *args, **kwargs):
            nonlocal advertised
            if kwargs.get("prepare_model") is False:
                self.comfy.vae = ("different.safetensors", "v2:" + "a" * 64)
                advertised = True
            return await resolver(settings, *args, **kwargs)

        self.manager.resource_resolver = changed_inventory
        refused = await self.action("settings_reroll", count=1)
        self.assertEqual(refused.status, 400, await refused.text())
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(len(self.comfy.submissions), 1)

    async def with_verified_vae(self, *, fingerprint=True):
        self.vae_digest = "a" * 64
        inspect = self.comfy.resource_inspection

        async def with_digest(**kwargs):
            result = await inspect(**kwargs)
            for row in result["items"]:
                if row["kind"] == "vaes":
                    row["sha256"] = self.vae_digest
                    if not fingerprint:
                        row.pop("fingerprint")
            return result

        self.comfy.resource_inspection = with_digest
        await self.anchor()
        resources = self.item["bound_resources"]["resource_resolution"]["resources"]
        self.assertEqual(next(x["verified_sha256"] for x in resources if x["kind"] == "vaes"), self.vae_digest)

    async def expect_digest_change(self, *, fingerprint):
        await self.with_verified_vae(fingerprint=fingerprint)
        self.vae_digest = "c" * 64
        challenge = await self.challenge()
        self.assertEqual(challenge["changes"][0]["to_fingerprint"], "sha256:" + self.vae_digest)
        self.assertEqual((await self.action("replay")).status, 400)
        self.assertEqual(len(self.records()), 1)

    async def test_changed_digest_overrides_an_identical_file_fingerprint(self):
        await self.expect_digest_change(fingerprint=True)

    async def test_changed_digest_without_a_file_fingerprint_still_blocks_replay(self):
        await self.expect_digest_change(fingerprint=False)

    async def test_recopying_the_same_verified_auxiliary_does_not_require_a_substitution(self):
        await self.with_verified_vae()
        self.comfy.vae = (VAE, "v2:" + "d" * 64)
        modes = await self.options()
        for mode in modes.values():
            self.assertTrue(mode["available"], mode)
            self.assertNotIn("confirmation", mode)
        reply = await self.action("replay")
        self.assertEqual(reply.status, 201, await reply.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")

    async def archive_shared_text(self, *, fixed=False):
        settings = {"random_pose": True, "random_background": not fixed,
                    "pools": {"pose": {"mode": "all"}, "background": {"mode": "all"}},
                    "extra_prompt": "window" if fixed else "finish"}
        selected = {"pose": [{"id": "pose:stand", "snapshot_version": 2, "prompt": "window"}]}
        if not fixed:
            selected["background"] = [{"id": "background:old", "snapshot_version": 2, "prompt": "window"}]
        self.item = await archived_image(self.client.server.app, prompt_id="legacy",
                                         image={"filename": "old-ambiguous.png"}, settings=settings,
                                         positive_prompt="lead, window, finish", negative_prompt="  preserve, me  ",
                                         sample_seed=0, prompt_seed=0, resolved_selection=selected)
        self.base, self.ref = f"/api/history/{self.item['id']}", self.item["artwork_ref"]

    async def test_shared_legacy_piece_names_every_required_source_and_stays_in_position(self):
        await self.archive_shared_text()
        result = await self.client.get(self.base + "/regeneration-options", params={"artwork": self.ref})
        options = await result.json()
        self.assertTrue(options["modes"]["content_redraw"]["available"], options)
        for section in ("pose", "background"):
            self.assertTrue(options["sections"][section]["canRedraw"])
            self.assertFalse(options["sections"][section]["canPreserve"])
            response = await self.action("content_redraw", count=1, sections=[section])
            self.assertEqual(response.status, 400, await response.text())
            self.assertIn("同时重抽", (await response.json())["error"])
        self.assertEqual(len(self.comfy.submissions), 0)
        body = {"count": 1, "sections": ["pose", "background"], "request_id": "paired"}
        response = await self.action("content_redraw", **body)
        self.assertEqual(response.status, 201, await response.text())
        self.assertEqual((await self.manager.wait())["status"], "completed")
        item = (await self.history.list_images())["items"][0]
        self.assertEqual(item["positive_prompt"], "lead, sitting, indoors, finish")
        self.assertEqual(item["negative_prompt"], "  preserve, me  ")
        self.assertEqual((await self.manager.history.get_image(self.item["id"]))["positive_prompt"], "lead, window, finish")
        self.comfy.files.clear()
        retry = await self.action("content_redraw", **body)
        self.assertEqual(retry.status, 201)
        self.assertTrue((await retry.json())["recalled"])
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_unassignable_fixed_text_must_not_be_silently_dropped_or_duplicated(self):
        await self.archive_shared_text(fixed=True)
        modes = await self.options()
        self.assertTrue(modes["replay"]["available"])
        self.assertFalse(modes["content_redraw"]["available"])
        self.assertIn("固定", "".join(modes["content_redraw"]["reasons"]))
        refused = await self.action("content_redraw", count=1, sections=["pose"])
        self.assertEqual(refused.status, 400)
        self.assertFalse(self.comfy.submissions)

    async def test_every_selected_dimension_must_have_its_own_alternative(self):
        await self.random_work()
        result = await self.client.get(self.base + "/regeneration-options", params={"artwork": self.ref})
        options = await result.json()
        self.assertTrue(options["sections"]["pose"]["canRedraw"])
        self.assertFalse(options["sections"]["background"]["hasAlternative"])
        self.assertFalse(options["sections"]["background"]["canRedraw"])
        for sections in (["background"], ["pose", "background"]):
            response = await self.action("content_redraw", sections=sections, count=1)
            self.assertEqual(response.status, 400)
            self.assertIn("无可用替代", (await response.json())["error"])
        self.assertEqual(len(self.records()), 1)
