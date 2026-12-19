"""Tiny generated tensors and the real extension routes. No GPU, external files or PyTorch."""
import asyncio
import copy
import hashlib
import json
import os
import importlib.util
from concurrent.futures import ThreadPoolExecutor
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
    monkeypatch.delenv("ATELIER_MODEL_SCRATCH_DIR", raising=False)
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


def routes(monkeypatch, handlers=None):
    table = web.RouteTableDef()
    handlers = [] if handlers is None else handlers
    server = SimpleNamespace(instance=SimpleNamespace(
        routes=table, on_prompt_handlers=handlers, add_on_prompt_handler=handlers.append))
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


def install_extension(monkeypatch, host):
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(PromptServer=SimpleNamespace(instance=host)))
    name = "ComfyUI-Atelier-Resources"
    spec = importlib.util.spec_from_file_location(name, atelier_resources.__file__)
    node_package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, node_package)
    spec.loader.exec_module(node_package)
    sys.modules["nodes"].NODE_CLASS_MAPPINGS = node_package.NODE_CLASS_MAPPINGS
    return node_package


def test_standalone_install_registers_both_protocols(runtime, monkeypatch):
    handlers = []
    host = SimpleNamespace(routes=web.RouteTableDef(), on_prompt_handlers=handlers,
                           add_on_prompt_handler=handlers.append)
    node_package = install_extension(monkeypatch, host)
    assert len(handlers) == 1
    assert set(node_package.NODE_CLASS_MAPPINGS) >= {CHECK, LOADER}
    assert {route.path for route in host.routes} >= {
        "/anima/resources/inspect", "/anima/model-load", "/anima/model-load/target", "/anima/memory/cleanup",
    }
    endpoints = {route.path: route.handler for route in host.routes}
    assert json.loads(asyncio.run(endpoints["/anima/model-load"](None)).text)["supported"] is True
    handlers.clear()
    assert json.loads(asyncio.run(endpoints["/anima/model-load"](None)).text)["supported"] is False
    assert asyncio.run(endpoints["/anima/model-load/target"](None)).status == 501


@pytest.mark.parametrize("hook", ["missing", "ignored", "unavailable", "partial"])
def test_install_without_prompt_guard_preserves_inspection_but_cannot_verify(runtime, monkeypatch, hook):
    def unavailable(handler):
        if hook == "partial":
            host.on_prompt_handlers.append(handler)
        raise RuntimeError("prompt handlers unsupported")

    host = SimpleNamespace(routes=web.RouteTableDef(), on_prompt_handlers=[])
    if hook != "missing":
        host.add_on_prompt_handler = (lambda handler: None) if hook == "ignored" else unavailable
    package = install_extension(monkeypatch, host)
    assert not {CHECK, LOADER}.intersection(package.NODE_CLASS_MAPPINGS)
    handlers = {route.path: route.handler for route in host.routes}
    assert "/anima/resources/inspect" in handlers
    assert "/anima/memory/cleanup" in handlers
    assert json.loads(asyncio.run(handlers["/anima/model-load"](None)).text)["supported"] is False
    assert asyncio.run(handlers["/anima/model-load/target"](None)).status == 501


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


def test_cold_only_extension_is_not_accepted_for_cached_attempts():
    async def old(request):
        return web.json_response({"version": 1, "supported": True, "loader": LOADER, "check": CHECK, "scope": "cold"})

    app = web.Application()
    app.router.add_get("/anima/model-load", old)

    async def run(client):
        assert not (await client.model_load_capability())["supported"]
        with pytest.raises(ComfyError, match="核验能力"):
            await client.prepare_model_load("main.safetensors", "v2:" + "a" * 64)

    asyncio.run(with_client(app, run))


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


def signature(kind, values):
    node = atelier_resources.NODE_CLASS_MAPPINGS[kind]
    return node.IS_CHANGED(**values)


def count_hashes(monkeypatch):
    called = []
    native = hashlib.file_digest

    def counted(stream, algorithm):
        called.append(algorithm)
        return native(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", counted)
    return called


def test_source_is_protected_and_read_views_are_private(runtime):
    folders = runtime.folders
    source = load(target_fields(folders))
    if os.name == "nt":
        with pytest.raises(PermissionError):
            with folders.path.open("r+b"):
                pytest.fail("writing through a second handle must be denied")
    else:
        import fcntl
        descriptor = source.proof.stream.fileno()
        sealed = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL
        assert fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) & sealed == sealed
        with pytest.raises(OSError):
            os.write(descriptor, b"bad")
    source.model.buffer[:] = b"xyz"
    second_view, _ = source.proof.state_dict(runtime.torch)
    assert bytes(second_view["weight"].buffer) == b"abc"
    assert folders.path.read_bytes() == tiny()


