"""Count real extension lookups while the renderer itself is an isolated fake."""
from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from anima_webui.comfy import ComfyClient
from anima_webui.comfy_extension import atelier_resources
from anima_webui.comfy_extension.atelier_resources import capabilities, inspection_cache
from anima_webui.server import (
    CATALOG_KEY, LORA_LIBRARY_KEY, LORA_TRIGGER_OVERRIDES_KEY, MANAGER_KEY, RESOURCE_USAGE_KEY, create_app,
)
from anima_webui.workflow import encoder_prompt_inputs
from anima_webui.workflow_requirements import _lora_files
from generation_client import ConfirmingClient
from test_local_lora_detection import adapter, write_tensors
import test_resource_resolution_api as resource_fixture
from test_server import _write_fake_tools


class _Files:
    def __init__(self, root, *, manager_only=None):
        self.root = root
        self.visits = Counter()
        self.files = {
            "diffusion_models": {"custom-anima.safetensors": {
                "blocks.0.mlp.layer1.weight": {"shape": [1]},
                "llm_adapter.blocks.0.cross_attn.q_proj.weight": {"shape": [1]}},
                "unused.safetensors": {"unrelated": {"shape": [2]}}},
            "text_encoders": {"renamed-encoder.safetensors": {
                "model.layers.0.self_attn.q_norm.weight": {"shape": [1]},
                "model.layers.0.post_attention_layernorm.weight": {"shape": [1024]}}},
            "vae": {"renamed-main-vae.safetensors": {
                "decoder.middle.0.residual.0.gamma": {"shape": [1]},
                "decoder.head.2.weight": {"shape": [3]},
                "encoder.conv1.weight": {"shape": [1, 3]}}},
            "loras": {"lake.safetensors": adapter(("linear", 2, 2), metadata={"ss_base_model_version": "anima"}),
                      "unused-layer.safetensors": adapter(("other", 3, 2))},
        }
        if manager_only == "checkpoints":
            self.files["diffusion_models"]["custom-anima.safetensors"] = {"unidentified": {"shape": [1]}}
        elif manager_only == "loras":
            self.files["loras"]["lake.safetensors"] = adapter(("linear", 2, 2))
        for category, items in self.files.items():
            (root / category).mkdir(parents=True)
            for name, header in items.items():
                write_tensors(root / category / name, header)

    def get_filename_list(self, category):
        self.visits[category] += 1
        return list(self.files.get(category, {}))

    def get_folder_paths(self, category):
        return [str(self.root / category)]

    def get_full_path(self, category, name):
        self.visits[name] += 1
        return str(self.root / category / name)

    def get_user_directory(self):
        return str(self.root / "user")

    def replace(self, category):
        name = next(iter(self.files[category]))
        original = self.root / category / name
        before = original.stat()
        data = bytearray(original.read_bytes())
        data[-1] ^= 1
        replacement = original.with_suffix(".tmp")
        replacement.write_bytes(data)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(original)
        assert original.stat().st_mtime_ns == before.st_mtime_ns
        assert original.stat().st_size == before.st_size


