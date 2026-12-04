import hashlib
import json
from math import prod
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from anima_webui.comfy_extension.atelier_resources import inspection_cache, inspector
from anima_webui.comfy_extension.atelier_resources.lora_detection import detect_lora


@pytest.fixture(autouse=True)
def close_test_caches(tmp_path):
    yield
    for path in list(inspection_cache._stores):
        if path is not None and path.is_relative_to(tmp_path):
            inspection_cache._stores.pop(path).close()


def adapter(*modules, suffixes=("lora_A", "lora_B"), metadata=None):
    header = {"__metadata__": metadata or {}}
    for key, inputs, outputs in modules:
        for side, shape in zip(suffixes, ([2, inputs], [outputs, 2])):
            header[f"{key}.{side}.weight"] = {"shape": shape}
    return header


def write_tensors(path, header):
    offset = 0
    for key, tensor in header.items():
        if key == "__metadata__":
            continue
        end = offset + 2 * prod(tensor["shape"])
        tensor.update(dtype="F16", data_offsets=[offset, end])
        offset = end
    data = json.dumps(header).encode()
    path.write_bytes(len(data).to_bytes(8, "little") + data + bytes(offset))


def folders(root, cache=None, extra=()):
    return SimpleNamespace(
        get_user_directory=lambda: cache or root / "user",
        get_folder_paths=lambda kind: [root, *extra],
        get_filename_list=lambda kind: ["sample.safetensors"] if kind == "loras" else [],
        get_full_path=lambda kind, name: str(root / name))


@pytest.mark.parametrize("family,modules,suffixes", [
    ("krea2", [("diffusion_model.blocks.3.attn.gate", 6144, 6144),
               ("diffusion_model.blocks.3.attn.wk", 6144, 1536)], ("lora_A", "lora_B")),
    ("krea2", [("transformer.text_fusion.layerwise_blocks.1.attn.to_gate", 2560, 2560),
               ("transformer.text_fusion.layerwise_blocks.1.attn.to_k", 2560, 2560)], ("lora_A", "lora_B")),
    ("moss_image", [("lora_unet_layers_0_proj_ffn_up_gate", 3072, 16384),
                    ("lora_unet_layers_0_proj_ffn_down", 8192, 3072)], ("lora_down", "lora_up")),
    ("moss_image", [("diffusion_model.layers.0.proj.qkv", 3072, 9216),
                    ("diffusion_model.layers.0.proj.ffn_up_gate", 3072, 16384)], ("lora_A.default", "lora_B.default")),
    ("anima", [("diffusion_model.llm_adapter.blocks.0.cross_attn.k_proj", 1024, 1024),
               ("diffusion_model.llm_adapter.blocks.0.cross_attn.q_proj", 1024, 1024)], ("lora_A", "lora_B")),
    ("flux1", [("double_blocks.0.img_attn.qkv", 3072, 9216),
               ("double_blocks.0.txt_attn.qkv", 3072, 9216)], ("lora_down", "lora_up")),
])
def test_structural_detectors_require_modules_and_shapes(family, modules, suffixes):
    header = adapter(*modules, suffixes=suffixes, metadata={"base_model": "anima"})
    result = detect_lora(header)
    assert result["architecture"] == family
    assert result["structural_status"] == ("incompatible" if family == "flux1" else "recognized")
    assert len(result["evidence"]) >= 2
    changed = [(key, inputs + 1, outputs) for key, inputs, outputs in modules]
    assert detect_lora(adapter(*changed, suffixes=suffixes))["classification_status"] == "unknown"


def test_shared_cosmos_keys_and_ambiguous_metadata():
    header = adapter(("lora_unet_blocks_0_cross_attn_k_proj", 1024, 2048))
    assert detect_lora(header)["classification_status"] == "unknown"
    header["__metadata__"] = {"ss_base_model_version": "anima", "modelspec.architecture": "stable-diffusion-v1/lora"}
    assert detect_lora(header)["architecture"] == "anima"
    assert detect_lora(header)["structural_status"] == "unknown"
    header["__metadata__"]["base_model"] = "krea/Krea-2-Turbo"
    result = detect_lora(header)
    assert result["classification_status"] == "unknown" and result["conflict"]


def test_wrong_target_dimensions_exclude_only_proven_family_even_with_declarations(tmp_path):
    path = tmp_path / "sample.safetensors"
    known_targets = (("blocks.3.attn.gate", 6144, 6144), ("blocks.3.attn.wk", 6144, 1535))
    sidecar = Path(str(path) + ".rgthree-info.json")
    write_tensors(path, adapter(*known_targets, metadata={"ss_base_model_version": "krea2"}))
    sidecar.write_text('{"baseModel": "Krea 2"}')
    item = inspector.inspect_lora_files(folders(tmp_path))[0]
    assert item["architecture"] is None and item["classification_status"] == "unknown"
    assert item["incompatible_roles"] == ["krea2.lora"]
    assert "维度" in item["classification_reason"] and "rgthree.baseModel=Krea 2" in item["classification_reason"]
    assert any("6144→1535" in detail and "6144→1536" in detail for detail in item["evidence"])
    # A lone wk target is too generic to constrain a manual selection.
    sparse = detect_lora(adapter(known_targets[1]))
    assert sparse["incompatible_roles"] == [] and sparse["classification_status"] == "unknown"


