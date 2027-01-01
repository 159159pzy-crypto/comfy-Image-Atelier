"""Observe per-image seeds at the workbench and ComfyUI boundaries."""
import secrets
from pathlib import Path
from unittest.mock import patch

import pytest

from anima_webui.batch_requests import BatchRequest
from anima_webui.workflow import MAX_SAMPLE_SEED, WorkflowError, WorkflowTemplates
from history_peer import archived_image, verified_peer
from test_batch_recovery import RecoveryFixture


POST = {"pipeline_version": 5, "upscalers": {"post_sampler": {"enabled": True}}}


@pytest.fixture(scope="module")
def templates():
    return WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")


def post_draws(*values):
    original = secrets.randbelow
    draws = iter(values)
    return patch("secrets.randbelow", lambda n: next(draws) if n == MAX_SAMPLE_SEED else original(n))


@pytest.mark.parametrize("invalid", [True, -1, MAX_SAMPLE_SEED + 1, 1.5])
def test_invalid_internal_seed_never_reaches_the_graph(templates, invalid):
    with pytest.raises(WorkflowError, match="post_sampler_seed"):
        templates.submission(POST, 42, 23, "seed-test", "client", 1, post_sampler_seed=invalid)


@pytest.mark.parametrize("profile", ["anima", "krea2", "moss_image"])
@pytest.mark.parametrize("workbench,base,mode", [
    ("random", "normal", "txt2img"), ("random", "dual_sampler", "txt2img"),
    ("single", "normal", "txt2img"), ("single", "dual_sampler", "txt2img"), ("single", "normal", "img2img"),
])
@pytest.mark.parametrize("others", [(), ("pixel_hires",), ("latent",),
                                    ("pixel_hires", "latent", "face_refine", "seedvr2", "nvidia", "dlss")])
def test_independent_seed_changes_only_whole_image_sampler(templates, profile, workbench, base, mode, others):
    stages = {stage: {"enabled": True} for stage in (*others, "post_sampler")}
    settings = {**POST, "upscalers": stages, "model_profile": profile, "workbench": workbench,
                "base_mode": base, "generation_mode": mode}
    runtime = {"input_image": "prepared/reference.png"} if mode == "img2img" else None
    args = (settings, 42, 23, "seed-test", "client", 1)
    original = templates.submission(*args, single_runtime=runtime)["prompt"]
    changed = templates.submission(*args, single_runtime=runtime, post_sampler_seed=0)
    assert original["v3:post"]["inputs"]["seed"] == 42
    original["v3:post"]["inputs"]["seed"] = 0
    assert changed["prompt"] == original
    context = changed["extra_data"]["extra_pnginfo"]["anima_random_webui"]["execution_context"]
    assert context["post_sampler_seed"] == 0
    if profile == "moss_image":
        recorded = context["moss_sampling"]["stages"]
        assert [s["seed"] for s in recorded if s["stage"] == "post_sampler"] == [0]
        assert all(s["seed"] == 42 for s in recorded if s["stage"] != "post_sampler")


