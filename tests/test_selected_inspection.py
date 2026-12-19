"""A dispatch may only query actual loader choices and the files it uses."""
import asyncio
from contextlib import asynccontextmanager
import sys
from types import SimpleNamespace

from aiohttp import web
import pytest
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.comfy_extension import atelier_resources
from anima_webui.lora_binding import resolve_character_loras
from anima_webui.lora_library import LoraLibraryService
from anima_webui.resource_classification import merge_inspected_loras
from anima_webui.resource_usage import ResourceUsageStore
from anima_webui.comfy import ComfyClient, ComfyError
from anima_webui.comfy_extension.atelier_resources import capabilities
from anima_webui.comfy_extension.atelier_resources.inspector import requested_files
from anima_webui.resource_resolution import dispatch_files
from anima_webui.workflow import MAX_LORAS, default_settings_for_profile
from test_resource_capabilities import model_file

ENDPOINT = "/anima/resources/inspect-selected"


@pytest.mark.parametrize("root,names", [
    ("C:/models/loras", ["Lake.safetensors"]),
    ("/models/loras", ["lake.safetensors", "LAKE.safetensors"]),
])
def test_selected_binding_keeps_loader_spelling_and_ambiguous_matches(tmp_path, root, names):
    files = [
        {"name": name, "root": root, "file_path": f"{root}/{name}", "kind": "loras",
         "fingerprint": "v2:" + str(i) * 64, "sha256": str(i) * 64,
         "classification_status": "recognized", "classification_source": "header",
         "structural_status": "recognized", "structural_roles": ["anima.lora"], "compatible_roles": ["anima.lora"]}
        for i, name in enumerate(names, 1)
    ]

    class Loader:
        environment_id = "test"

        async def selected_inspection(self, selection):
            assert selection == {"loras": ["lake.safetensors"]}
            return {"lora_files": files}

        async def selected_metadata(self, kind, selected):
            return [], []

        async def resource_classifications(self, kind, *, refresh):
            return {"items": merge_inspected_loras(names, files, [], [root])[0]}

    library = LoraLibraryService(Loader(), None, None, None, ResourceUsageStore(tmp_path / "roles.json"))
    expected = [{"filename": "lake.safetensors", "enabled": True, "strength": 1, "sha256": "1" * 64,
                 "trigger_words": ["lake_word"]}]

    def resolve(inventory):
        actual, snapshot = resolve_character_loras(
            {"loras": []}, {"character": [{"id": "A"}]}, {"bindings": {"A": {"loras": expected}}}, inventory)
        return [item["filename"] for item in actual["loras"]], snapshot["automatic_trigger_words"]

    full = resolve(asyncio.run(library.available_bindings()))
    assert full == ((names, ["lake_word"]) if len(names) == 1 else ([], []))
    assert resolve(asyncio.run(library.available_bindings(expected))) == full


def test_candidate_bindings_larger_than_one_inspection_keep_late_eligible_entries():
    # Three legal character lists may exceed the request limit even if most
    # bindings are missing. Do not discard later candidates that can still fit.
    bound = [{"filename": f"lake{i:03}.safetensors", "enabled": True, "strength": 1, "sha256": f"{i:064x}"}
             for i in range(257)]
    selected = {"character": [{"id": key} for key in "abc"]}
    snapshot = {"bindings": {key: {"loras": bound[n:n + 128]} for key, n in zip("abc", (0, 128, 256))}}
    calls = []

    class Loader:
        environment_id = "test"

        async def selected_inspection(self, selection):
            calls.append(len(selection["loras"]))
            requested = requested_files({"version": 1, "selection": selection})
            return {"lora_files": [
                {"name": row["filename"], "root": "/models", "kind": "loras", "file_path": "/models/" + row["filename"],
                 "classification_status": "recognized", "classification_source": "header",
                 "compatible_roles": ["anima.lora"], "fingerprint": "v2:" + row["sha256"], "sha256": row["sha256"]}
                for row in bound[-MAX_LORAS:] if row["filename"] in requested["loras"]
            ]}

    service = LoraLibraryService(Loader(), None, None, None)
    current = asyncio.run(service.available_bindings(bound))
    effective, runtime = resolve_character_loras({"loras": []}, selected, snapshot, current)
    assert sum(calls) == len(bound) and max(calls) <= 256
    assert [row["filename"] for row in effective["loras"]] == [row["filename"] for row in bound[-MAX_LORAS:]]
    assert len(runtime["skipped"]) == len(bound) - MAX_LORAS


