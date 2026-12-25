"""A unique PNG may omit old metadata, but must never contradict it."""

import asyncio
import copy
import hashlib
import io
import json
import sys
from unittest.mock import AsyncMock

import pytest
from PIL import Image, PngImagePlugin

from anima_webui import generation_environment
from anima_webui.comfy import ComfyClient
from anima_webui.image_location import ImageLocationError
from anima_webui.legacy_preview_source import legacy_preview_source


def _png(record, *, graph=None, workflow=None, duplicate=False, additional_text=False, prompt_chunks=(), **changes):
    info = PngImagePlugin.PngInfo()
    metadata = {key: record[key] for key in ("execution_context", "sequence", "sample_seed", "prompt_seed")}
    if metadata["execution_context"] == {}:
        del metadata["execution_context"]
    metadata.update(changes)
    if duplicate:
        info.add_text("anima_random_webui", "{}")
    if additional_text:
        info.add_text("negative_prompt", "sample")
    for chunk in prompt_chunks:
        info.add_text("anima_prompt", chunk)
    if workflow is not None:
        info.add_text("workflow", json.dumps(workflow))
    info.add_text("anima_random_webui", json.dumps(metadata))
    prefix = record["subfolder"].replace("\\", "/") + "/" + record["filename"].split("_")[0]
    if graph is None:
        graph = {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix}}}
    info.add_text("prompt", json.dumps(graph))
    body = io.BytesIO()
    with Image.new("RGB", (3, 5), "teal") as image:
        image.save(body, "PNG", pnginfo=info)
    return body.getvalue()


@pytest.fixture
def record():
    return dict(id=11, file_type="output", subfolder=r"AnimaRandom\2026-12-10\abcdef012345", batch_id="abcdef012345",
                filename="142422-s1027283430699208_00001_.png", sequence=1, sample_seed=1027283430699208,
                prompt_seed=51, original={"status": "unverified", "code": "legacy"},
                execution_context={"execution_id": "575de4128c4c470ca7f0c69e2043899b", "execution_nonce": 256})


def _client(tmp_path, monkeypatch, *, launch_only=False):
    # Replace only the OS listener query. Exercise the real process/roots checks on a temporary install.
    root = tmp_path.resolve()
    (root / "main.py").touch()
    (root / "folder_paths.py").touch()
    (root / "output").mkdir()
    argv = [str(root / "main.py"), "--port", "8188"]
    if launch_only:
        key = hashlib.sha256(f"{str(root).upper()}\n8188".encode()).hexdigest()[:20]
        sandbox = root / "workbench-runtime" / "launch-only" / key
        (sandbox / "output").mkdir(parents=True)
        argv.extend(["--disable-all-custom-nodes", "--output-directory", str(sandbox / "output"),
                     "--input-directory", str(sandbox / "input"), "--temp-directory", str(sandbox / "temp")])
    stats = {"system": {"os": sys.platform, "argv": argv}}
    listener = generation_environment.Listener(7, 8, "python", ("python", *argv))
    monkeypatch.setattr(generation_environment, "_listener", lambda port: listener)
    client = ComfyClient()
    client.bind_environment()
    client.environment.check_request(probe=True)
    client.environment_id = client.environment.confirm(stats)
    client.status = AsyncMock(return_value=stats)
    client.image_bytes = AsyncMock(side_effect=AssertionError("no /view fallback"))
    return client


@pytest.fixture
def client(tmp_path, monkeypatch):
    return _client(tmp_path, monkeypatch)


