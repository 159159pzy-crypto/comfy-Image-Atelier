from __future__ import annotations

import json
import hashlib
import io
import subprocess
from pathlib import Path
from zipfile import ZipFile

from scripts import audit_installed_environment as audit
from scripts.audit_installed_environment import advisory_versions, run_audit


def test_only_matching_official_local_artifact_maps_to_public_advisory_version():
    digest = "a" * 64
    filename = "torch-2.15.0+cu132-cp314-cp314-win_amd64.whl"
    distribution = {"name": "torch", "version": "2.15.0+cu132",
                    "direct": {"url": "file:///E:/fixture/" + filename,
                               "archive_info": {"hashes": {"sha256": digest}}}}
    approved = {"torch": {"filename": filename, "sha256": digest, "url": "https://download.pytorch.org/" + filename}}

    requested, mappings, blockers, vendors = advisory_versions([distribution], approved)
    assert requested == {"torch": "2.15.0"}
    assert mappings[0]["sha256"] == digest
    assert not blockers
    assert not vendors

    distribution["direct"]["archive_info"]["hashes"]["sha256"] = "b" * 64
    requested, mappings, blockers, vendors = advisory_versions([distribution], approved)
    assert not requested
    assert not mappings
    assert not vendors
    assert blockers[0]["name"] == "torch"


def test_audit_blocks_skipped_mismatched_and_missing_advisory_results(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        Path(command[command.index("--output") + 1]).write_text(json.dumps({"dependencies": [
            {"name": "package-a", "skip_reason": "No indexed release"},
            {"name": "package-b", "version": "0.9", "vulns": []},
        ]}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("scripts.audit_installed_environment.subprocess.run", fake_run)
    _, blockers = run_audit({"package-a": "1.0", "package-b": "1.0", "package-c": "1.0"}, tmp_path, tmp_path / "cache")
    assert set((item["name"], item["reason"]) for item in blockers) == {
        ("package-a", "No indexed release"),
        ("package-b", "Advisory response identity mismatch."),
        ("package-c", "No advisory response."),
    }


def test_nvjpeg_needs_identical_installed_dll_and_fixed_archive(monkeypatch, tmp_path):
    zipped = io.BytesIO()
    with ZipFile(zipped, "w") as archive:
        archive.writestr("libnvjpeg-windows-x86_64-13.2.3.58-archive/bin/x64/nvjpeg64_13.dll", b"fixed bytes")
    payload = zipped.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(audit, "NVJPEG_ARCHIVE_SIZE", len(payload))
    monkeypatch.setattr(audit, "NVJPEG_ARCHIVE_SHA256", digest)
    monkeypatch.setattr(audit, "urlopen", lambda *_args, **_kwargs: io.BytesIO(payload))
    monkeypatch.setattr(audit, "vendor_read", lambda _url: json.dumps({"libnvjpeg": {
        "version": "13.2.3.58", "windows-x86_64": {
            "relative_path": audit.NVJPEG_ARCHIVE, "size": len(payload), "sha256": digest,
        },
    }}))
    dll = tmp_path / "torchvision" / "nvjpeg64_13.dll"
    dll.parent.mkdir()
    dll.write_bytes(b"fixed bytes")
    assert audit.scan_windows_nvjpeg(tmp_path)["matchesFixedArchive"]
    dll.write_bytes(b"other bytes")
    assert not audit.scan_windows_nvjpeg(tmp_path)["matchesFixedArchive"]


def test_vfx_unknown_or_affected_tensorrt_never_counts_as_absent(monkeypatch, tmp_path):
    libraries = tmp_path / "nvvfx" / "libs"
    libraries.mkdir(parents=True)
    (libraries.parent / "_ext.pyd").touch()
    (libraries / "NVVideoEffects.dll").touch()
    dist = {"name": "nvidia-vfx", "location": str(tmp_path), "requires": []}
    approved = {"name": "nvidia-vfx", "version": "0.2.0.0", "sha256": audit.VFX_WITHOUT_TENSORRT_SHA256}
    assert audit.scan_windows_vfx_tensorrt(dist, [], [dist])["status"] == "unresolved"
    assert audit.scan_windows_vfx_tensorrt(dist, [approved], [dist])["status"] == "absent"

    dependency = {"name": "tensorrt-cu12"}
    assert audit.scan_windows_vfx_tensorrt(dist, [approved], [dist, dependency])["status"] == "unresolved"
    library = libraries / "nvinfer_10.dll"
    library.write_bytes(b"fixture TensorRT")
    monkeypatch.setattr(audit, "TENSORRT_VFX_0101_SHA256", hashlib.sha256(library.read_bytes()).hexdigest())
    assert audit.scan_windows_vfx_tensorrt(dist, [approved], [dist])["status"] == "affected"


def test_dlss_sha_pins_do_not_override_failed_authenticode():
    provenance = audit.dlss_release_provenance(json.dumps({
        "dlssHost": {"sha256": audit.DLSS_UNSIGNED_HOST},
        "dlssRuntimes": [{"generation": "rtx40", "archive": {"url": "https://example.test/archive.zip", "sha256": "a" * 64},
                          "dll": {"sha256": audit.DLSS_RTX40_SIGNATURE_MISMATCH}}],
    }).encode())
    assert provenance["status"] == "blocked"
    assert provenance["host"]["authenticode"] == "NotSigned"
    assert provenance["rtx40"]["authenticode"] == "HashMismatch"


def test_native_ffmpeg_advisories_consider_the_reported_version_and_built_features():
    features = {"vmd", "ogg", "deflicker", "deband", "tmidequalizer", "zmq", "azmq"}
    old = audit.ffmpeg_advisory_findings("9.0.2-essentials_build", features)
    assert {finding["id"] for finding in old} == {
        "CVE-2026-135709", "CVE-2026-135710", "CVE-2026-135734", "CVE-2026-135736", "CVE-2026-135737", "CVE-2026-135733",
    }
    current = audit.ffmpeg_advisory_findings("9.1-full_build", features)
    assert [(finding["id"], finding["features"]) for finding in current] == [("CVE-2026-135733", ["azmq", "zmq"])]
    assert not audit.ffmpeg_advisory_findings("9.1", features - {"zmq", "azmq"})