class _Dispatch:
    def __init__(self, root, *, replace=None, manager_only=None, legacy=False, edit=None):
        self.files = _Files(root, manager_only=None if edit == "late_swap" else manager_only)
        self.replace = replace
        self.manager_only = manager_only
        self.legacy = legacy
        self.edit = edit
        self.evidence = []
        self.payloads = []
        self.object_info_reads = []
        self.selected = []
        self.full = Counter()
        self.filtered = Counter()
        self.hash_queries = Counter()
        self.index = []
        if manager_only:
            category = "loras" if manager_only == "loras" else "diffusion_models"
            for name in self.files.files[category]:
                path = root / category / name
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                self.index.append({"file_path": path.as_posix(), "sha256": sha,
                                   "file_size": path.stat().st_size, "base_model": "Anima"})
            assert self.index[0]["sha256"] != self.index[1]["sha256"]

    @property
    def sha256(self):
        return self.index[0]["sha256"]

    def manager_list(self, request):
        kind = request.match_info["kind"]
        digest = request.query.get("hash", "").lower()
        sent = len(self.evidence)
        if digest:
            self.filtered[kind, sent, digest] += 1
        else:
            self.full[kind, sent] += 1
        rows = [row.copy() for row in self.index if kind == self.manager_only and (not digest or row["sha256"] == digest)]
        if self.edit in {"adapters_missing", "adapters_renamed"} and rows:
            rows[0]["civitai"] = {"trainedWords": ["after_admission" if digest else "before_admission"]}
        if sent and rows:
            if self.edit == "role":
                rows[0]["base_model"] = "Flux"
            elif self.edit == "wrong_hash":
                rows[0]["sha256"] = self.index[1]["sha256"]
            elif self.edit in {"conflict_first", "conflict_last"}:
                conflicting = {**rows[0], "base_model": "Flux"}
                rows.insert(0 if self.edit == "conflict_first" else 1, conflicting)
            elif self.edit == "bad_path":
                rows[0]["file_path"] = "relative-not-allowed"
            elif self.edit == "offline":
                raise web.HTTPServiceUnavailable()
        return web.json_response({"items": rows, "total_pages": 1})


def _extension(run, monkeypatch):
    files = run.files
    routes = web.RouteTableDef()
    server = SimpleNamespace(instance=SimpleNamespace(routes=routes))
    monkeypatch.setitem(sys.modules, "folder_paths", files)
    monkeypatch.setitem(sys.modules, "nodes", SimpleNamespace(NODE_CLASS_MAPPINGS={}))
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(PromptServer=server))
    monkeypatch.setitem(sys.modules, "comfy", SimpleNamespace(model_management=SimpleNamespace()))
    monkeypatch.setattr(capabilities, "inspect_capabilities", lambda *_: ({}, {}))
    atelier_resources.register_routes()

    inventory = resource_fixture.InspectedComfy().inventory
    schemas = {node: {"input": {"required": {}}} for node in inventory["node_types"]}
    for node, key, choices in [
        ("UNETLoader", "unet_name", list(files.files["diffusion_models"])),
        ("CLIPLoader", "clip_name", list(files.files["text_encoders"])),
        ("CLIPLoader", "type", ["stable_diffusion"]),
        ("VAELoader", "vae_name", list(files.files["vae"])),
        ("LoraLoader", "lora_name", list(files.files["loras"])),
        ("KSampler", "sampler_name", inventory["samplers"]),
        ("KSampler", "scheduler", inventory["schedulers"]),
    ]:
        schemas.setdefault(node, {"input": {"required": {}}})["input"]["required"][key] = [choices]

    @routes.get("/object_info")
    @routes.get("/object_info/{name}")
    async def objects(request):
        name = request.match_info.get("name")
        if not name:
            run.object_info_reads.append(len(run.evidence))
        if run.edit == "no_node_api":
            if name:
                raise web.HTTPNotFound()
            if run.evidence:
                return web.json_response({k: v for k, v in schemas.items() if k != "CLIPLoader"})
        schemas["LoraLoader"]["input"]["required"]["lora_name"] = [list(files.files["loras"])]
        return web.json_response(schemas if not name else {name: schemas[name]})

    @routes.get("/system_stats")
    async def status(request):
        return web.json_response({"system": {"comfyui_version": "test"}, "devices": []})

    @routes.get("/api/lm/checkpoints/unet_roots")
    @routes.get("/api/lm/loras/roots")
    async def roots(request):
        category = "loras" if "loras" in request.path else "diffusion_models"
        return web.json_response({"success": True, "roots": files.get_folder_paths(category)})

    @routes.get("/api/lm/{kind}/list")
    async def index(request):
        return run.manager_list(request)

    history, requests = {}, Counter()

    @routes.post("/prompt")
    async def capture(request):
        body = await request.json()
        run.payloads.append(body)
        prompt = f"fixture-{len(history)}"
        run.evidence.append((requests["/anima/resources/inspect"], files.visits["unused.safetensors"],
                             files.visits["loras"], requests["/api/lm/checkpoints/list"]))
        history[prompt] = {"prompt": [0, prompt, {}, body.get("extra_data", {})],
                           "outputs": {"12": {"images": [{"filename": prompt + ".png", "type": "output"}]}}}
        if run.edit == "adapters_missing" and len(run.evidence) == 1:
            name, entry, metadata = run.restore
            files.files["loras"][name] = entry
            run.index.insert(0, metadata)
        if run.replace and len(run.evidence) == 1:
            files.replace(run.replace)
        return web.json_response({"prompt_id": prompt})

    @routes.get("/history/{prompt}")
    async def previous(request):
        return web.json_response(history)

    @routes.get("/view")
    async def view(request):
        from test_prompt_image_cache_api import source_image
        return web.Response(body=source_image("blue"), content_type="image/png")

    @web.middleware
    async def count(request, handler):
        if request.path in ("/anima/resources/lora-sha256", "/anima/resources/sha256"):
            run.hash_queries[(await request.json())["name"]] += 1
        if request.path == "/anima/resources/inspect-selected":
            if run.legacy:
                raise web.HTTPNotFound()
            requested = (await request.json())["selection"]
            if run.edit == "late_swap" and "models" in requested and "loras" in requested:
                # Between choosing the character and checking the actual rendered graph.
                files.replace("loras")
                run.swap_observed = True
            if run.evidence:
                run.selected.append((await request.json())["selection"])
        if "hash" not in request.query:
            requests[request.path] += 1
        response = await handler(request)
        if run.legacy and request.path == "/anima/resources/inspect":
            data = json.loads(response.body)
            data.pop("selection_version", None)
            return web.json_response(data)
        return response

    app = web.Application(middlewares=[count])
    app.add_routes(routes)
    return TestServer(app)


