"""Tiny generated tensors and the real extension routes. No GPU, external files or PyTorch."""
import asyncio
import copy
import hashlib
import json
import os
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from anima_webui.comfy import ComfyClient, ComfyError
from anima_webui.comfy_extension import atelier_resources
from anima_webui.comfy_extension.atelier_resources.inspection_cache import file_identity, fingerprint
from anima_webui.workflow import WorkflowError, WorkflowTemplates
from anima_webui.workflow_requirements import main_model_loader, submission_issues
from test_workflow_requirements import settings_for

LOADER = "AtelierVerifiedUNETLoader"
CHECK = "AtelierCheckModelLoad"


def tiny(payload=b"abc"):
    header = json.dumps({
        "__metadata__": {"kind": "fixture"},
        "weight": {"shape": [len(payload)], "dtype": "U8", "data_offsets": [0, len(payload)]},
    }).encode()
    return len(header).to_bytes(8, "little") + header + payload


class Folders:
    def __init__(self, tmp_path):
        self.roots = [tmp_path / name for name in ("models", "more")]
        for directory in self.roots:
            directory.mkdir()
        self.name = os.path.join("set", "main.safetensors")
        self.path.parent.mkdir()
        self.path.write_bytes(tiny())

    @property
    def path(self):
        return self.roots[0] / self.name

    @property
    def fingerprint(self):
        return fingerprint(self.path, file_identity(self.path))

    def get_folder_paths(self, category):
        assert category == "diffusion_models"
        return [str(root) for root in self.roots]

    def get_filename_list(self, category):
        assert category == "diffusion_models"
        return [self.name]

    def get_full_path(self, category, name):
        assert category == "diffusion_models"
        return str(self.roots[0] / name)


class Tensor:
    def __init__(self, buffer, dtype):
        assert dtype.itemsize == 1
        self.buffer = buffer

    def view(self, shape):
        assert shape == [3]
        return self


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    folders = Folders(tmp_path)
    calls = []

    def build(state_dict, model_options, metadata):
        calls.append((model_options, metadata))
        return state_dict["weight"]

    torch = SimpleNamespace(frombuffer=Tensor, uint8=SimpleNamespace(itemsize=1),
                            float8_e4m3fn="fp8", float8_e5m2="e5m2")
    sd = SimpleNamespace(load_diffusion_model_state_dict=build)
    modules = {"folder_paths": folders, "torch": torch,
               "nodes": SimpleNamespace(NODE_CLASS_MAPPINGS=atelier_resources.NODE_CLASS_MAPPINGS),
               "comfy": SimpleNamespace(model_management=SimpleNamespace(), sd=sd)}
    for name, value in modules.items():
        monkeypatch.setitem(sys.modules, name, value)
    return SimpleNamespace(folders=folders, calls=calls, sd=sd, torch=torch)


def routes(monkeypatch):
    table = web.RouteTableDef()
    server = SimpleNamespace(instance=SimpleNamespace(routes=table))
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(PromptServer=server))
    atelier_resources.register_routes()
    app = web.Application()
    app.add_routes(table)
    return app


async def with_client(app, callback):
    async with TestServer(app) as server:
        client = ComfyClient(str(server.make_url("")).rstrip("/"))
        try:
            await callback(client)
        finally:
            await client.close()


def test_nodes_and_negotiated_cold_target(runtime, monkeypatch):
    folders = runtime.folders
    assert set(atelier_resources.NODE_CLASS_MAPPINGS) >= {LOADER, CHECK}

    async def run(client):
        assert (await client.model_load_capability())["loader"] == LOADER
        target = await client.prepare_model_load(folders.name, folders.fingerprint)
        assert target.unet_name == folders.name
        assert target.sha256 == hashlib.sha256(tiny()).hexdigest()
        assert target.fingerprint == folders.fingerprint
        with pytest.raises(ComfyError, match="凭据"):
            await client.prepare_model_load(folders.name, folders.fingerprint,
                                            original={"sha256": target.sha256, "source": "index"})
        with pytest.raises(ComfyError):
            await client.prepare_model_load(folders.name, "v2:" + "0" * 64)
        del runtime.sd.load_diffusion_model_state_dict
        assert not (await client.model_load_capability())["supported"]
        with pytest.raises(ComfyError):
            await client.prepare_model_load(folders.name, folders.fingerprint)

    asyncio.run(with_client(routes(monkeypatch), run))


def test_standalone_install_registers_both_protocols(runtime, monkeypatch):
    routes_table = web.RouteTableDef()
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(
        PromptServer=SimpleNamespace(instance=SimpleNamespace(routes=routes_table))))
    name = "ComfyUI-Atelier-Resources"
    spec = importlib.util.spec_from_file_location(name, atelier_resources.__file__)
    node_package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, node_package)
    spec.loader.exec_module(node_package)
    assert set(node_package.NODE_CLASS_MAPPINGS) >= {CHECK, LOADER}
    assert {route.path for route in routes_table} >= {
        "/anima/resources/inspect", "/anima/model-load", "/anima/model-load/target", "/anima/memory/cleanup",
    }