def test_face_pre_upscale_and_secondary_seed_loader_recheck_each_file_once(monkeypatch):
    settings = default_settings_for_profile("anima", "single")
    settings.update(pipeline_version=5, base_mode="normal")
    stages = settings["upscalers"]
    for stage in stages.values():
        stage["enabled"] = False
    stages["face_refine"].update(enabled=True, enable_pre_upscale=True, upscaler_model="face.pth")
    stages["seedvr2"].update(enabled=True, model_name="repair.safetensors", vae_name="second.safetensors")
    settings["single"].update(normal_pipeline="primary", face_pipeline="secondary",
                              loras_secondary=[{"filename": "other.safetensors", "enabled": True}])
    settings["loras"] = [{"filename": "one.safetensors", "enabled": True}, {"filename": "off", "enabled": False}]
    files = dispatch_files(settings)
    assert files["models"] == [settings["model_name"], "repair.safetensors"]
    assert files["vaes"] == [settings["vae_name"], "second.safetensors"]
    assert files["loras"] == ["one.safetensors", "other.safetensors"]
    assert files["upscale_models"] == ["face.pth"]

    async def run():
        client = ComfyClient()

        async def node(method, path, **kwargs):
            assert method == "GET" and path.startswith("/object_info/")
            if path.endswith("/UpscaleModelLoader"):
                return {"UpscaleModelLoader": {"input": {"required": {"model_name": [["unused.pth", "face.pth"]]}}}}
            return {}

        monkeypatch.setattr(client, "_json", node)
        try:
            inventory = await client.dispatch_inventory({"ForbiddenVisionFaceProcessorIntegrated"}, files)
            assert inventory["upscale_models"] == ["face.pth"]
        finally:
            await client.close()

    asyncio.run(run())
    stages["pixel_hires"].update(enabled=True, model_name="face.pth")
    assert dispatch_files(settings)["upscale_models"] == ["face.pth"]
    stages["pixel_hires"]["enabled"] = False
    stages["face_refine"]["upscaler_model"] = "Fast 2x (Lanczos)"
    assert "upscale_models" not in dispatch_files(settings)
    stages["face_refine"]["enabled"] = False
    assert dispatch_files(settings)["loras"] == ["one.safetensors"]


def test_negotiated_selection_never_accepts_extra_files_or_replaces_the_full_inventory(monkeypatch):
    async def run():
        client = ComfyClient()
        model = {"name": "one.safetensors", "kind": "models", "fingerprint": "v2:" + "1" * 64,
                 "roles": ["anima.model"], "status": "recognized"}
        all_files = {**model, "name": "unused.safetensors"}
        full = {"version": 1, "selection_version": 1, "supported": True, "lora_detection_version": 1,
                "capabilities": {}, "items": [model, all_files], "lora_files": []}
        single = {**full, "items": [model]}
        response = single
        wanted = {"models": [model["name"]]}
        calls = []

        async def read(method, path, **kwargs):
            calls.append((method, path))
            if method == "GET":
                assert path == "/anima/resources/inspect"
                return full
            assert path == ENDPOINT and kwargs["json"] == {"version": 1, "selection": wanted}
            return response

        monkeypatch.setattr(client, "_json", read)
        try:
            assert await client.selected_inspection(wanted) is None and not calls
            assert await client.resource_inspection() == full
            assert await client.selected_inspection(wanted) == single
            for malformed in (full, {**single, "supported": False}, {**single, "selection_version": True},
                              {**single, "lora_files": [model]}, {**single, "items": None},
                              *({**single, "items": [{**model, **bad}]} for bad in (
                                  {"fingerprint": ""}, {"sha256": "wrong"}, {"roles": {}}, {"evidence": [None]},
                                  {"kind": "loras"}, {"name": "one.safetensors/../one.safetensors"}))):
                response = malformed
                with pytest.raises(ComfyError):
                    await client.selected_inspection(wanted)
            assert await client.resource_inspection() == full
            assert sum(method == "GET" for method, _ in calls) == 1
        finally:
            await client.close()

    asyncio.run(run())