def _private_disk(monkeypatch, path):
    path.mkdir()
    monkeypatch.setenv("ATELIER_MODEL_SCRATCH_DIR", str(path))
    return path


@pytest.mark.skipif(os.name != "nt", reason="Windows private tensor storage")
def test_disk_weights_stay_private_across_sampling_reloads_and_eviction(runtime, monkeypatch, tmp_path):
    directory = _private_disk(monkeypatch, tmp_path / "private")
    folders = runtime.folders
    fields = target_fields(folders)
    calls = count_hashes(monkeypatch)
    source = load(fields)
    scratch, = directory.iterdir()
    assert scratch.stat().st_size == folders.path.stat().st_size
    assert "main" not in scratch.name
    for path, mode in ((scratch, "rb"), (scratch, "r+b"), (folders.path, "r+b")):
        with pytest.raises(PermissionError):
            with path.open(mode):
                pytest.fail("another handle accessed a private model buffer")
    assert check(source, fields)["result"][0] is source.model
    assert check(source, fields, "another-attempt")["result"][0] is source.model
    assert list(directory.iterdir()) == [scratch]
    assert calls == ["sha256", "sha256"]  # once per protected object, never on a warm check
    source.model.buffer[:] = b"xyz"
    fresh, _ = source.proof.state_dict(runtime.torch)
    assert bytes(fresh["weight"].buffer) == b"abc"
    assert folders.path.read_bytes() == tiny()
    assert len(list(directory.iterdir())) == 2
    folders.path.rename(folders.path.with_name("moved.safetensors"))
    folders.path.write_bytes(tiny(b"bad"))
    with pytest.raises(ValueError, match="变化"):
        check(source, fields, "new-attempt")
    assert bytes(fresh["weight"].buffer) == b"abc"
    fresh["weight"].buffer.release()
    source.model.buffer.release()
    assert not list(directory.iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows private tensor storage")
@pytest.mark.parametrize("failure", ["relative", "absent", "full", "corrupt", "interrupted"])
def test_bad_disk_storage_never_reaches_the_model_or_changes_the_source(runtime, monkeypatch, tmp_path, failure):
    import shutil

    directory = _private_disk(monkeypatch, tmp_path / "private")
    decoy = directory / "keep.bin"
    decoy.write_bytes(b"untouched")
    original = shutil.copyfileobj

    def write_bad(source, target, length=0):
        if failure == "interrupted":
            target.write(b"partial")
            raise OSError("device unavailable")
        original(source, target, length)
        target.seek(-1, 2)
        target.write(b"!")

    if failure == "absent":
        monkeypatch.setenv("ATELIER_MODEL_SCRATCH_DIR", str(directory / "absent"))
    elif failure == "relative":
        monkeypatch.setenv("ATELIER_MODEL_SCRATCH_DIR", "relative")
    elif failure == "full":
        monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    else:
        monkeypatch.setattr(shutil, "copyfileobj", write_bad)
    with pytest.raises(ValueError, match="临时"):
        load(target_fields(runtime.folders))
    assert runtime.calls == []
    assert list(directory.iterdir()) == [decoy]
    assert decoy.read_bytes() == b"untouched"
    assert runtime.folders.path.read_bytes() == tiny()


@pytest.mark.skipif(os.name != "nt", reason="Windows private tensor storage")
def test_invalid_layout_releases_disk_storage_even_when_traceback_is_retained(runtime, monkeypatch, tmp_path):
    directory = _private_disk(monkeypatch, tmp_path / "private")
    runtime.folders.path.write_bytes(tiny().replace(b'"U8"', b'"??"'))
    hashes = count_hashes(monkeypatch)
    with pytest.raises(ValueError, match="张量类型") as failure:
        load(target_fields(runtime.folders))
    assert failure.traceback and not runtime.calls
    assert not list(directory.iterdir())
    assert hashes == ["sha256"]


@pytest.mark.skipif(os.name != "nt", reason="Windows private tensor storage")
def test_opened_scratch_file_must_still_be_in_the_requested_directory(runtime, monkeypatch, tmp_path):
    from anima_webui.comfy_extension.atelier_resources import inspection_cache

    directory = _private_disk(monkeypatch, tmp_path / "private")
    redirected = tmp_path / "other"
    redirected.mkdir()
    open_file = inspection_cache._open
    requests = []

    def redirect(name, access, share, security, create, flags, template):
        if create == 1 and share == 0:
            requests.append(name)
            name = str(redirected / Path(name).name)
        return open_file(name, access, share, security, create, flags, template)

    monkeypatch.setattr(inspection_cache, "_open", redirect)
    hashes = count_hashes(monkeypatch)
    with pytest.raises(ValueError, match="临时"):
        load(target_fields(runtime.folders))
    assert requests and hashes == ["sha256"]
    assert not list(directory.iterdir()) and not list(redirected.iterdir())
    assert not runtime.calls


@pytest.mark.skipif(os.name != "nt", reason="Windows private tensor storage")
def test_abrupt_windows_process_exit_releases_the_disk_buffer(runtime, monkeypatch, tmp_path):
    import subprocess

    directory = _private_disk(monkeypatch, tmp_path / "private")
    child = """
import hashlib, os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from atelier_resources.model_source import _WeightMap
path, directory = map(Path, sys.argv[2:])
proof = SimpleNamespace(stream=path.open("rb"), target=SimpleNamespace(sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
view = _WeightMap(proof)
assert len(list(directory.iterdir())) == 1
assert view[-3:] == b"abc"
os._exit(17)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", child, Path(atelier_resources.__file__).parents[1],
                             runtime.folders.path, directory], cwd=tmp_path, timeout=30)
    assert result.returncode == 17
    assert not list(directory.iterdir())
    assert runtime.folders.path.read_bytes() == tiny()


def test_concurrent_verification_hashes_once_then_releases_abandoned_reservation(runtime, monkeypatch):
    from anima_webui.comfy_extension.atelier_resources.model_cache import Sources

    hashes = count_hashes(monkeypatch)
    folders = runtime.folders
    sources = Sources()
    with ThreadPoolExecutor(max_workers=4) as pool:
        calls = [pool.submit(sources.prepare, folders, folders.name, folders.fingerprint) for _ in range(8)]
        assert len({call.result() for call in calls}) == 1
    assert len(hashes) == 1
    revision = sources.pending.revision
    sources.expire("other")
    assert sources.pending.revision == revision
    sources.expire(revision)
    assert sources.pending is sources.timer is None
    assert sources.get(folders.name, folders.fingerprint).revision != revision


def test_protected_reloads_and_lazy_reads_never_resolve_a_new_file(runtime, monkeypatch):
    folders = runtime.folders
    fields = target_fields(folders)
    calls = count_hashes(monkeypatch)

    def build(state_dict, **kwargs):
        return SimpleNamespace(cached_patcher_init=None, tensor=state_dict["weight"], options=kwargs)

    monkeypatch.setattr(runtime.sd, "load_diffusion_model_state_dict", build)
    source = load(fields)
    model = check(source, fields)["result"][0]
    rebuild, args = model.cached_patcher_init
    delegate = rebuild(*args, disable_dynamic=True)
    assert delegate.options["disable_dynamic"]
    model.cached_patcher_init = (object(), ("other",))
    with pytest.raises(ValueError, match="延迟"):
        check(source, fields)
    model.cached_patcher_init = (rebuild, args)
    assert len(calls) == 1
    folders.path.rename(folders.path.with_name("previous.safetensors"))
    folders.path.write_bytes(tiny(b"bad"))
    assert bytes(model.tensor.buffer) == bytes(delegate.tensor.buffer) == b"abc"
    with pytest.raises(ValueError, match="变化"):
        rebuild(*args)
    with pytest.raises(ValueError, match="变化"):
        check(source, fields, "attempt-2")


def test_stale_or_unproven_cache_is_unusable_and_recovery_rehashes(runtime, monkeypatch):
    from dataclasses import replace

    fields = target_fields(runtime.folders)
    hashes = count_hashes(monkeypatch)
    nonce = signature(LOADER, fields)
    source = load(fields)
    assert signature(LOADER, fields) == nonce
    assert signature(CHECK, fields) != signature(CHECK, fields)
    for wrong in (object(), None, replace(source, model=object())):
        with pytest.raises(ValueError):
            check(wrong, fields)
    with pytest.raises(ValueError):
        check(source, {**fields, "weight_dtype": "fp8_e5m2"})
    with pytest.raises(ValueError):
        check(source, {**fields, "sha256": "f" * 64})
    source.proof.stream.close()
    with pytest.raises(ValueError):
        check(source, fields)
    assert signature(LOADER, fields) != nonce
    renewed = load(fields)
    assert bytes(check(renewed, fields, "second")["result"][0].buffer) == b"abc"
    assert len(runtime.calls) == len(hashes) == 2
    with pytest.raises(ValueError):
        check(source, fields)
    dtype = {**fields, "weight_dtype": "fp8_e5m2"}
    changed = load(dtype)
    assert check(changed, dtype, "third")["result"][0] is not renewed.model
    assert runtime.calls[-1][0] == {"dtype": "e5m2"}
    assert len(runtime.calls) == 3 and len(hashes) == 2


def test_attempt_gate_blocks_ambiguous_and_replaced_objects_on_a_hot_cache(runtime):
    folders = runtime.folders
    fields = target_fields(folders)
    source = load(fields)
    samples = []

    def sample_once(attempt):
        model = check(source, fields, attempt)["result"][0]
        samples.append(bytes(model.buffer))

    sample_once("one")
    other = folders.roots[1] / folders.name
    other.parent.mkdir()
    other.write_bytes(tiny(b"new"))
    with pytest.raises(ValueError, match="唯一"):
        sample_once("two")
    folders.path.rename(folders.path.with_name("previous.safetensors"))
    other.rename(folders.path)
    with pytest.raises(ValueError, match="变化"):
        sample_once("three")
    assert samples == [b"abc"]


def test_raw_png_resubmission_checks_again_without_discarding_the_hot_loader(runtime, monkeypatch):
    handlers = []
    routes(monkeypatch, handlers)
    fields = target_fields(runtime.folders)
    gate = {"source": ["loader", 0], **fields, "attempt_id": "same-attempt"}
    source = load(fields)
    check(source, fields, gate["attempt_id"])
    # Comfy writes these runtime values into the PNG prompt and trusts them
    # before calling IS_CHANGED on an API resubmission, even after a seed edit.
    old_loader = [signature(LOADER, fields)]
    old_check = [signature(CHECK, gate)]
    request = {"prompt": {
        "other": {"class_type": "UNETLoader", "inputs": {}, "is_changed": ["keep"]},
        "loader": {"class_type": LOADER, "inputs": fields, "is_changed": old_loader},
        "check": {"class_type": CHECK, "inputs": gate, "is_changed": old_check},
        "sample": {"class_type": "KSampler", "inputs": {"seed": 42, "model": ["check", 0]}},
    }, "extra_data": {"extra_pnginfo": {"workflow": {"is_changed": "keep"}}}}
    expected = copy.deepcopy(request)
    for key in ("loader", "check"):
        del expected["prompt"][key]["is_changed"]
    for handler in handlers:
        request = handler(request)
    assert request == expected
    assert [signature(LOADER, fields)] == old_loader
    assert [signature(CHECK, gate)] != old_check
    runtime.folders.path.rename(runtime.folders.path.with_name("old.safetensors"))
    runtime.folders.path.write_bytes(tiny(b"new"))
    with pytest.raises(ValueError, match="变化"):
        check(source, fields, gate["attempt_id"])
    assert len(runtime.calls) == 1


def test_preprocessing_preserves_other_prompts_and_skips_malformed_entries(runtime, monkeypatch):
    handlers = []
    routes(monkeypatch, handlers)
    guard, = handlers
    for request in (None, [], {}, {"prompt": None}, {"prompt": {"x": {"class_type": "UNETLoader",
                                                                    "is_changed": ["untouched"]}}}):
        old = copy.deepcopy(request)
        assert guard(request) == old
    request = {"prompt": {"bad": [], "unknown": {"class_type": []},
                          "check": {"class_type": CHECK, "is_changed": False}}}
    assert guard(request)["prompt"]["check"] == {"class_type": CHECK}


def test_http_cold_then_cached_attempts_yield_checked_receipts_and_keep_seeds(runtime, monkeypatch):
    from anima_webui.model_load import model_load_receipt

    app = routes(monkeypatch)
    settings = settings_for("anima", "random")
    folders = runtime.folders
    settings["model_name"] = folders.name
    template = WorkflowTemplates.load(Path(__file__).resolve().parents[1] / "templates")
    hashes = count_hashes(monkeypatch)
    weights, entries, samples, checks = {}, {}, [], []

    async def submit(request):
        graph = (await request.json())["prompt"]
        source_id = main_model_loader(graph)
        gate_id = next(k for k, v in graph.items() if v["class_type"] == CHECK)
        output_id = next(k for k, v in graph.items() if v["class_type"] == "SaveImage")
        fields = graph[source_id]["inputs"]
        key = (signature(LOADER, fields), tuple(sorted(fields.items())))
        if key not in weights:
            weights[key] = load(fields)
        attempt_id = graph[gate_id]["inputs"]["attempt_id"]
        checks.append(attempt_id)
        result = check(weights[key], fields, attempt_id)
        samples.append(bytes(result["result"][0].buffer))
        prompt_id = f"prompt-{len(samples)}"
        entries[prompt_id] = {
            "prompt": [1, prompt_id, graph, {}, [output_id]],
            "outputs": {gate_id: result["ui"], output_id: {"images": [{"filename": prompt_id + ".png",
                                                                     "type": "output", "subfolder": ""}]}},
            "status": {"completed": True, "status_str": "success"},
        }
        return web.json_response({"prompt_id": prompt_id})

    async def history(request):
        prompt_id = request.match_info["prompt_id"]
        return web.json_response({prompt_id: entries[prompt_id]})

    app.router.add_post("/prompt", submit)
    app.router.add_get("/history/{prompt_id}", history)

    async def run(client):
        assert (await client.model_load_capability())["scope"] == "attempt"
        receipts = []
        for index, attempt_id in enumerate(("one", "two")):
            target = await client.prepare_model_load(folders.name, folders.fingerprint)
            payload = template.submission(settings, 42, 23, "prefix", "client", 1, resolved_prompt_full="apple",
                                          execution_nonce=101 + index, resolved_resources=True,
                                          model_load=target.for_attempt(attempt_id))
            extra = payload["extra_data"]["extra_pnginfo"]
            assert extra["workflow"]["extra"]["pipeline"]["execution_nonce"] == 101 + index
            assert extra["anima_random_webui"]["sample_seed"] == 42
            assert extra["anima_random_webui"]["prompt_seed"] == 23
            prompt_id = await client.submit(payload)
            entry = await client.wait_for_history(prompt_id)
            receipt = model_load_receipt(payload, entry, prompt_id)
            assert receipt.attempt == target.for_attempt(attempt_id)
            receipts.append(receipt)
        assert receipts[0].source_id == receipts[1].source_id
        assert samples == [b"abc", b"abc"] and checks == ["one", "two"]
        assert len(hashes) == len(runtime.calls) == 1
        assert len(weights) == 1
        gate = next(k for k, v in payload["prompt"].items() if v["class_type"] == CHECK)
        for mutation in ("id", "status", "attempt", "source", "dtype", "sha", "stale", "wire",
                         "missing", "duplicate", "cached", "preview", "unrelated", "scope", "wire_type"):
            wrong = copy.deepcopy(entry)
            record = wrong["outputs"][gate]["atelier_model_load"][0]
            if mutation == "id":
                wrong["prompt"][1] = "other"
            elif mutation == "status":
                wrong["status"]["completed"] = False
            elif mutation == "attempt":
                record["attempt_id"] = "one"
            elif mutation == "source":
                record.pop("source_id")
            elif mutation == "dtype":
                record["weight_dtype"] = "fp8_e5m2"
            elif mutation == "sha":
                record["sha256"] = "e" * 64
            elif mutation == "stale":
                wrong["outputs"][gate] = entries["prompt-1"]["outputs"][gate]
            elif mutation == "wire":
                wrong["prompt"][2][gate]["inputs"]["source"] = ["other", 0]
            elif mutation == "wire_type":
                wrong["prompt"][2][gate]["inputs"]["source"][1] = False
                with pytest.raises(WorkflowError):
                    main_model_loader(wrong["prompt"][2])
            elif mutation == "missing":
                wrong["outputs"].pop(gate)
            elif mutation == "duplicate":
                wrong["outputs"]["other"] = wrong["outputs"][gate]
            elif mutation == "cached":
                wrong["status"]["messages"] = [["execution_cached", {"nodes": [gate]}]]
            elif mutation == "preview":
                images = next(v["images"] for v in wrong["outputs"].values() if "images" in v)
                images[0]["type"] = "temp"
            elif mutation == "unrelated":
                key = next(k for k, value in wrong["outputs"].items() if "images" in value)
                wrong["outputs"]["other"] = wrong["outputs"].pop(key)
            elif mutation == "scope":
                record["scope"] = "cold"
            with pytest.raises(ValueError):
                model_load_receipt(payload, wrong, prompt_id)

    asyncio.run(with_client(app, run))