def _run(tmp_path, monkeypatch, run, *, manual=False):
    async def exercise():
        async with _extension(run, monkeypatch) as server:
            # Only the process identity is synthetic on the real HTTP client.
            peer = ComfyClient(str(server.make_url("")).rstrip("/"))
            peer.environment_id = "isolated-test"

            async def identify(expected=None):
                assert expected in (None, peer.environment_id)
                return peer.environment_id

            monkeypatch.setattr(peer, "verify_environment", identify)
            try:
                app = create_app(data_dir=tmp_path / "data", comfy=peer, anima_tools_dir=_write_fake_tools(tmp_path),
                                 witness_root=tmp_path / "witness")
                async with ConfirmingClient(TestServer(app)) as client:
                    inventory = await client.get("/api/resources?refresh=1")
                    assert inventory.status == 200, await inventory.text()
                    assert "custom-anima.safetensors" in (await inventory.json())["models"]
                    settings = resource_fixture.ResourceResolutionApiTests().settings(
                        count=3, workbench="random", female_count=0, male_count=0, extra_prompt="Still mountain lake, no people.")
                    if run.replace == "loras" or run.manager_only == "loras":
                        settings.update(loras=[{"filename": "lake.safetensors", "enabled": True, "strength": 1}])
                    if manual:
                        loras = await app[LORA_LIBRARY_KEY].classifications(refresh=True)
                        adapter = next(row for row in loras["items"] if row["name"] == "lake.safetensors")
                        await app[RESOURCE_USAGE_KEY].set_usage(
                            "loras", adapter["name"], ["anima.lora"], adapter["fingerprint"],
                            item=adapter, usage_token=adapter["usage_token"])
                    if run.edit in {"adapters_missing", "adapters_renamed", "late_swap"}:
                        library = app[LORA_LIBRARY_KEY]
                        adapter = next(row for row in await library.inventory(refresh=True) if row["filename"] == "lake.safetensors")
                        character = app[CATALOG_KEY].search("character")["items"][0]
                        await library.set_binding(character["id"], [{"id": adapter["id"]}])
                        settings.update(random_character=True, random_character_count=1, loras=[])
                        settings["pools"]["character"] = {"mode": "include", "ids": [character["id"]]}
                        name = adapter["filename"]
                        if run.edit != "late_swap":
                            entry = run.files.files["loras"].pop(name)
                        if run.edit == "adapters_missing":
                            await app[LORA_TRIGGER_OVERRIDES_KEY].set(name, [], "anima")
                            run.restore = name, entry, run.index.pop(0)
                        elif run.edit == "adapters_renamed":
                            old = run.files.root / "loras" / name
                            changed = old.with_name("Lake.safetensors")
                            old.rename(changed)
                            run.files.files["loras"][changed.name] = entry
                            run.index[0]["file_path"] = changed.as_posix()
                    response = await client.post("/api/batches", json=settings)
                    assert response.status == 201, await response.text()
                    result = await asyncio.wait_for(app[MANAGER_KEY].wait(), 15)
                    if not run.replace and not run.manager_only and not run.edit:
                        # A UI refresh must still include resources the graph omits.
                        before = run.files.visits["unused.safetensors"]
                        inventory = await client.get("/api/resources?refresh=1")
                        assert inventory.status == 200, await inventory.text()
                        assert run.files.visits["unused.safetensors"] > before
                    return result
            finally:
                await peer.close()

    try:
        return asyncio.run(exercise())
    finally:
        key = Path(run.files.get_user_directory()) / ".cache" / "atelier" / "inspections.sqlite3"
        if cache := inspection_cache._stores.pop(key, None):
            cache.close()


