"""MOSS queue, provenance, shared sources and profile isolation."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from history_peer import archived_image, verified_peer
import test_single_backend as fixtures
from anima_webui.comfy_extension.atelier_resources.inspector import MOSS_MODEL_DIGESTS, inspect_file, recognize_header
from anima_webui.model_profiles import MOSS_VARIANTS, get_model_profile
from anima_webui.moss_resources import pending_local_headers, recheck_local_headers
from anima_webui.prompt_rules import PromptRuleStore
from anima_webui.resource_resolution import build_resource_catalog, resolve_resources
from anima_webui.resource_usage import ResourceUsageStore
from anima_webui.server import HISTORY_KEY
from anima_webui.workflow import validate_settings


def moss_inventory():
    profile = get_model_profile("moss_image")
    choices = {"models": [MOSS_VARIANTS["sft"]], "clips": [profile["clip_name"]], "vaes": [profile["vae_name"]]}
    roles = {"models": "model", "clips": "clip", "vaes": "vae"}
    return {**choices, "clip_types": ["moss_image"], "resource_inspection": {"items": [
        {"kind": kind, "name": name, "status": "recognized", "source": "header",
         "roles": ["moss_image." + roles[kind]] + (["moss_image.sft"] if kind == "models" else []),
         "fingerprint": "v1:" + name}
        for kind, names in choices.items() for name in names
    ]}}


class MossResourceTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_probe_refresh_requires_matching_peer_fingerprint(self):
        name = get_model_profile("moss_image")["vae_name"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / name
            header = {key: {"shape": shape, "dtype": "BF16", "data_offsets": [0, 0]} for key, shape in {
                "bn.running_mean": [128], "bn.running_var": [128], "post_quant_conv.weight": [32, 32, 1, 1],
                "decoder.conv_in.weight": [384, 32, 3, 3]}.items()}
            raw = json.dumps(header).encode()
            path.write_bytes(len(raw).to_bytes(8, "little") + raw)
            current = {**inspect_file("vaes", name, path), "roles": [], "status": "incompatible"}
            self.assertEqual(pending_local_headers([current]), [])
            probe = {**current, "fingerprint": current["legacy_fingerprint"]}
            mismatch = {**probe, "fingerprint": "v1:different-machine"}
            probes = pending_local_headers([probe, mismatch])
            recheck_local_headers(probes, [{"name": "vae", "folders": [folder]}])
            self.assertEqual(probe["roles"], ["moss_image.vae"])
            self.assertEqual(mismatch["status"], "incompatible")

    def test_manifest_hash_recognizes_renamed_base_without_inspector(self):
        filename = "custom/checkpoint.safetensors"
        digest = next(digest for digest, variant in MOSS_MODEL_DIGESTS.items() if variant == "base")
        metadata = {"name": filename, "base_model": "Unknown", "classification_status": "unknown", "sha256": digest}
        result = build_resource_catalog({"models": [filename]}, [metadata])
        self.assertEqual(result[0]["moss_variant"], "base")
        self.assertEqual(result[0]["source"], "manifest-sha256")

    async def test_variant_confirmation_requires_matching_family_and_file(self):
        inventory = moss_inventory()
        anonymous = {**inventory["resource_inspection"]["items"][0], "name": "custom.safetensors", "roles": ["moss_image.model"],
                     "fingerprint": "v1:old-file"}
        inventory["models"].append(anonymous["name"])
        inventory["resource_inspection"]["items"].append(anonymous)
        config = validate_settings({"model_profile": "moss_image", "moss_variant": "base"})
        with TemporaryDirectory() as folder:
            store = ResourceUsageStore(Path(folder) / "uses.json")
            def resolve(**kwargs):
                inventory["resource_catalog"] = build_resource_catalog(inventory, usage_store=store)
                return resolve_resources({**config, **kwargs}, inventory)

            self.assertFalse(resolve()["ready"])
            result = resolve(model_name=MOSS_VARIANTS["sft"])
            self.assertIn("incompatible_variant", [issue["code"] for issue in result["issues"]])
            await store.set_usage("models", anonymous["name"], ["moss_image.base"], anonymous["fingerprint"])
            self.assertEqual(resolve()["effective_settings"]["model_name"], anonymous["name"])
            self.assertTrue(resolve()["ready"])
            anonymous["fingerprint"] = "v1:other-file"
            self.assertFalse(resolve()["ready"])

    async def test_header_signatures_and_separate_prompt_rules(self):
        signatures = {
            "models": {"layers.0.proj.qkv.weight": [9216, 3072], "text_embedder.blocks.0.qkv.weight": [9216, 3072],
                       "text_embedder.blocks.1.q_norm.weight": [128]},
            "clips": {"model.language_model.embed_tokens.weight": [248320, 4096], "model.language_model.layers.0.linear_attn.A_log": [32],
                      "model.language_model.layers.3.self_attn.q_norm.weight": [256]},
            "vaes": {"bn.running_mean": [128], "bn.running_var": [128], "post_quant_conv.weight": [32, 32, 1, 1],
                     "decoder.conv_in.weight": [384, 32, 3, 3]},
        }
        for kind, tensors in signatures.items():
            header = {key: {"shape": shape} for key, shape in tensors.items()}
            roles, status = recognize_header(header, kind)
            self.assertEqual((roles, status), (["moss_image." + kind[:-1]], "recognized"))
            header.pop(next(iter(header)))
            self.assertNotEqual(recognize_header(header, kind)[1], "recognized")
        with TemporaryDirectory() as folder:
            path = Path(folder) / "rules.json"
            rules = PromptRuleStore(path)
            await rules.create({"from": "A, B.", "to": "丙，丁。", "scopes": ["positive"]}, model_profile="moss_image")
            restored = PromptRuleStore(path)
            self.assertEqual(restored.normalize_text("A, B.", "positive", model_profile="moss_image")[0], "丙，丁。")
            self.assertEqual(restored.normalize_text("A, B.", "positive", model_profile="krea2")[0], "A, B.")


class MossWorkbenchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixtures.SingleBackendTests()
        await self.fixture.asyncSetUp()
        verified_peer(self.fixture.comfy)
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        self.client = self.fixture.client
        self.history = self.fixture.app[HISTORY_KEY]
        inventory = await self.fixture.comfy.resource_inventory()
        resources = moss_inventory()
        inventory.update(resources)
        self.inventory = inventory

        async def installed():
            return inventory
        self.fixture.comfy.resource_inventory = installed

    async def generate(self, path, body):
        response = await self.client.post(path, json=body)
        self.assertEqual(response.status, 201, await response.text())
        state = await self.fixture.manager.wait()
        self.assertEqual(state["status"], "completed", state)
        return (await self.history.list_images())["items"][0]

    async def test_cards_and_tags_use_original_pools_and_separate_redraw_modes(self):
        tags = await self.generate("/api/batches", {"model_profile": "moss_image", "count": 1,
                                   "prompt_source": "anima_tags", "random_pose": True, "negative_prompt": ""})
        self.assertTrue(tags["resolved_selection"]["pose"])
        self.assertTrue(tags["positive_prompt"])
        self.assertEqual(tags["bound_resources"]["moss_variant"], "sft")
        options = await (await self.client.get(f"/api/history/{tags['id']}/regeneration-options")).json()
        self.assertIn("content_redraw", options["modes"])
        created = await self.client.post("/api/krea-motifs/items", json={"title": "Moss test", "text": "Moonlit lake."})
        self.assertEqual(created.status, 201, await created.text())
        motif = (await created.json())["id"]
        cards = await self.generate("/api/batches", {"model_profile": "moss_image", "count": 1,
                                    "prompt_source": "krea_cards", "krea_cast": {"character_mode": "off",
                                    "clothing_mode": "off", "motif_mode": "pool",
                                    "motif_pool": {"mode": "include", "ids": [motif]}}})
        self.assertEqual(cards["resolved_selection"]["krea_cast"][0]["motif"]["id"], motif)
        await self.client.delete(f"/api/krea-motifs/items/{motif}")
        path = f"/api/history/{cards['id']}"
        options = await (await self.client.get(path + "/regeneration-options")).json()
        self.assertNotIn("content_redraw", options["modes"])
        self.assertFalse(options["modes"]["settings_reroll"]["available"])
        for mode in ("replay", "prompt_variant"):
            generated = await self.generate(path + "/regenerate", {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})})
            for field in ("prompt_seed", "positive_prompt", "negative_prompt", "resolved_selection"):
                self.assertEqual(generated[field], cards[field])
            if mode == "replay":
                self.assertEqual(generated["sample_seed"], cards["sample_seed"])

    async def test_tag_people_follow_actual_draws_with_frozen_and_partial_regeneration(self):
        ids = []
        for title, gender in (("Gardener", "1girl"), ("Astronomer", "1boy"), ("Cartographer", "unknown")):
            response = await self.client.post("/api/custom-prompts", json={
                "section": "character", "title": title, "gender": gender, "prompt": title + ", solo, 1girl",
            })
            self.assertEqual(response.status, 201, await response.text())
            ids.append((await response.json())["id"])
        base = {"model_profile": "moss_image", "prompt_source": "anima_tags", "workbench": "random", "count": 1,
                "quality_prompt": "", "manual_artist": "", "extra_prompt": "garden", "female_count": 1,
                "male_count": 0, "random_character": True, "random_pose": True}
        def pool(n):
            return {**base, "random_character_count": n, "pools": {
                "character": {"mode": "include", "ids": ids[:n]},
                "pose": {"mode": "all"},
            }}
        for count, tags in ((2, ["1girl", "1boy"]), (3, ["3 people"])):
            recent = await self.generate("/api/batches", pool(count))
            selected = recent["resolved_selection"]
            self.assertEqual(selected["moss_people"], [{"source": "draw", "count": count}])
            self.assertEqual(len(selected["character"]), count)
            actual = [tag.strip() for tag in recent["positive_prompt"].split(",")]
            self.assertEqual([tag for tag in actual if tag in {"1girl", "1boy", "3 people", "solo"}], tags)
            png = self.fixture.comfy.submissions[-1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
            self.assertEqual(png["resolved_selection"], selected)
        path = f"/api/history/{recent['id']}/regenerate"
        for mode in ("replay", "prompt_variant"):
            copy = await self.generate(path, {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})})
            self.assertEqual(copy["positive_prompt"], recent["positive_prompt"])
            self.assertEqual(copy["resolved_selection"], selected)
        partial = await self.generate(path, {"mode": "content_redraw", "sections": ["pose"], "count": 1})
        self.assertEqual(partial["resolved_selection"]["character"], selected["character"])
        self.assertEqual(partial["resolved_selection"]["moss_people"], selected["moss_people"])
        self.assertIn("3 people", partial["positive_prompt"])
        for mode in ("content_redraw", "settings_reroll"):
            change = {"sections": ["character"]} if mode == "content_redraw" else {}
            fresh = await self.generate(path, {"mode": mode, "count": 1, **change})
            self.assertIn("3 people", fresh["positive_prompt"])
            self.assertEqual(fresh["resolved_selection"]["moss_people"], selected["moss_people"])
        old_selection = {name: entries for name, entries in selected.items() if name != "moss_people"}
        old = await archived_image(self.client.server.app, prompt_id="legacy", image={"filename": "legacy.png"},
            sample_seed=17, prompt_seed=24, positive_prompt="1girl, garden", negative_prompt="",
            settings=recent["settings"], resolved_selection=old_selection)
        for mode in ("replay", "prompt_variant"):
            copy = await self.generate(f"/api/history/{old['id']}/regenerate",
                                       {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})})
            self.assertEqual(copy["positive_prompt"], "1girl, garden")
            self.assertEqual(copy["resolved_selection"], old_selection)
            self.assertEqual(copy["settings"]["female_count"], 1)

    async def test_pool_rules_and_partial_redraw_share_frozen_encoder_fragments(self):
        await self.client.post("/api/prompt-rules", json={
            "model_profile": "moss_image", "from": "walking", "to": "strolling", "scopes": ["positive"]})
        async def item(section, title, prompt, **fields):
            response = await self.client.post("/api/custom-prompts", json={
                "section": section, "title": title, "prompt": prompt, **fields})
            self.assertEqual(response.status, 201, await response.text())
            return (await response.json())["id"]

        people = [await item("character", name, name, gender="1boy") for name in ("Pilot", "Painter")]
        pose = await item("pose", "Walk", "walking")
        settings = {"model_profile": "moss_image", "count": 1, "quality_prompt": "", "manual_artist": "",
                    "extra_prompt": "", "fixed_background": "solo, lamp", "random_character": True,
                    "random_pose": True, "pools": {"character": {"mode": "include", "ids": people},
                                                   "pose": {"mode": "include", "ids": [pose]}}}
        original = await self.generate("/api/batches", settings)
        await self.client.post("/api/prompt-rules", json={
            "model_profile": "moss_image", "from": "strolling", "to": "running", "scopes": ["positive"]})
        path = f"/api/history/{original['id']}"
        options = await (await self.client.get(path + "/regeneration-options")).json()
        self.assertTrue(options["sections"]["pose"]["canPreserve"])
        changed = await self.generate(path + "/regenerate", {"mode": "content_redraw", "sections": ["character"], "count": 1})
        self.assertNotEqual(original["resolved_selection"]["character"], changed["resolved_selection"]["character"])
        for record in (original, changed):
            self.assertEqual(record["resolved_selection"]["pose"][0]["prompt"], "strolling")
            self.assertIn("strolling", record["positive_prompt"])
            self.assertNotIn("solo", record["positive_prompt"])
            self.assertNotIn("running", record["positive_prompt"])
        def keep(rec):
            return [row for row in rec["prompt_assembly"]["fragments"] if row["source"] not in {"people", "character"}]
        self.assertEqual(keep(original), keep(changed))
        graph_text = self.fixture.comfy.submissions[-1]["prompt"]["moss:primary:positive"]["inputs"]["text"]
        self.assertEqual(graph_text, changed["positive_prompt"])

    async def test_no_people_are_added_to_fixed_text_or_scenery(self):
        base = {"model_profile": "moss_image", "count": 1, "quality_prompt": "", "manual_artist": "",
                "extra_prompt": "garden", "random_character": False, "female_count": 5, "male_count": 5}
        for fixed, source in (("two artists", "fixed"), ("", "none")):
            record = await self.generate("/api/batches", {**base, "fixed_character": fixed})
            self.assertEqual(record["resolved_selection"]["moss_people"], [{"source": source}])
            self.assertEqual(record["positive_prompt"].rstrip(", "), (fixed + ", " if fixed else "") + "garden")

    async def test_compiled_layout_survives_replay_and_export(self):
        box = {"label": "text", "caption": "a sign", "text": "湖畔", "bbox": [0.1, 0.2, 0.5, 0.7]}
        body = {"model_profile": "moss_image", "workbench": "single", "count": 1,
                "moss_layout": {"items": [box]}, "single": {"positive_prompt": "A red sign."}}
        original = await self.generate("/api/batches", body)
        saved = original["single_runtime"]["effective_positive"]
        self.assertIn("湖畔", saved["primary"])
        self.assertEqual(saved["primary"], original["positive_prompt"])
        replay = await self.generate(f"/api/history/{original['id']}/regenerate", {"mode": "replay"})
        self.assertEqual(replay["positive_prompt"], original["positive_prompt"])
        metadata = self.fixture.comfy.submissions[-1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(metadata["single_runtime"]["effective_positive"], saved)
        assembly = metadata["prompt_assembly"]
        self.assertEqual((assembly["version"], assembly["kind"]), (1, "single"))
        self.assertEqual(assembly, replay["prompt_assembly"])
        self.assertEqual(assembly, original["prompt_assembly"])
        primary = {row["slot"]: row["text"] for row in assembly["encoder_inputs"] if row["pipeline"] == "primary"}
        self.assertEqual(primary, {"positive": saved["primary"], "negative": original["negative_prompt"]})
        self.assertEqual(metadata["settings"]["moss_layout"], original["settings"]["moss_layout"])

    async def test_sampling_receipt_matches_png_and_replays_frozen_spectrum(self):
        spectrum = {"model": ["MODEL"], "warn_unverified_sampler": ["BOOLEAN", {"default": True}],
                    "forecast_gain": ["FLOAT", {"default": 0.9, "min": 0.0, "max": 1.0}]}
        self.inventory.setdefault("node_inputs", {})["SpectrumMOSSImageAdaptive"] = spectrum
        original = await self.generate("/api/batches", {"model_profile": "moss_image", "count": 1,
                                      "base_mode": "dual_sampler", "spectrum_enabled": True, "random_pose": True})
        receipt = original["execution_context"]["moss_sampling"]
        png = self.fixture.comfy.submissions[-1]["extra_data"]["extra_pnginfo"]["anima_random_webui"]
        self.assertEqual(png["execution_context"], original["execution_context"])
        self.assertEqual(receipt["dual_upscale"], {"method": "bicubic", "scale": 1.5})
        self.assertEqual([s["seed"] for s in receipt["stages"]], [original["sample_seed"]] * 2)
        self.assertEqual(receipt["spectrum"], {"warn_unverified_sampler": True, "forecast_gain": 0.9})
        spectrum["warn_unverified_sampler"][1]["default"] = False
        spectrum["forecast_gain"][1]["default"] = 0.5
        path = f"/api/history/{original['id']}"
        for mode in ("replay", "prompt_variant"):
            saved = await self.generate(path + "/regenerate", {"mode": mode, **({"count": 1} if mode == "prompt_variant" else {})})
            self.assertEqual(saved["execution_context"]["moss_sampling"]["spectrum"], receipt["spectrum"])
            payload = self.fixture.comfy.submissions[-1]
            self.assertEqual(payload["prompt"]["moss:spectrum"]["inputs"]["forecast_gain"], 0.9)
            self.assertEqual(payload["extra_data"]["extra_pnginfo"]["anima_random_webui"]["execution_context"], saved["execution_context"])
            if mode == "replay":
                self.assertEqual(saved["execution_context"]["moss_sampling"], receipt)
            else:
                self.assertNotEqual(saved["sample_seed"], original["sample_seed"])
            self.assertEqual([s["seed"] for s in saved["execution_context"]["moss_sampling"]["stages"]], [saved["sample_seed"]] * 2)
        del spectrum["forecast_gain"][1]["default"]
        options = await (await self.client.get(path + "/regeneration-options")).json()
        self.assertTrue(options["modes"]["replay"]["available"])
        spectrum["forecast_gain"][1]["default"] = 0.5
        spectrum["forecast_gain"][1]["max"] = 0.8
        options = await (await self.client.get(path + "/regeneration-options")).json()
        self.assertFalse(options["modes"]["replay"]["available"])
        self.assertTrue(options["modes"]["settings_reroll"]["available"])
        refused = await self.client.post(path + "/regenerate", json={"mode": "replay"})
        self.assertEqual(refused.status, 400)
        self.assertEqual(len(self.fixture.comfy.submissions), 3)
        # A sparse original snapshot is legitimate. Erasing stages from a
        # modern work after it was accepted would invalidate its evidence.
        older = await archived_image(self.fixture.app, prompt_id="legacy-moss", image={"filename": "old.png"},
                                     settings=original["settings"], sample_seed=original["sample_seed"],
                                     prompt_seed=original["prompt_seed"], positive_prompt=original["positive_prompt"],
                                     negative_prompt=original["negative_prompt"],
                                     spectrum_inputs={"warn_unverified_sampler": False, "forecast_gain": 0.5})
        legacy = await self.generate(f"/api/history/{older['id']}/regenerate", {"mode": "replay"})
        self.assertEqual(legacy["execution_context"]["moss_sampling"]["spectrum"], {"warn_unverified_sampler": False, "forecast_gain": 0.5})

    async def test_changed_file_blocks_frozen_replay_but_allows_fresh_draw(self):
        original = await self.generate("/api/batches", {"model_profile": "moss_image", "count": 1, "random_pose": True})
        self.inventory["resource_inspection"]["items"][0]["fingerprint"] = "v1:replacement"
        path = f"/api/history/{original['id']}"
        options = await (await self.client.get(path + "/regeneration-options")).json()
        self.assertEqual(set(options["modes"]), {"replay", "prompt_variant", "content_redraw", "settings_reroll"})
        for mode, option in options["modes"].items():
            self.assertFalse(option["available"])
            self.assertEqual(option["resourceIssues"][0]["type"], "original_model_changed")
            body = {"mode": mode}
            if mode == "content_redraw":
                body["sections"] = ["pose"]
            refused = await self.client.post(path + "/regenerate", json=body)
            self.assertEqual(refused.status, 400, await refused.text())
            self.assertIn("换件", (await refused.json())["error"])
        self.assertEqual(len(self.fixture.comfy.submissions), 1)
        fresh = await self.generate("/api/batches", {"model_profile": "moss_image", "count": 1, "random_pose": True})
        self.assertNotEqual(fresh["model_load"]["sha256"], original["model_load"]["sha256"])
        self.assertEqual(len(self.fixture.comfy.submissions), 2)

    async def test_style_portability_and_shared_favorite_mutations(self):
        layout = {"items": [{"label": "object", "caption": "a tree", "bbox": [0.1, 0.2, 0.4, 0.5]}]}
        style = validate_settings({"model_profile": "moss_image", "workbench": "single",
                                   "moss_variant": "base", "spectrum_enabled": True, "moss_layout": layout})
        response = await self.client.post("/api/style-presets", json={
            "model_profile": "moss_image", "name": "MOSS sample", "settings": style})
        self.assertEqual(response.status, 201, await response.text())
        item = await response.json()
        self.assertEqual(item["settings"]["moss_variant"], "base")
        self.assertNotIn("moss_layout", item["settings"])
        self.assertNotIn("prompt_source", item["settings"])
        target = validate_settings({"model_profile": "moss_image", "prompt_source": "krea_cards",
                                    "krea_cast": {"character_mode": "off", "clothing_mode": "off", "motif_mode": "off"}})
        resp = await self.client.post(f"/api/style-presets/{item['id']}/resolve", json={"settings": target})
        self.assertEqual(resp.status, 200, await resp.text())
        settings = (await resp.json())["settings"]
        self.assertEqual(settings["prompt_source"], "krea_cards")
        self.assertTrue(settings["spectrum_enabled"])
        self.assertEqual(settings["moss_variant"], "base")
        body = {"title": "MOSS shared pose", "text": "walking in snow"}
        favorite = await self.client.post("/api/favorites/pose/text?model_profile=moss_image", json=body)
        self.assertEqual(favorite.status, 200, await favorite.text())
        from_anima = await (await self.client.get("/api/favorites/pose?model_profile=anima")).json()
        from_moss = await (await self.client.get("/api/favorites/pose?model_profile=moss_image")).json()
        self.assertTrue(from_anima["items"])
        self.assertEqual(from_anima["items"], from_moss["items"])

    async def test_missing_encoder_type_blocks_both_workbenches(self):
        self.inventory["clip_types"] = ["krea2"]
        for workbench in ("single", "random"):
            response = await self.client.post("/api/resources/resolve",
                                              json={"settings": {"model_profile": "moss_image", "workbench": workbench}})
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
            self.assertFalse(result["ready"])
            self.assertIn("missing_encoder_type", [entry["code"] for entry in result["issues"]])