def test_strong_anima_signature_surfaces_header_and_rgthree_disagreement(tmp_path):
    path = tmp_path / "sample.safetensors"
    write_tensors(path, adapter(("llm_adapter.blocks.0.cross_attn.k_proj", 1024, 1024),
                                ("llm_adapter.blocks.0.cross_attn.q_proj", 1024, 1024),
                                metadata={"ss_base_model_version": "sd_v1"}))
    Path(str(path) + ".rgthree-info.json").write_text('{"baseModel": "MOSS-Image"}')
    item = inspector.inspect_lora_files(folders(tmp_path))[0]
    assert item["classification_status"] == "recognized" and item["architecture"] == "anima"
    assert "ss_base_model_version=sd_v1" in item["classification_reason"]
    assert "rgthree.baseModel=MOSS-Image" in item["classification_reason"]


def test_wrong_lora_rank_and_complete_checkpoint_remain_blocked(tmp_path):
    path = tmp_path / "sample.safetensors"
    host = folders(tmp_path)
    bad = adapter(("linear", 3, 5), metadata={"base_model": "Anima"})
    bad["linear.lora_B.weight"]["shape"] = [5, 4]
    write_tensors(path, bad)
    sidecar = Path(str(path) + ".rgthree-info.json")
    sidecar.write_text('{"baseModel": "Krea 2"}')
    item = inspector.inspect_lora_files(host)[0]
    assert item["status"] == "invalid" and item["structural_status"] == "invalid"
    write_tensors(path, {"input_blocks.0.0.weight": {"shape": [2, 2]}})
    item = inspector.inspect_lora_files(host)[0]
    assert item["classification_status"] == "unsupported" and item["structural_status"] == "incompatible"


def test_cache_reopens_recovers_from_corruption_and_sha_is_lazy(tmp_path, monkeypatch):
    file = tmp_path / "sample.safetensors"
    write_tensors(file, adapter(("linear", 2, 2)))
    host = folders(tmp_path)
    calls = []
    read = inspector.read_header
    digest = hashlib.file_digest
    def count_read(path):
        calls.append("header")
        return read(path)
    def count_sha(*args):
        calls.append("sha")
        return digest(*args)
    monkeypatch.setattr(inspector, "read_header", count_read)
    monkeypatch.setattr(hashlib, "file_digest", count_sha)
    first = inspector.inspect_lora_files(host)[0]
    assert first["sha256"] == "" and calls == ["header"]
    expected = hashlib.sha256(file.read_bytes()).hexdigest()
    assert inspector.lora_sha256(host, file.name, first["fingerprint"])["sha256"] == expected
    store = inspection_cache.cache_for(host)
    store.close()
    monkeypatch.setattr(inspection_cache, "_stores", {})
    assert inspector.inspect_lora_files(host)[0]["sha256"] == expected
    assert inspector.lora_sha256(host, file.name, first["fingerprint"])["sha256"] == expected
    assert calls == ["header", "sha"]
    store = inspection_cache.cache_for(host)
    store.close()
    store.database.write_bytes(b"corrupt sqlite cache")
    assert inspector.inspect_lora_files(host)[0]["fingerprint"] == first["fingerprint"]
    assert calls == ["header", "sha", "header"]
    store.close()


def test_replacement_same_size_mtime_and_header_invalidates_hash_and_identity(tmp_path):
    file = tmp_path / "sample.safetensors"
    write_tensors(file, adapter(("linear", 2, 2)))
    host = folders(tmp_path)
    first = inspector.inspect_lora_files(host)[0]
    previous = inspector.lora_sha256(host, file.name, first["fingerprint"])
    stat = file.stat()
    with file.open("r+b") as fp:
        fp.seek(-1, 2)
        fp.write(b"x")
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    current = inspector.inspect_lora_files(host)[0]
    assert current["fingerprint"] != first["fingerprint"]
    assert current["sha256"] == ""
    with pytest.raises(ValueError):
        inspector.lora_sha256(host, file.name, first["fingerprint"])
    assert inspector.lora_sha256(host, file.name, current["fingerprint"])["sha256"] != previous["sha256"]


