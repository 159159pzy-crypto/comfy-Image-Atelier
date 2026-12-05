from __future__ import annotations

import json
import subprocess
from pathlib import Path

from scripts.audit_installed_environment import advisory_versions, run_audit


def test_only_matching_official_local_artifact_maps_to_public_advisory_version():
    digest = "a" * 64
    filename = "torch-2.15.0+cu132-cp314-cp314-win_amd64.whl"
    distribution = {"name": "torch", "version": "2.15.0+cu132",
                    "direct": {"url": "file:///E:/fixture/" + filename,
                               "archive_info": {"hashes": {"sha256": digest}}}}
    approved = {"torch": {"filename": filename, "sha256": digest, "url": "https://download.pytorch.org/" + filename}}

    requested, mappings, blockers = advisory_versions([distribution], approved)
    assert requested == {"torch": "2.15.0"}
    assert mappings[0]["sha256"] == digest
    assert not blockers

    distribution["direct"]["archive_info"]["hashes"]["sha256"] = "b" * 64
    requested, mappings, blockers = advisory_versions([distribution], approved)
    assert not requested
    assert not mappings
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