class PostSamplerSeedTests(RecoveryFixture):
    async def regenerate(self, image, mode, **options):
        response = await self.client.post(f"/api/history/{image['id']}/regenerate", json={
            "mode": mode, "artwork": image["artwork_ref"], "request_id": f"{mode}-{image['id']}", **options,
        })
        self.assertEqual(response.status, 201, await response.text())
        state = await self.manager.wait()
        self.assertEqual(state["status"], "completed", state["error"])
        return self.sent[-1]["prompt"]["v3:post"]["inputs"]["seed"]

    async def test_history_replays_zero_but_draws_again_for_each_new_creation(self):
        self.comfy.submissions = self.sent
        verified_peer(self.comfy)
        self.missing = set()
        with post_draws(0, 1, 2, 3, 4):
            await self.submit("source", **POST, seeds={"sample_seed": MAX_SAMPLE_SEED, "prompt_seed": 23},
                              random_pose=True, pools={"pose": {"mode": "all"}})
            state = await self.manager.wait()
            self.assertEqual(state["status"], "completed", state["error"])
            image, = (await self.history.list_images())["items"]
            self.assertEqual(image["execution_context"]["post_sampler_seed"], 0)
            self.assertEqual(await self.regenerate(image, "replay"), 0)
            for draw, mode, options in ((1, "prompt_variant", {}), (2, "content_redraw", {"sections": ["pose"]}),
                                        (3, "settings_reroll", {})):
                actual = await self.regenerate(image, mode, count=1, **options)
                base = self.sent[-1]["prompt"]["v3:run:seed"]["inputs"]["value"]
                self.assertEqual(actual, draw if draw < base else draw + 1)
            await self.submit("reload", **image["settings"], seeds={"sample_seed": MAX_SAMPLE_SEED, "prompt_seed": 23})
            self.assertEqual((await self.manager.wait())["status"], "completed")
            self.assertEqual(self.sent[-1]["prompt"]["v3:post"]["inputs"]["seed"], 4)

    async def test_disabled_keeps_seed_metadata_and_graph_unchanged(self):
        with post_draws():
            batch = await self.submit("disabled", pipeline_version=5, seeds={"sample_seed": 0, "prompt_seed": 23})
            self.assertEqual((await self.manager.wait())["status"], "completed")
        self.assertNotIn("randomize_post_sampler", await self.manager.requests.resume_input(batch["id"]))
        payload, = self.sent
        self.assertNotIn("v3:post", payload["prompt"])
        image, = (await self.history.list_images())["items"]
        for item in (payload["extra_data"]["extra_pnginfo"]["anima_random_webui"], image):
            self.assertEqual((item["sample_seed"], item["prompt_seed"]), (0, 23))
            self.assertNotIn("post_sampler_seed", item["execution_context"])

    async def test_post_seed_is_not_a_public_setting(self):
        await self.submit("reject-seed", status=400, **POST, seeds={"sample_seed": 42, "post_sampler_seed": 2})
        await self.submit("reject-setting", status=400, pipeline_version=5,
                          upscalers={"post_sampler": {"enabled": True, "seed": 2}})
        self.assertEqual(self.sent, [])

    async def test_fixed_batch_draws_per_image_and_exports_actual_seeds(self):
        args = {**POST, "count": 4, "seeds": {"sample_seed": 42, "prompt_seed": 23}}
        with post_draws(0, 41, 42, MAX_SAMPLE_SEED - 1):
            batch = await self.submit("fixed", **args)
            state = await self.manager.wait()
            self.assertEqual(state["status"], "completed", state["error"])
            self.assertEqual((await self.submit("fixed", **args))["id"], batch["id"])
        self.assertEqual(self.positions(), [1, 2, 3, 4])
        images = {i["sequence"]: i for i in (await self.history.list_images())["items"]}
        for index, expected in enumerate([0, 41, 43, MAX_SAMPLE_SEED], 1):
            payload = self.sent[index - 1]
            graph = payload["prompt"]
            self.assertEqual(graph["v3:run:seed"]["inputs"]["value"], 42)
            self.assertEqual(graph["v3:post"]["inputs"]["seed"], expected)
            png = payload["extra_data"]["extra_pnginfo"]
            workflow = png["workflow"]
            node = next(n for n in workflow["nodes"] if n["properties"]["pipeline_api_id"] == "v3:post")
            self.assertEqual(node["widgets_values"][:2], [expected, "fixed"])
            self.assertEqual(workflow["extra"]["pipeline"]["api_prompt"], graph)
            for item in (png["anima_random_webui"], images[index]):
                self.assertEqual((item["sample_seed"], item["prompt_seed"]), (42, 23))
                self.assertEqual(item["execution_context"]["post_sampler_seed"], expected)
                self.assertNotIn("seed", item["settings"]["upscalers"]["post_sampler"])

    async def test_replay_before_independent_sampling_uses_original_base_seed(self):
        self.comfy.submissions = self.sent
        verified_peer(self.comfy)
        image = await archived_image(self.client.server.app, prompt_id="legacy", image={"filename": "old.png"},
                                     sample_seed=0, prompt_seed=23, settings=POST,
                                     positive_prompt="landscape", negative_prompt="")
        self.assertEqual(await self.regenerate(image, "replay"), 0)

    async def test_restart_replaces_with_recorded_seed_then_resumes_with_independent_draw(self):
        self.missing = {1}
        # Replacement consumes no draw. Two later draws may legitimately coincide.
        self.enterContext(post_draws(0, MAX_SAMPLE_SEED - 1, MAX_SAMPLE_SEED - 1))
        batch = await self.submit("cut", count=3, **POST, seeds={"sample_seed": 0, "prompt_seed": 12})
        self.assertEqual((await self.manager.wait())["status"], "unknown")
        await self.close()
        await self.start()
        item = await self.recovery(batch["id"])
        await self.post(batch["id"], "replace", 201, revision=item["revision"],
                        attempt_id=item["attempts"][0]["attempt_id"])
        await self.manager.wait()
        item = await self.recovery(batch["id"])
        await self.post(batch["id"], "resume", 201, revision=item["revision"])
        await self.manager.wait()
        self.assertEqual(self.positions(), [1, 1, 2, 3])
        seeds = [s["prompt"]["v3:post"]["inputs"]["seed"] for s in self.sent]
        self.assertEqual(seeds, [1, 1, MAX_SAMPLE_SEED, MAX_SAMPLE_SEED])

    async def test_resume_pre_upgrade_queue_keeps_same_seed_for_undispatched_images(self):
        source = await self.submit("new", **POST, seeds={"sample_seed": 17, "prompt_seed": 12})
        await self.manager.wait()
        requests = self.manager.requests
        current = await requests.resume_input(source["id"])
        # Recreate the pre-upgrade admission format without changing any signed receipt.
        legacy = {key: current[key] for key in (
            "environment_id", "settings", "seeds", "regeneration", "binding_snapshot", "cast_sources",
            "candidates", "resource_resolution", "rules")}
        request = BatchRequest.take({"request_id": "old-queue"}, "fixture")
        queued = await requests.accept(request, legacy, queued=True, folder=None,
                                       encoded=await requests.encode_input(request, legacy))
        await self.close()
        await self.start()
        item = await self.recovery(queued["id"])
        await self.post(queued["id"], "resume", 201, revision=item["revision"])
        state = await self.manager.wait()
        self.assertEqual(state["status"], "completed", state["error"])
        self.assertEqual(self.sent[-1]["prompt"]["v3:post"]["inputs"]["seed"], 17)