def test_rgthree_companion_edits_failures_and_replacement_are_isolated(tmp_path, monkeypatch):
    file = tmp_path / "sample.safetensors"
    write_tensors(file, adapter(("linear", 2, 2)))
    sidecar = Path(str(file) + ".rgthree-info.json")
    host = folders(tmp_path)
    data = {"name": "测试", "baseModel": "Anima", "trainedWords": [
        {"word": "train-tag", "metadata": True, "count": 1000}, {"word": "A", "user": True},
        {"word": "B", "civitai": True}], "triggerWords": ["a", "C"]}
    sidecar.write_text(json.dumps(data), encoding="utf8")
    item = inspector.inspect_lora_files(host)[0]
    assert item["classification_source"] == "rgthree"
    assert (item["display_name"], item["trigger_words"]) == ("测试", ["A", "B", "C"])
    assert item["sha256"] == ""
    with monkeypatch.context() as scoped:
        scoped.setattr(inspector, "read_header", lambda *_: pytest.fail("reopened model"))
        sidecar.write_text(json.dumps({**data, "name": "updated"}))
        assert inspector.inspect_lora_files(host)[0]["display_name"] == "updated"
    write_tensors(file, adapter(("linear", 3, 2)))
    item = inspector.inspect_lora_files(host)[0]
    assert item["classification_status"] == "unknown" and item["metadata_warning"]
    sidecar.write_text(json.dumps({**data, "sha256": "a" * 64}))
    assert "SHA-256" in inspector.inspect_lora_files(host)[0]["metadata_warning"]
    sidecar.write_text('{"not-valid')
    item = inspector.inspect_lora_files(host)[0]
    assert item["status"] == "available" and item["trigger_words"] == []
    sidecar.write_text(json.dumps({**data, "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}))
    assert inspector.inspect_lora_files(host)[0]["architecture"] == "anima"


def test_multiroot_duplicates_and_invalid_files(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    for directory in (tmp_path, other):
        write_tensors(directory / "sample.safetensors", adapter(("linear", 2, 2), metadata={"base_model": "Anima"}))
    host = folders(tmp_path, extra=[other])
    items = inspector.inspect_lora_files(host)
    assert len(items) == 2
    assert {item["classification_status"] for item in items} == {"ambiguous"}
    with pytest.raises(ValueError):
        inspector.lora_sha256(host, "sample.safetensors", items[0]["fingerprint"])
    (other / "sample.safetensors").unlink()
    (tmp_path / "sample.safetensors").write_bytes(b"bad")
    assert inspector.inspect_lora_files(host)[0]["classification_status"] == "invalid"
    with pytest.raises(ValueError):
        inspector.lora_sha256(host, "../sample.safetensors", items[0]["fingerprint"])


def test_resource_extension_hash_route_and_empty_version_flag(tmp_path, monkeypatch):
    import asyncio
    import sys
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from anima_webui.comfy_extension import atelier_resources
    from anima_webui.comfy_extension.atelier_resources import capabilities

    path = tmp_path / "sample.safetensors"
    write_tensors(path, adapter(("linear", 2, 2)))
    host = folders(tmp_path)
    routes = web.RouteTableDef()
    server = SimpleNamespace(instance=SimpleNamespace(routes=routes))
    monkeypatch.setitem(sys.modules, "folder_paths", host)
    monkeypatch.setitem(sys.modules, "nodes", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(PromptServer=server))
    monkeypatch.setitem(sys.modules, "comfy", SimpleNamespace(model_management=SimpleNamespace()))
    monkeypatch.setattr(capabilities, "inspect_capabilities", lambda *_: ({}, {}))
    atelier_resources.register_routes()

    async def check():
        app = web.Application()
        app.add_routes(routes)
        async with TestClient(TestServer(app)) as client:
            inventory = await (await client.get("/anima/resources/inspect")).json()
            row = inventory["lora_files"][0]
            endpoint = "/anima/resources/lora-sha256"
            body = {"name": path.name, "fingerprint": row["fingerprint"]}
            response = await client.post(endpoint, json=body)
            assert await response.json() == {**body, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            assert (await client.post(endpoint, data="{")).status == 400
            assert (await client.post(endpoint, json={**body, "fingerprint": "v2:" + "0"*64})).status == 409
            host.get_filename_list = lambda kind: [path.name] if kind == "diffusion_models" else []
            probe = (await (await client.get("/anima/resources/inspect")).json())["items"][0]
            assert probe["fingerprint"] == row["fingerprint"]
            model_body = {**body, "kind": "models"}
            verified = await client.post("/anima/resources/sha256", json=model_body)
            assert await verified.json() == {**model_body, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            model_only = await (await client.get("/anima/resources/inspect")).json()
            assert model_only["items"][0]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
            host.get_filename_list = lambda kind: []
            assert (await client.post(endpoint, json=body)).status == 404
            empty = await (await client.get("/anima/resources/inspect")).json()
            assert empty["lora_detection_version"] == 1 and empty["lora_files"] == []
    asyncio.run(check())
