"""A bundled motif can be read by both legacy ingestion and the live workbench."""
import json
import os
from unittest.mock import patch

import pytest
from PIL import Image

from anima_webui import krea_motifs
from anima_webui.workflow import WorkflowError


def bundle(root):
    covers = root / "covers"
    covers.mkdir(parents=True)
    Image.new("RGB", (3, 2), "blue").save(covers / "river.webp")
    row = {
        "id": "river", "title": "Dawn", "text": "Sunlight on a quiet river.", "author": "Studio",
        "composition_text": "{{cast}} by the river.", "group_paths": [["Water", "Rivers"]],
        "sources": ["river.png"], "cover": "river.webp", "source_note": root.parent.name,
    }
    manifest = root / "motifs.json"
    manifest.write_text(json.dumps({"version": 3, "items": [row]}), encoding="utf-8")
    return manifest


def test_identical_bundles_parse_once_but_share_neither_paths_nor_mutable_metadata(tmp_path):
    original = tmp_path / "first"
    other = tmp_path / "second"
    manifest = bundle(original)
    bundle(other).write_bytes(manifest.read_bytes())

    content = manifest.read_text(encoding="utf-8")
    with patch.object(json, "loads", wraps=json.loads) as decode:
        first = krea_motifs._read_defaults(original)["river"]
        first["group_paths"][0].append("Local")
        first["sources"].clear()
        second = krea_motifs._read_defaults(other)["river"]
        second["aspects"].append("vertical")
        again = krea_motifs._read_defaults(original)["river"]
        assert sum(call.args[0] == content for call in decode.call_args_list) == 1

    assert second["cover"] == other / "covers" / "river.webp"
    assert again["cover"] == original / "covers" / "river.webp"
    assert again["group_paths"] == [["Water", "Rivers"]]
    assert again["sources"] == ["river.png"]
    assert again["aspects"] == []


def test_same_size_replacement_with_original_timestamp_is_revalidated(tmp_path):
    manifest = bundle(tmp_path / "pack")
    root = manifest.parent
    original = manifest.read_bytes()
    stat = manifest.stat()
    assert krea_motifs._read_defaults(root)["river"]["title"] == "Dawn"
    replacement = root / "new.json"

    def replace(content):
        assert len(content) == stat.st_size
        replacement.write_bytes(content)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(manifest)

    replace(original.replace(b"Dawn", b"Dusk"))
    assert krea_motifs._read_defaults(root)["river"]["title"] == "Dusk"
    replace(original.replace(b"river.webp", b"other.webp"))
    with pytest.raises(WorkflowError, match="封面"):
        krea_motifs._read_defaults(root)
    replace(original[:-1] + b"!")
    with pytest.raises(ValueError):
        krea_motifs._read_defaults(root)
    manifest.unlink()
    with pytest.raises(FileNotFoundError):
        krea_motifs._read_defaults(root)
    replace(original)
    assert krea_motifs._read_defaults(root)["river"]["title"] == "Dawn"


def test_unchanged_manifest_does_not_hide_missing_or_replaced_covers(tmp_path, monkeypatch):
    root = tmp_path / "pack"
    bundle(root)
    monkeypatch.setattr(krea_motifs, "DEFAULTS_DIR", root)
    library = tmp_path / "personal.json"
    cover = root / "covers" / "river.webp"
    assert krea_motifs.KreaMotifStore(library).cover_path(cover.name) == cover
    old_bytes = cover.read_bytes()
    cover.unlink()
    missing = krea_motifs.KreaMotifStore(library)
    assert missing.load_warnings and missing.cover_path(cover.name) is None
    cover.mkdir()
    with pytest.raises(WorkflowError, match="封面"):
        krea_motifs._read_defaults(root)
    cover.rmdir()
    Image.new("RGB", (4, 3), "green").save(cover)
    repaired = krea_motifs.KreaMotifStore(library)
    assert not repaired.load_warnings
    assert repaired.cover_path(cover.name).read_bytes() == cover.read_bytes() != old_bytes


def test_personal_library_rechecks_edits_but_does_not_reparse_matching_packaged_text(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from anima_webui import krea_cast

    root = tmp_path / "pack"
    bundle(root)
    monkeypatch.setattr(krea_motifs, "DEFAULTS_DIR", root)
    path = tmp_path / "library.json"
    first = krea_motifs.KreaMotifStore(path)
    state = first._state
    row, = state["items"]
    original = row["text"]
    row.update(favorite=True, weight=8)
    documents = Mock()

    def reopen():
        documents.read.return_value = first._encode(state)
        return krea_motifs.KreaMotifStore(path, documents=documents)

    krea_motifs._cached_default_manifest.cache_clear()
    with patch.object(krea_cast, "validate_template", wraps=krea_cast.validate_template) as check:
        second = reopen()
        assert not second.read_only_reason
        assert second._state["items"] == state["items"]
        assert sum(call.args[0] == original for call in check.call_args_list) == 1
        row["text"] = original[:-1] + "!"
        assert reopen()._state["items"][0]["text"] == row["text"]
        check.assert_any_call(row["text"])
        for field in ("text", "composition_text"):
            previous = row[field]
            row[field] = "{{invalid_slot}}"
            assert reopen().read_only_reason
            row[field] = previous
        row["weight"] = -1
        assert reopen().read_only_reason


def test_reuse_respects_capacity_and_retirement_rules(tmp_path, monkeypatch):
    root = tmp_path / "pack"
    bundle(root)
    assert "river" in krea_motifs._read_defaults(root)
    with monkeypatch.context() as limits:
        limits.setattr(krea_motifs, "MAX_PROMPTS", 0)
        with pytest.raises(WorkflowError, match="条目"):
            krea_motifs._read_defaults(root)
    with monkeypatch.context() as limits:
        limits.setattr(krea_motifs, "MAX_GROUPS", 1)
        with pytest.raises(WorkflowError, match="文件夹路径"):
            krea_motifs._read_defaults(root)
    monkeypatch.setattr(krea_motifs, "RETIRED_DEFAULTS", {"river"})
    assert krea_motifs._read_defaults(root) == {}


def test_only_latest_small_manifest_is_retained(tmp_path):
    root = tmp_path / "pack"
    manifest = bundle(root)
    original = manifest.read_text(encoding="utf-8")
    changed = original.replace("Dawn", "Dusk")
    oversized = original.ljust(1024 * 1024 + 1)

    with patch.object(json, "loads", wraps=json.loads) as decode:
        for text in (original, oversized, oversized, original, changed, original):
            manifest.write_text(text, encoding="utf-8")
            actual = krea_motifs._read_defaults(root)["river"]["title"]
            assert actual == ("Dusk" if text == changed else "Dawn")

    # The large file is parsed on each request, without displacing the small package.
    decoded = [call.args[0] for call in decode.call_args_list]
    assert decoded.count(oversized) == 2
    assert decoded.count(original) == 2
    assert decoded.count(changed) == 1