def _save(client, record, body):
    path = client.environment.roots[-1] / record["subfolder"].replace("\\", "/") / record["filename"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def _read(client, record, limit=65536):
    source = asyncio.run(legacy_preview_source(client, record, max_bytes=limit))
    return source.body if source else None


def test_local_legacy_output_matches_its_run_without_original_access(client, record):
    body = _png(record)
    path = _save(client, record, body)
    assert _read(client, record) == body
    assert path.read_bytes() == body
    assert record["original"] == {"status": "unverified", "code": "legacy"}


def test_pre_19_counter_is_not_the_batch_sequence(client, record):
    record.update(subfolder="AnimaSingle/2026-12-10/abcdef012345", filename="image_00039_.png")
    body = _png(record)
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.fixture
def before_execution_ids(record):
    return dict(record, execution_context={}, pipeline_version=2, positive_prompt="Morning light, 星光",
                filename="image_00019_.png")


def test_pre_16_output_links_by_batch_sequence_seeds_and_exact_positive(client, before_execution_ids):
    record = before_execution_ids
    # 1.3.0 has neither a pipeline_version setting nor an execution_context in the PNG.
    body = _png(record, settings={"workbench": "random"}, resolved_prompt_full="Morning light, 星光")
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.fixture
def prompt_plus(before_execution_ids):
    final = "Morning light, 星光, 星光, "
    record = dict(before_execution_ids, positive_prompt=final)
    graph = {"42": {"class_type": "AnimaPromptPlusClipEncode", "inputs": {"text": final}}}
    chunks = [json.dumps({"42": {"positive": final}})]
    return record, dict(graph=graph, prompt_chunks=chunks, resolved_prompt_full="Morning light, 星光")


def test_prompt_plus_matches_actual_encoder_output_after_tags_were_combined(client, prompt_plus):
    record, fields = prompt_plus
    body = _png(record, **fields)
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.mark.parametrize("version_info", [
    {"pipeline_version": 2},
    {"settings": {"pipeline_version": 2}},
    {"workflow": {"extra": {"pipeline": {"version": 2}}}},
    {"workflow": {"extra": {"pipeline": {"pipeline_version": 2}}}},
])
def test_versioned_png_does_not_treat_resolved_text_as_a_draft(client, prompt_plus, version_info):
    record, fields = prompt_plus
    _save(client, record, _png(record, **fields, **version_info))
    assert _read(client, record) is None


@pytest.mark.parametrize("conflict", [
    "encoder", "emitted", "duplicate-chunk", "duplicate-json", "missing-encoder", "missing-emitted",
    "wrong-type", "other-node", "later-pipeline", "execution", "single", "seed", "sequence", "frozen",
])
def test_prompt_plus_only_overrides_a_draft_with_matching_final_text(client, prompt_plus, conflict):
    record, fields = prompt_plus
    node = fields["graph"]["42"]
    chunks = fields["prompt_chunks"]
    if conflict == "encoder":
        node["inputs"]["text"] = "other"
        fields["resolved_prompt_full"] = record["positive_prompt"]
    elif conflict == "emitted":
        chunks[0] = json.dumps({"42": {"positive": "other"}})
        fields["resolved_prompt_full"] = record["positive_prompt"]
    elif conflict == "duplicate-chunk":
        chunks.insert(0, '{"42":{"positive":"other"}}')
    elif conflict == "duplicate-json":
        chunks[0] = '{"42":{"positive":"other"},' + chunks[0][1:]
    elif conflict == "missing-encoder":
        del node["inputs"]["text"]
    elif conflict == "missing-emitted":
        chunks.clear()
    elif conflict == "wrong-type":
        fields["resolved_prompt_full"] = None
    elif conflict == "other-node":
        node["class_type"] = "CLIPTextEncode"
    elif conflict == "later-pipeline":
        record["pipeline_version"] = 3
    elif conflict == "execution":
        record["execution_context"] = {"execution_id": "c" * 32}
    elif conflict == "single":
        record["subfolder"] = record["subfolder"].replace("AnimaRandom", "AnimaSingle")
    elif conflict == "seed":
        fields["sample_seed"] = 12
    elif conflict == "sequence":
        fields["sequence"] = 42
    elif conflict == "frozen":
        fields["frozen_positive_prompt"] = "other"
    _save(client, record, _png(record, **fields))
    assert _read(client, record) is None


def test_19_v2_still_uses_timestamp_and_seed_without_an_execution_id(client, before_execution_ids):
    record = dict(before_execution_ids, subfolder="AnimaSingle/2026-12-10/abcdef012345",
                  filename="142422-s1027283430699208_00001_.png")
    body = _png(record, settings={"workbench": "single", "pipeline_version": 2},
                resolved_prompt_full=record["positive_prompt"])
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.fixture
def single_triggers(before_execution_ids):
    # The 1.x single renderer saved the editor text and each LoRA stack's final encoder text separately.
    runtime = {"positive": "scene", "effective_positive": {"primary": "scene", "secondary": "scene, marker"}}
    record = dict(before_execution_ids, subfolder="AnimaSingle/2026-12-10/abcdef012345",
                  active_pipeline="secondary", positive_prompt="scene, marker", single_runtime=runtime)
    settings = {"workbench": "single", "base_mode": "dual_sampler",
                "single": {"normal_pipeline": "primary", "dual": {"second_pipeline": "secondary"}}}
    graph = {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": "AnimaSingle/2026-12-10/abcdef012345/image"}},
             "single:primary:positive": {"class_type": "CLIPTextEncode", "inputs": {"text": "scene"}},
             "single:secondary:positive": {"class_type": "CLIPTextEncode", "inputs": {"text": "scene, marker"}}}
    return record, dict(settings=settings, resolved_prompt_full="scene", single_runtime=runtime, graph=graph)


def test_early_single_with_no_pipeline_selection_or_png_metadata(client, single_triggers):
    record, _ = single_triggers
    record["active_pipeline"] = None
    stream = io.BytesIO()
    with Image.new("RGB", (3, 5), "teal") as image:
        image.save(stream, "PNG")
    _save(client, record, stream.getvalue())
    assert _read(client, record) == stream.getvalue()


def test_single_v2_trigger_words_are_checked_against_the_active_encoder(client, single_triggers):
    record, metadata = single_triggers
    body = _png(record, **metadata)
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.mark.parametrize("location", [
    "history_text", "png_text", "history_final", "png_final", "encoder", "encoder_missing",
    "duplicate_encoder", "malformed", "active", "selected", "original", "missing_runtime", "same_raw_conflict",
])
def test_single_v2_does_not_infer_a_match_from_trigger_words(client, single_triggers, location):
    record, payload = single_triggers
    metadata = copy.deepcopy(payload)
    graph = metadata["graph"]
    if location == "history_text":
        record["single_runtime"]["positive"] += " "
    elif location == "png_text":
        metadata["single_runtime"]["positive"] += " "
    elif location == "history_final":
        record["single_runtime"]["effective_positive"]["secondary"] += " "
    elif location == "png_final":
        metadata["single_runtime"]["effective_positive"]["secondary"] += " "
    elif location == "encoder":
        graph["single:secondary:positive"]["inputs"]["text"] += " "
    elif location == "encoder_missing":
        del graph["single:secondary:positive"]
    elif location == "duplicate_encoder":
        graph["1026:1011"] = graph["single:secondary:positive"]
    elif location == "malformed":
        graph["single:secondary:positive"] = None
    elif location == "active":
        record["active_pipeline"] = None
    elif location == "selected":
        metadata["settings"]["single"]["dual"]["second_pipeline"] = "primary"
    elif location == "original":
        metadata["resolved_prompt_full"] = "other scene"
    elif location == "missing_runtime":
        del metadata["single_runtime"]
    elif location == "same_raw_conflict":
        record["positive_prompt"] = metadata["resolved_prompt_full"]
    _save(client, record, _png(record, **metadata))
    if location in ("encoder_missing", "missing_runtime"):
        assert _read(client, record) is not None
    else:
        assert _read(client, record) is None


@pytest.mark.parametrize("changes", [
    {"pipeline_version": None}, {"pipeline_version": "2"},
    {"execution_context": None},
])
def test_malformed_pipeline_or_context_is_skipped(client, before_execution_ids, changes):
    record = dict(before_execution_ids, **changes)
    _save(client, record, _png(record, settings={}, resolved_prompt_full=record["positive_prompt"]))
    assert _read(client, record) is None


@pytest.mark.parametrize("changes", [
    {"settings": {"pipeline_version": 3}}, {"settings": {"pipeline_version": "2"}},
    {"settings": {"workbench": "single"}}, {"settings": None},
    {"execution_context": {"execution_id": "a" * 32}}, {"execution_context": None},
    {"execution_id": "a" * 32}, {"execution_nonce": 111},
    {"settings": {"execution_context": {"execution_id": "a" * 32}}},
    {"workflow": {"extra": {"pipeline": {"version": 4, "execution_nonce": 37}}}},
    {"pipeline_version": 3}, {"attempt_id": "a" * 32},
    {"resolved_prompt_full": "Morning light, 星光 "}, {"resolved_prompt_full": None},
    {"sequence": 2}, {"prompt_seed": 2}, {"sample_seed": 2},
])
def test_v2_cannot_accept_a_conflicting_or_newer_png(client, before_execution_ids, changes):
    record = before_execution_ids
    metadata = dict(settings={}, resolved_prompt_full=record["positive_prompt"])
    metadata.update(changes)
    _save(client, record, _png(record, **metadata))
    assert _read(client, record) is None


def test_nonce_graph_without_native_execution_metadata_is_not_a_v2_output(client, before_execution_ids):
    record = before_execution_ids
    graph = {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": "AnimaRandom/2026-12-10/abcdef012345/image"}},
             "v3:run:nonce": {"class_type": "PrimitiveInt", "inputs": {"value": 1}}}
    _save(client, record, _png(record, graph=graph, settings={}, resolved_prompt_full=record["positive_prompt"]))
    assert _read(client, record) is None


@pytest.mark.parametrize("changes", [
    {"positive_prompt": " "}, {"positive_prompt": ""}, {"positive_prompt": None},
    {"prompt_seed": 0}, {"sample_seed": 0},
])
def test_incomplete_early_record_can_match_unique_path(client, before_execution_ids, changes):
    record = dict(before_execution_ids, **changes)
    body = _png(record, settings={}, resolved_prompt_full=record["positive_prompt"])
    _save(client, record, body)
    assert _read(client, record) == body


def test_absent_png_execution_id_is_not_a_conflicting_execution(client, before_execution_ids):
    record = before_execution_ids
    _save(client, record, _png(record, settings={}, resolved_prompt_full=record["positive_prompt"]))
    record["execution_context"] = {"execution_id": "a" * 32, "execution_nonce": 5}
    assert _read(client, record) is not None


@pytest.mark.parametrize("context", [{}, {"execution_nonce": 5}, {"execution_id": ""}])
def test_early_record_can_lack_the_execution_number_even_for_a_later_pipeline(client, record, context):
    record.update(execution_context=context, pipeline_version=4)
    body = _png(record, settings={"pipeline_version": 4})
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.mark.parametrize("fields", [
    {"workflow": {"extra": {"pipeline": {"version": 5, "execution_nonce": 1}}}},
    {"graph": {"v3:run:nonce": {"class_type": "PrimitiveInt", "inputs": {"value": 1}}}},
    {"graph": {"v3:run:seed": {"class_type": "PrimitiveInt", "inputs": {"value": 1}}}},
    {"settings": {"pipeline_version": 3}},
    {"graph": {"42": {"class_type": "CLIPTextEncode", "inputs": {"text": "not lake"}}}},
    {"graph": {"1010:1004": {"class_type": "CLIPTextEncode", "inputs": {"text": "not haze"}}}},
    {"graph": {"37": {"class_type": "KSampler", "inputs": {"seed": 11}}}},
    {"graph": {"701:1245": {"class_type": "KSamplerAdvanced", "inputs": {"noise_seed": 11}}}},
    {"prompt_id": "another"},
    {"positive_prompt": "different"},
    {"negative_prompt": "different"},
])
def test_later_pipeline_disallows_specific_png_conflicts(client, record, fields):
    record.update(pipeline_version=5, prompt_id="expected", positive_prompt="lake", negative_prompt="haze")
    _save(client, record, _png(record, **fields))
    assert _read(client, record) is None


def test_old_counter_length_does_not_change_an_exact_batch_match(client, before_execution_ids):
    record = dict(before_execution_ids, filename="image_7_.png")
    body = _png(record)
    _save(client, record, body)
    assert _read(client, record) == body


def test_conflicting_png_text_after_the_image_data_is_not_ignored(client, record):
    # PNG text chunks may legally follow the pixel data.
    other = _png(record, sample_seed=45)
    with Image.new("RGB", (3, 5), "teal") as image:
        stream = io.BytesIO()
        image.save(stream, "PNG")
    body = stream.getvalue()
    chunks = other[other.index(b"tEXt") - 4:other.index(b"IDAT") - 4]
    _save(client, record, body[:-12] + chunks + body[-12:])
    assert _read(client, record) is None


def test_other_text_keys_are_not_duplicate_prompt_chunks(client, record):
    body = _png(record, additional_text=True)
    _save(client, record, body)
    assert _read(client, record) == body


@pytest.mark.parametrize("changes", [
    {"batch_id": "012345abcdef"},
    {"subfolder": "AnimaRandom/2026-12-10/abcdef012346"},
    {"subfolder": "unrelated/2026-12-10/abcdef012345"},
    {"filename": "142422-s123_00001_.png"},
    {"filename": "other.png"},
    {"sample_seed": True},
    {"sequence": 0},
    {"prompt_seed": 0.5},
    {"execution_context": {"execution_id": "not-a-run"}},
    {"execution_context": {}},
    {"file_type": "input"},
    {"original": {"status": "unverified", "code": "read_failed"}},
])
def test_even_matching_metadata_cannot_authorize_an_unrelated_path_or_record(client, record, changes):
    record.update(changes)
    _save(client, record, _png(record))
    assert _read(client, record) is None


@pytest.mark.parametrize("changes", [
    {"execution_context": {"execution_id": "f" * 32, "execution_nonce": 256}},
    {"execution_context": {"execution_id": "575de4128c4c470ca7f0c69e2043899b", "execution_nonce": 257}},
    {"execution_context": None},
    {"sequence": True},
    {"sequence": 2},
    {"sample_seed": 99},
    {"prompt_seed": 99},
    {"batch_id": "newer-batch"},
    {"duplicate": True},
    {"graph": {"12": {"class_type": "SaveImage", "inputs": {"filename_prefix": "elsewhere"}}}},
])
def test_same_filename_cannot_override_conflicting_or_ambiguous_png_metadata(client, record, changes):
    _save(client, record, _png(record, **changes))
    assert _read(client, record) is None


def test_multiple_save_nodes_for_the_same_run_are_ambiguous(client, record):
    prefix = "AnimaRandom/2026-12-10/abcdef012345/142422-s1027283430699208"
    node = {"class_type": "SaveImage", "inputs": {"filename_prefix": prefix}}
    _save(client, record, _png(record, graph={"12": node, "37": node}))
    assert _read(client, record) is None


@pytest.mark.skipif(sys.platform != "win32", reason="launch-only is a Windows launcher facility")
def test_only_an_unambiguous_launch_only_install_can_supply_an_old_output(tmp_path, monkeypatch, record):
    client = _client(tmp_path, monkeypatch, launch_only=True)
    old = tmp_path / "output" / record["subfolder"] / record["filename"]
    old.parent.mkdir(parents=True)
    body = _png(record)
    old.write_bytes(body)
    assert _read(client, record) == body
    _save(client, record, body)
    assert _read(client, record) is None


def test_limits_and_damaged_sources_leave_no_local_read_result(client, record):
    body = _png(record)
    path = _save(client, record, body)
    assert _read(client, record, len(body) - 1) is None
    assert _read(client, record, len(body)) == body
    path.write_bytes(body[:-24])
    assert _read(client, record) is None
    path.unlink()
    assert _read(client, record) is None


def test_replacing_the_output_directory_invalidates_even_identical_bytes(client, record):
    body = _png(record)
    _save(client, record, body)
    output = client.environment.roots[-1]
    output.rename(output.parent / "previous")
    _save(client, record, body)
    assert _read(client, record) is None


def test_process_change_during_read_discards_the_result(client, record, monkeypatch):
    _save(client, record, _png(record))
    listener = client.environment.listener
    replacement = generation_environment.Listener(8, 9, "python", listener.command)
    processes = iter([listener, replacement])
    monkeypatch.setattr(generation_environment, "_listener", lambda port: next(processes, replacement))
    assert _read(client, record) is None


def test_hard_link_or_a_traversal_in_the_path_is_not_accepted(client, record):
    path = _save(client, record, _png(record))
    (path.parent / "alias.png").hardlink_to(path)
    assert _read(client, record) is None
    assert _read(client, dict(record, subfolder="../" + record["subfolder"])) is None


def test_no_environment_or_offline_mode_never_falls_back_to_the_service(client, record):
    _save(client, record, _png(record))
    client.local_only_reason = "offline"
    assert _read(client, record) is None
    client.local_only_reason = None
    client.environment = None
    assert _read(client, record) is None
    client.status.assert_not_called()


def test_gallery_before_startup_status_is_retryable_without_extra_connections(client, record):
    body = _png(record)
    _save(client, record, body)
    client.environment = generation_environment.GenerationEnvironment(client.base_url)
    client.environment_id = None

    async def run():
        finish_status = asyncio.Event()

        async def startup_status():
            client.environment.check_request(probe=True)
            await finish_status.wait()
            client.environment_id = client.environment.confirm(client.status.return_value)

        pending = asyncio.create_task(startup_status())
        await asyncio.sleep(0)
        with pytest.raises(ImageLocationError) as caught:
            await legacy_preview_source(client, record, max_bytes=len(body))
        assert caught.value.status == 503
        finish_status.set()
        await pending
        assert (await legacy_preview_source(client, record, max_bytes=len(body))).body == body

    assert _read(client, dict(record, filename="unknown.jpg")) is None
    asyncio.run(run())
    client.status.assert_not_awaited()