@asynccontextmanager
async def peer(root, monkeypatch):
    routes = web.RouteTableDef()
    opened, listed = [], []
    visible = {
        "diffusion_models": [r"base\test.safetensors", "unrelated.safetensors"],
        "loras": ["one.safetensors", "other.safetensors"],
    }
    for names in visible.values():
        for name in names:
            path = root / name.replace("\\", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            model_file(path)
    model_file(root / "unregistered.safetensors")

    def filenames(kind):
        listed.append(kind)
        return visible.get(kind, [])

    def resolve(kind, name):
        opened.append((kind, name))
        return str(root / name.replace("\\", "/"))

    folders = SimpleNamespace(get_filename_list=filenames, get_folder_paths=lambda kind: [str(root)], get_full_path=resolve)
    monkeypatch.setitem(sys.modules, "folder_paths", folders)
    monkeypatch.setitem(sys.modules, "nodes", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "comfy", SimpleNamespace(model_management=SimpleNamespace()))
    monkeypatch.setitem(sys.modules, "server", SimpleNamespace(
        PromptServer=SimpleNamespace(instance=SimpleNamespace(routes=routes))))
    monkeypatch.setattr(capabilities, "inspect_capabilities", lambda *_: ({}, {}))
    atelier_resources.register_routes()
    app = web.Application()
    app.add_routes(routes)
    async with TestClient(TestServer(app)) as client:
        yield client, listed, opened


def test_selected_recheck_keeps_real_loader_spelling_and_sees_changes_without_unrelated_files(tmp_path, monkeypatch):
    async def run():
        async with peer(tmp_path, monkeypatch) as (http, listed, opened):
            full = await (await http.get("/anima/resources/inspect")).json()
            assert full["version"] == full["selection_version"] == 1
            assert len(full["items"]) == len(full["lora_files"]) == 2
            listed.clear()
            opened.clear()
            body = {"version": 1, "selection": {"models": ["base/test.safetensors"]}}
            result = await (await http.post(ENDPOINT, json=body)).json()
            assert result["items"] == full["items"][:1] and result["lora_files"] == []
            assert listed == ["diffusion_models"] and opened == [("diffusion_models", r"base\test.safetensors")]
            model_file(tmp_path / "base/test.safetensors", "blocks.31.mlp.all.proj_in_gate.weight")
            changed = await (await http.post(ENDPOINT, json=body)).json()
            assert changed["items"][0]["fingerprint"] != result["items"][0]["fingerprint"]
            assert changed["items"][0]["roles"] == ["seedvr2.model"]
            body["selection"] = {"loras": ["one.safetensors", "unregistered.safetensors"]}
            listed.clear()
            opened.clear()
            layers = await (await http.post(ENDPOINT, json=body)).json()
            assert layers["lora_files"] == full["lora_files"][:1] and not layers["items"]
            assert listed == ["loras"] and all("unregistered" not in name for _, name in opened)
            body["selection"] = {"models": ["unregistered.safetensors"]}
            missing = await (await http.post(ENDPOINT, json=body)).json()
            assert not missing["items"] and not opened
    asyncio.run(run())


def test_bad_selection_is_not_a_full_scan_or_a_path_lookup(tmp_path, monkeypatch):
    async def run():
        async with peer(tmp_path, monkeypatch) as (http, listed, opened):
            assert (await http.post(ENDPOINT, data="{")).status == 400
            for invalid in [None, [], {}, {"models": []}, {"loras": "one"}, {"extra": ["one"]},
                            {"models": [{}]}, {"models": ["/x"]}, {"clips": [r"F:\secret"]},
                            {"vaes": [r"user\..\file"]}, {"models": ["n:stream"]},
                            {"models": ["one.safetensors", "../other"]},
                            {"loras": [str(i) for i in range(1024)]}]:
                assert (await http.post(ENDPOINT, json={"version": 1, "selection": invalid})).status == 400
            for version in [True, None, 1.0, 2]:
                assert (await http.post(ENDPOINT, json={"version": version, "selection": {"models": ["x"]}})).status == 400
            assert not opened and not listed
    asyncio.run(run())
