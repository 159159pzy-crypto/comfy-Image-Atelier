from pathlib import Path, PurePosixPath
import shutil
import sys
from types import SimpleNamespace
import tomllib

import pytest

from anima_webui import server
from importlib.resources import files


def test_python_distribution_declares_runtime_resources():
    root = Path(__file__).resolve().parents[1]
    frontend = {p for folder in ("static", "templates") for p in (root / folder).rglob("*") if p.is_file()}
    config = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["tool"]["setuptools"]
    included = {root / folder.removeprefix("share/comfy-image-atelier/") / p.name
                for folder, patterns in config["data-files"].items()
                for pattern in patterns for p in root.glob(pattern)}
    assert frontend <= included
    patterns = config["package-data"]["anima_webui"]
    assert "pool_defaults/*.json" in patterns
    package = root / "anima_webui"
    resources = {p for pattern in patterns for p in package.glob(pattern)}
    # New lookup tables must reach the installed wheel, even when missing
    # translations or defaults would merely degrade the UI instead of crashing.
    assert {p for p in package.rglob("*.json") if p.is_file()} <= resources
    assert (files("anima_webui") / "zh_names.json").is_file()
    packaged = files("anima_webui") / "pool_defaults"
    assert (packaged / "pose.json").is_file()
    assert not (packaged / "expression.json").is_file()
    manifest = (root / "MANIFEST.in").read_text("utf-8").splitlines()
    assert {"include run.py", "include scripts/build_prompt_editor_dictionary.py",
            "include scripts/build_pool_defaults.py", "recursive-include anima_webui/pool_defaults *.json"} <= set(manifest)


def test_wheel_and_source_resource_locations(tmp_path, monkeypatch):
    site = tmp_path / "lib" / "site-packages"
    site.mkdir(parents=True)
    marker = PurePosixPath("share/comfy-image-atelier/static/index.html")
    installed_page = tmp_path / marker
    installed_page.parent.mkdir(parents=True)
    installed_page.touch()
    record = PurePosixPath("../..") / marker
    dist = SimpleNamespace(files=[record], locate_file=lambda p: site / p)
    monkeypatch.setattr(server, "_SOURCE_ROOT", site)
    monkeypatch.setattr(server, "distribution", lambda _: dist)
    installed = installed_page.parent.parent
    assert server._application_root() == installed
    monkeypatch.setattr(server, "APP_DIR", installed)
    assert server._default_data_dir(installed) != installed / "data"

    target_page = site / marker
    target_page.parent.mkdir(parents=True)
    target_page.touch()
    assert server._application_root() == target_page.parent.parent

    (site / "run.py").touch()
    (site / "static").mkdir()
    (site / "static/index.html").touch()
    # These generic paths can be supplied by an unrelated distribution.
    (site / "pyproject.toml").write_text('[project]\nname = "another-tool"\n', encoding="utf-8")
    assert server._application_root() == target_page.parent.parent
    shutil.copyfile(Path(__file__).resolve().parents[1] / "pyproject.toml", site / "pyproject.toml")
    assert server._application_root() == site
    monkeypatch.setattr(server, "APP_DIR", site)
    assert server._default_data_dir(site) == site / "data"


@pytest.mark.parametrize("fault", ["missing-index", "missing-record", "foreign-record", "missing-templates", "missing-app"])
def test_broken_wheel_never_chooses_source_data_or_opens_a_library(tmp_path, monkeypatch, fault):
    site = tmp_path / "lib" / "site-packages"
    site.mkdir(parents=True)
    installed = tmp_path / "share/comfy-image-atelier"
    marker = PurePosixPath("../../share/comfy-image-atelier/static/index.html")
    owner = site
    if fault == "foreign-record":
        owner = tmp_path / "another/lib/site-packages"
        owner.mkdir(parents=True)
        installed = tmp_path / "another/share/comfy-image-atelier"
    (installed / "static").mkdir(parents=True)
    if fault != "missing-index":
        (installed / "static/index.html").write_text("<html></html>", encoding="utf-8")
    if fault != "missing-app":
        (installed / "static/app.js").write_text("void 0", encoding="utf-8")
    if fault != "missing-templates":
        shutil.copytree(Path(__file__).resolve().parents[1] / "templates", installed / "templates")
    dist = SimpleNamespace(files=None if fault == "missing-record" else [marker], locate_file=lambda p: owner / p)
    monkeypatch.setattr(server, "_SOURCE_ROOT", site)
    monkeypatch.setattr(server, "distribution", lambda _: dist)
    monkeypatch.setattr(server, "APP_DIR", server._application_root())
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "local"))
    monkeypatch.setattr(sys, "argv", ["anima_webui", "--port", "0", "--local-only", "--no-browser"])
    monkeypatch.setattr(server.web, "run_app", lambda *a, **kw: pytest.fail("served an incomplete bundle"))
    with pytest.raises(SystemExit, match="工作台资源"):
        server.main()
    assert server.APP_DIR != site
    if fault == "foreign-record":
        assert server.APP_DIR != installed
    assert not (site / "data").exists()
    assert not (tmp_path / "local").exists()


def test_target_without_share_cannot_use_a_nearby_installation(tmp_path, monkeypatch):
    # pip --target preserves the relative RECORD entry of its staging prefix.
    target = tmp_path / "prefix" / "custom" / "target"
    target.mkdir(parents=True)
    marker = PurePosixPath("../../share/comfy-image-atelier/static/index.html")
    foreign = tmp_path / "prefix/share/comfy-image-atelier/static"
    foreign.mkdir(parents=True)
    (foreign / "index.html").touch()
    monkeypatch.setattr(server, "_SOURCE_ROOT", target)
    monkeypatch.setattr(server, "distribution", lambda _: SimpleNamespace(files=[marker], locate_file=lambda p: target / p))
    assert server._application_root() == target / "share/comfy-image-atelier"


def test_template_preflight_keeps_editor_recovery_and_protects_explicit_data(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "static").mkdir()
    for name in ("app.js", "index.html"):
        shutil.copyfile(root / "static" / name, tmp_path / "static" / name)
    # A missing optional module must leave the shell's retry and history actions usable.
    shutil.copytree(root / "templates", tmp_path / "templates")
    assert server._startup_templates(tmp_path).is_v2
    (tmp_path / "templates/workflow_api_v2.json").write_text("{", encoding="utf-8")
    library = tmp_path / "library"
    monkeypatch.setattr(server, "APP_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run.py", "--data-dir", str(library), "--select-data", "current"])
    with pytest.raises(SystemExit, match="工作台资源"):
        server.main()
    assert not library.exists()
