import json

import pytest

from anima_webui.common_dimensions import CommonDimensions, DEFAULT_DIMENSIONS


def test_builtin_dimensions_follow_aspect_order_and_align_to_workflow(tmp_path):
    items = CommonDimensions(tmp_path / "sizes.json").list()["builtins"]
    assert [(item["name"], item["width"], item["height"]) for item in items] == [
        ("1:1", 1024, 1024), ("4:3", 1024, 768), ("3:2", 1152, 768),
        ("16:9", 1152, 648), ("21:9", 1264, 544),
        ("3:4", 768, 1024), ("2:3", 768, 1152), ("9:16", 648, 1152),
    ]
    assert len({item["id"] for item in items}) == len(items)
    assert all(item["width"] % 8 == item["height"] % 8 == 0 for item in items)


def test_old_custom_ratio_names_remain_readable_and_editable(tmp_path):
    path = tmp_path / "sizes.json"
    custom = {"name": "16:9", "id": "custom:one", "width": 1920, "height": 1080}
    path.write_text(json.dumps({"version": 1, "custom": [custom]}), encoding="utf-8")
    store = CommonDimensions(path)
    assert store.list()["custom"] == [custom]
    extra = store.add("Another", 1024, 768)
    assert store.list()["custom"] == [custom, extra]
    assert store.rename(custom["id"], "Full HD")["width"] == 1920
    with pytest.raises(ValueError, match="已存在"):
        store.add("16:9", 1152, 648)


def test_builtin_dimensions_are_read_only_and_custom_sizes_persist(tmp_path):
    store = CommonDimensions(tmp_path / "shared" / "common-dimensions.json")

    assert store.list()["builtins"] == list(DEFAULT_DIMENSIONS)
    saved = store.add("portrait quick", 840, 1288)
    assert saved["width"] == 840 and saved["height"] == 1288
    renamed = store.rename(saved["id"], "Portrait")
    assert renamed["name"] == "Portrait"

    reopened = CommonDimensions(tmp_path / "shared" / "common-dimensions.json")
    assert reopened.list()["custom"] == [renamed]
    assert reopened.delete(saved["id"]) is True
    assert reopened.delete(saved["id"]) is False


@pytest.mark.parametrize("width,height", [(840, 1288), (1024, 1024), (64, 4096)])
def test_supported_eight_aligned_sizes_can_be_saved(tmp_path, width, height):
    store = CommonDimensions(tmp_path / "sizes.json")
    assert store.add("Saved", width, height)["width"] == width


@pytest.mark.parametrize("width,height", [(839, 1288), (64, 63), (4097, 1024), (True, 1024)])
def test_invalid_dimensions_do_not_change_saved_list(tmp_path, width, height):
    store = CommonDimensions(tmp_path / "sizes.json")
    store.add("Kept", 1024, 1024)
    before = json.loads((tmp_path / "sizes.json").read_text(encoding="utf-8"))

    with pytest.raises(ValueError):
        store.add("Rejected", width, height)

    assert json.loads((tmp_path / "sizes.json").read_text(encoding="utf-8")) == before


def test_builtin_ids_cannot_be_renamed_or_deleted(tmp_path):
    store = CommonDimensions(tmp_path / "sizes.json")
    builtin_id = DEFAULT_DIMENSIONS[0]["id"]

    with pytest.raises(ValueError):
        store.rename(builtin_id, "Custom")
    with pytest.raises(ValueError):
        store.delete(builtin_id)