def test_unique_rename_requires_original_content_and_current_registration(runtime, monkeypatch):
    from anima_webui.comfy_extension.atelier_resources.model_protocol import ModelReceipt
    folders = runtime.folders

    async def run(client):
        target = await client.prepare_model_load(folders.name, folders.fingerprint)
        fields = target_fields(folders)
        output = check(load(fields), fields)["ui"]
        original = ModelReceipt.verified(target.for_attempt("attempt-1"), "default", output)
        old_path = folders.path
        folders.name = "moved.safetensors"
        old_path.rename(folders.path)
        moved = await client.prepare_model_load(folders.name, folders.fingerprint, original=original)
        assert moved.sha256 == target.sha256
        assert moved.unet_name != target.unet_name and moved.fingerprint != target.fingerprint
        folders.path.rename(folders.path.with_name("archived.safetensors"))
        folders.path.write_bytes(tiny(b"new"))
        with pytest.raises(ComfyError, match="原主模型"):
            await client.prepare_model_load(folders.name, folders.fingerprint, original=original)

    asyncio.run(with_client(routes(monkeypatch), run))


@pytest.mark.parametrize("name", ["", "/outside.sft", "../bad.sft", "set/../bad.sft",
                                  "C:\\bad.safetensors", "main.safetensors:stream.sft",
                                  "model.ckpt", "other.sft", None, ["main.safetensors"]])
def test_invalid_or_unregistered_names_are_never_opened(runtime, name):
    with pytest.raises(ValueError):
        load({**target_fields(runtime.folders), "unet_name": name})
    assert runtime.calls == []


@pytest.mark.parametrize("change", ["gap", "overflow", "overlap", "wrong_dtype", "shape", "metadata", "length"])
def test_malformed_tensors_never_reach_model_or_tensor_builder(runtime, monkeypatch, change):
    header = {"x": {"shape": [3], "dtype": "U8", "data_offsets": [0, 3]}}
    if change == "gap":
        header["x"].update(shape=[2], data_offsets=[1, 3])
    elif change == "overflow":
        header["x"].update(shape=[4], data_offsets=[0, 4])
    elif change == "overlap":
        header["y"] = header["x"].copy()
    elif change == "wrong_dtype":
        header["x"]["dtype"] = "unknown"
    elif change == "shape":
        header["x"]["shape"] = [0, -1]
    elif change == "metadata":
        header["__metadata__"] = {"bad": 1}
    raw = json.dumps(header).encode()
    size = len(raw) if change != "length" else len(raw) + 10
    runtime.folders.path.write_bytes(size.to_bytes(8, "little") + raw + b"abc")
    monkeypatch.setattr(runtime.torch, "frombuffer", lambda *_: pytest.fail("invalid tensor read"))
    with pytest.raises(ValueError):
        load(target_fields(runtime.folders))
    assert not runtime.calls


def test_old_inspect_v1_does_not_promise_loading():
    async def legacy(request):
        return web.json_response({"version": 1, "items": [], "capabilities": {}, "supported": True})

    app = web.Application()
    app.router.add_get("/anima/resources/inspect", legacy)

    async def run(client):
        assert (await client.resource_inspection())["supported"]
        assert not (await client.model_load_capability())["supported"]
        with pytest.raises(ComfyError):
            await client.prepare_model_load("main.safetensors", "v2:" + "a" * 64)

    asyncio.run(with_client(app, run))


def target_fields(folders):
    return {"unet_name": folders.name, "fingerprint": folders.fingerprint,
            "sha256": hashlib.sha256(folders.path.read_bytes()).hexdigest(), "weight_dtype": "default"}


def load(fields):
    node = atelier_resources.NODE_CLASS_MAPPINGS[LOADER]()
    return getattr(node, node.FUNCTION)(**fields)[0]


def check(source, fields, attempt="attempt-1"):
    node = atelier_resources.NODE_CLASS_MAPPINGS[CHECK]()
    return getattr(node, node.FUNCTION)(source=source, **fields, attempt_id=attempt)


def test_cold_load_hashes_actual_bytes_and_keeps_model_options(runtime):
    fields = {**target_fields(runtime.folders), "weight_dtype": "fp8_e4m3fn_fast"}
    source = load(fields)
    result = check(source, fields)
    assert bytes(result["result"][0].buffer) == b"abc"
    assert runtime.calls == [({"dtype": "fp8", "fp8_optimizations": True}, {"kind": "fixture"})]


