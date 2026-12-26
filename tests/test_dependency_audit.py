"""The source dependency gate must reject findings and incomplete scans."""
import json
import sys
from types import SimpleNamespace

import pytest

from scripts import audit_dependencies


def run_audit(tmp_path, monkeypatch, dependencies, returncode=0):
    output = tmp_path / "audit.json"
    monkeypatch.setattr(sys, "argv", ["audit", "--source", "--output", str(output)])

    def audit(command, **kwargs):
        assert "--strict" in command
        assert "--no-deps" not in command
        assert "--disable-pip" not in command
        output.write_text(json.dumps({"dependencies": dependencies}), encoding="utf-8")
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(audit_dependencies.subprocess, "run", audit)
    audit_dependencies.main()


def clean_report():
    return [{"name": name, "version": "1", "vulns": []}
            for name in ("aiohttp", "multidict", "Pillow", "yarl")]


def test_source_audit_includes_transitive_dependencies(tmp_path, monkeypatch):
    run_audit(tmp_path, monkeypatch, clean_report())


@pytest.mark.parametrize("kind", ["missing", "skipped", "vulnerable", "failed"])
def test_source_audit_fails_closed(tmp_path, monkeypatch, kind):
    dependencies = clean_report()
    if kind == "missing":
        dependencies.pop(0)
    elif kind == "skipped":
        dependencies[-1]["skip_reason"] = "advisory service unavailable"
    elif kind == "vulnerable":
        dependencies[-1]["vulns"] = [{"id": "TEST-transitive-vulnerability"}]
    with pytest.raises(SystemExit):
        run_audit(tmp_path, monkeypatch, dependencies, returncode=2 if kind == "failed" else 0)


def test_pillow_review_keeps_report_and_blocks_other_findings(tmp_path, monkeypatch, capsys):
    # Keep the scope explicit even after the next version bump.
    monkeypatch.setattr(audit_dependencies, "ROOT", tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["Pillow"]')
    (tmp_path / "launcher").mkdir()
    (tmp_path / "launcher/version.txt").write_text("2.0.2")
    (tmp_path / "run.py").write_text("from PIL import Image")
    advisory = {"id": "CVE-2026-137940", "aliases": ["GHSA-rr9w-vmjp-9cg9"], "fix_versions": []}
    pillow = {"name": "Pillow", "version": "13.0.0", "vulns": [advisory]}
    run_audit(tmp_path, monkeypatch, [pillow], returncode=1)
    assert "REVIEWED UPSTREAM LIMITATION: Pillow 13.0.0 CVE-2026-137940" in capsys.readouterr().out
    assert json.loads((tmp_path / "audit.json").read_text())["dependencies"] == [pillow]
    for change in ({"version": "13.0.1"}, {"vulns": [advisory, {"id": "OTHER"}]},
                   {"vulns": [dict(advisory, fix_versions=["13.0.1"])]}, {"skip_reason": "offline"}):
        with pytest.raises(SystemExit):
            run_audit(tmp_path, monkeypatch, [dict(pillow, **change)], returncode=1)
    assert not audit_dependencies.reviewed_pillow_advisory(dict(pillow, name="other"), advisory, "2.0.2")
    assert not audit_dependencies.reviewed_pillow_advisory(pillow, advisory, "2.0.3")
    (tmp_path / "anima_webui").mkdir()
    (tmp_path / "anima_webui/example.py").write_text("from PIL import ImageMath")
    with pytest.raises(SystemExit):
        run_audit(tmp_path, monkeypatch, [pillow], returncode=1)