@pytest.mark.parametrize("legacy", [True, False], ids=["inspect_v1", "selective"])
def test_peer_without_per_node_endpoint_still_detects_removed_encoder(tmp_path, monkeypatch, legacy):
    run = _Dispatch(tmp_path / "assets", legacy=legacy, edit="no_node_api")
    result = _run(tmp_path, monkeypatch, run)
    assert result["status"] == "error" and len(run.evidence) == 1, (result["error"], run.evidence)
    assert run.object_info_reads.count(1) == 1


@pytest.mark.parametrize("legacy", [True, False], ids=["inspect_v1", "selective"])
@pytest.mark.parametrize("edit", ["adapters_missing", "adapters_renamed"])
def test_automatic_adapter_recovery_uses_registered_name_and_only_admitted_words(tmp_path, monkeypatch, legacy, edit):
    run = _Dispatch(tmp_path / "assets", legacy=legacy, manager_only="loras", edit=edit)
    result = _run(tmp_path, monkeypatch, run)
    assert result["status"] == "completed", result["error"]
    assert len(run.payloads) == 3
    for index, submission in enumerate(run.payloads):
        runtime = submission["extra_data"]["extra_pnginfo"]["anima_random_webui"]["lora_runtime"]
        graph = submission["prompt"]
        words = json.dumps(encoder_prompt_inputs(graph))
        assert "after_admission" not in words
        if edit == "adapters_missing":
            assert _lora_files(graph) == ({"lake.safetensors"} if index else set())
            assert "before_admission" not in words and runtime["automatic_trigger_words"] == []
        else:
            assert _lora_files(graph) == {"Lake.safetensors"}
            assert runtime["automatic_trigger_words"] == ["before_admission"] and "before_admission" in words


def test_automatic_adapter_replaced_after_trial_draw_cannot_reach_the_renderer(tmp_path, monkeypatch):
    run = _Dispatch(tmp_path / "assets", manager_only="loras", edit="late_swap")
    result = _run(tmp_path, monkeypatch, run)
    assert run.swap_observed
    assert not run.evidence and result["status"] == "error" and "资源" in result["error"], result["error"]