def test_wrong_digest_ambiguous_file_and_file_swap_never_reach_reader(runtime):
    folders = runtime.folders
    fields = target_fields(folders)
    with pytest.raises(ValueError, match="摘要"):
        load({**fields, "sha256": "b" * 64})
    other = folders.roots[1] / folders.name
    other.parent.mkdir()
    other.write_bytes(tiny())
    with pytest.raises(ValueError, match="唯一"):
        load(fields)
    other.write_bytes(tiny(b"xyz"))
    os.replace(other, folders.path)
    with pytest.raises(ValueError, match="变更|变化|替换"):
        load(fields)
    assert runtime.calls == []


def test_preflight_and_dispatch_require_live_capability_and_the_matching_check(runtime):
    from anima_webui.comfy_extension.atelier_resources.model_protocol import ModelTarget
    from anima_webui.resource_service import ResourceService

    settings = settings_for("anima", "single")
    template = WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")
    target = ModelTarget(settings["model_name"], runtime.folders.fingerprint, "b" * 64)
    attempt = target.for_attempt("attempt-one")
    options = dict(resolved_prompt_full="apple", execution_nonce=11, resolved_resources=True)

    async def verify(supported=True, submission=None, missing=None):
        async def capability():
            return {"supported": supported}

        async def schemas(classes):
            return {kind: {} for kind in classes if kind != missing}

        service = ResourceService(SimpleNamespace(model_load_capability=capability, workflow_schemas=schemas), None)
        result = {"effective_settings": settings, "issues": []}
        await service.verify_workflow(template, result, {}, submission=submission, model_load=attempt)
        return result["ready"]

    native = template.submission(settings, 42, 23, "prefix", "client", 1, **options)
    bound = template.submission(settings, 42, 23, "prefix", "client", 1, model_load=attempt, **options)
    stale = template.submission(settings, 42, 23, "prefix", "client", 1,
                                model_load=target.for_attempt("other"), **options)
    assert asyncio.run(verify())
    assert asyncio.run(verify(submission=bound))
    assert not asyncio.run(verify(submission=native))
    assert not asyncio.run(verify(submission=stale))
    for submission in (bound, None):
        assert not asyncio.run(verify(False, submission))
        for missing in (LOADER, CHECK):
            assert not asyncio.run(verify(submission=submission, missing=missing))


def test_verified_object_is_not_reopened_during_load(runtime, monkeypatch):
    folders = runtime.folders
    fields = target_fields(folders)
    replacement = folders.roots[1] / "new.safetensors"
    replacement.write_bytes(tiny(b"bad"))
    seen = []

    def swap_then_read(buffer, dtype):
        # Windows denies overwriting a mapped destination in one operation.
        folders.path.rename(folders.path.with_name("moved.safetensors"))
        os.replace(replacement, folders.path)
        seen.append(bytes(buffer))
        return Tensor(buffer, dtype)

    monkeypatch.setattr(runtime.torch, "frombuffer", swap_then_read)
    with pytest.raises(ValueError, match="变更|变化|替换"):
        check(load(fields), fields)
    assert seen == [b"abc"]


@pytest.mark.parametrize("version,profile", [(2, "anima"), (3, "krea2"), (4, "anima"), (5, "moss_image")])
@pytest.mark.parametrize("bench", ["single", "random"])
def test_api_png_and_editable_graph_agree_with_independent_seedvr2(runtime, version, profile, bench):
    from anima_webui.comfy_extension.atelier_resources.model_protocol import ModelTarget
    settings = settings_for(profile, bench, "dual_sampler")
    settings["pipeline_version"] = version
    settings["upscalers"]["seedvr2"]["enabled"] = True
    template = WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")
    target = ModelTarget(settings["model_name"], runtime.folders.fingerprint, "a" * 64)
    options = dict(resolved_prompt_full="apple", execution_nonce=11, resolved_resources=True)
    native = template.submission(settings, 42, 23, "prefix", "client", 1, **options)
    attempt = target.for_attempt("attempt-1")
    payload = template.submission(settings, 42, 23, "prefix", "client", 1, model_load=attempt, **options)
    graph = payload["prompt"]
    assert graph[main_model_loader(graph)]["class_type"] == LOADER
    assert main_model_loader(template.preview_graph(settings, model_load=attempt)) == main_model_loader(graph)
    png = payload["extra_data"]["extra_pnginfo"]
    assert png["workflow"]["extra"]["pipeline"]["api_prompt"] == graph
    assert {node["type"] for node in png["workflow"]["nodes"]} >= {LOADER, CHECK, "UNETLoader"}
    assert submission_issues(payload, settings, {}) == []
    old_graph = native["prompt"]
    old_main = main_model_loader(old_graph)
    for key, node in old_graph.items():
        if key != old_main:
            assert graph[key] == node
    assert any(node["class_type"] == "UNETLoader" for node in graph.values())
    with pytest.raises(WorkflowError):
        template.preview_graph({**settings, "model_name": "wrong.safetensors"}, model_load=attempt)
    broken = copy.deepcopy(payload)
    broken["prompt"][old_main]["inputs"]["sha256"] = "0" * 64
    assert any(i["code"] == "main_model" for i in submission_issues(broken, settings, {}))
