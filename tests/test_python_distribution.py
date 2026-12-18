from pathlib import Path, PurePosixPath
from types import SimpleNamespace
import tomllib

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
    assert "pool_defaults/*.json" in config["package-data"]["anima_webui"]
    packaged = files("anima_webui") / "pool_defaults"
    assert (packaged / "pose.json").is_file()
    assert (packaged / "expression.json").is_file()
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
    assert server._application_root() == site
    monkeypatch.setattr(server, "APP_DIR", site)
    assert server._default_data_dir(site) == site / "data"