def test_manually_confirmed_lora_does_not_depend_on_plugin_index_for_each_dispatch(tmp_path, monkeypatch):
    run = _Dispatch(tmp_path / "assets", manager_only="loras", edit="bad_path")
    result = _run(tmp_path, monkeypatch, run, manual=True)
    assert result["status"] == "completed", result["error"]
    assert len(run.evidence) == 3
    assert not run.filtered and not run.hash_queries


def test_dispatch_checks_selected_files_without_reopening_unrelated_inventory(tmp_path, monkeypatch):
    run = _Dispatch(tmp_path / "assets")
    result = _run(tmp_path, monkeypatch, run)
    assert result["status"] == "completed", result["error"]
    assert len(run.evidence) == 3 and all(run.evidence[0]), run.evidence
    assert run.evidence[-1] == run.evidence[0], run.evidence
    # Only requests after the first submission contribute.
    names = Counter(name for group in run.selected for values in group.values() for name in values)
    for key in ("diffusion_models", "text_encoders", "vae"):
        assert names[next(iter(run.files.files[key]))] >= 2, run.selected
    assert not {"unused.safetensors", "unused-layer.safetensors"}.intersection(names)


@pytest.mark.parametrize("replace", ["diffusion_models", "text_encoders", "vae", "loras"])
def test_dispatch_detects_replaced_selection_with_same_size_and_timestamp(tmp_path, monkeypatch, replace):
    run = _Dispatch(tmp_path / "assets", replace=replace)
    result = _run(tmp_path, monkeypatch, run)
    assert len(run.evidence) == 1, run.evidence
    assert result["status"] == "error" and "资源已变化" in result["error"], result["error"]


@pytest.mark.parametrize("kind", ["checkpoints", "loras"])
@pytest.mark.parametrize("legacy", [True, False], ids=["inspect_v1", "selective"])
def test_dispatch_rechecks_manager_only_role_changed_after_first_image(tmp_path, monkeypatch, kind, legacy):
    run = _Dispatch(tmp_path / "assets", manager_only=kind, legacy=legacy, edit="role")
    result = _run(tmp_path, monkeypatch, run)
    assert run.full[kind, 0] and run.sha256
    assert len(run.evidence) == 1, (result["error"], run.evidence, run.full, run.filtered)
    assert result["status"] == "error", result
    assert "资源" in result["error"] or "LoRA" in result["error"], result["error"]
    if legacy:
        assert run.full[kind, 1], run.full
    else:
        assert not run.full[kind, 1], run.full
        assert run.filtered[kind, 1, run.sha256], run.filtered


@pytest.mark.parametrize("kind", ["checkpoints", "loras"])
def test_dispatch_reuses_digest_but_rechecks_unchanged_manager_role(tmp_path, monkeypatch, kind):
    run = _Dispatch(tmp_path / "assets", manager_only=kind)
    result = _run(tmp_path, monkeypatch, run)
    assert result["status"] == "completed", result["error"]
    assert len(run.evidence) == 3
    assert run.full[kind, 0] and not any(run.full[kind, n] for n in (1, 2)), run.full
    assert all(run.filtered[kind, n, run.sha256] == 1 for n in (1, 2)), run.filtered
    assert run.hash_queries.total() <= 1, run.hash_queries


@pytest.mark.parametrize("kind", ["checkpoints", "loras"])
@pytest.mark.parametrize("edit", ["offline", "wrong_hash", "conflict_first", "conflict_last"])
@pytest.mark.parametrize("legacy", [True, False], ids=["inspect_v1", "selective"])
def test_dispatch_cannot_reuse_manager_role_after_failed_query(tmp_path, monkeypatch, kind, edit, legacy):
    run = _Dispatch(tmp_path / "assets", manager_only=kind, edit=edit, legacy=legacy)
    result = _run(tmp_path, monkeypatch, run)
    assert len(run.evidence) == 1, (result["error"], run.evidence)
    assert result["status"] == "error" and result["error"]
    if legacy:
        assert run.full[kind, 1], run.full
    else:
        assert run.filtered[kind, 1, run.sha256] and not run.full[kind, 1], (run.full, run.filtered)
