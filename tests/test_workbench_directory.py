"""Exercise actual writer ownership across the two entry points and a restart."""
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from anima_webui.server import HISTORY_KEY, create_app
from anima_webui.persistence import StorageReadOnlyError
from anima_webui.workbench_directory import WorkbenchBusy
from anima_webui.workflow import DEFAULT_SETTINGS
from test_server import FakeComfy, _write_fake_tools


ROOT = Path(__file__).resolve().parents[1]


def test_marker_replaced_during_open_cannot_authorize_a_history_write(tmp_path, monkeypatch):
    from anima_webui.history import HistoryStore

    async def run():
        path = tmp_path / "history.sqlite3"
        store = HistoryStore(path)
        marker = path.with_name(f".{path.name}.atelier")
        other = tmp_path / "new-marker"
        other.write_bytes(marker.read_bytes())
        open_file = Path.open
        changed = []

        def replace_on_open(file, *args, **kwargs):
            if file == marker and not changed:
                other.replace(marker)
                changed.append(True)
            return open_file(file, *args, **kwargs)

        try:
            with monkeypatch.context() as context:
                context.setattr(Path, "open", replace_on_open)
                with pytest.raises(StorageReadOnlyError):
                    await store._call(store.check_identity)
            assert changed and store.read_only_reason
        finally:
            await store.close()

    asyncio.run(run())


def command(data, tools, port, *, desktop=False):
    entry = ["run.py", "--shutdown-token", "local-test-only"] if desktop else ["-m", "anima_webui"]
    return [sys.executable, "-B", "-X", "utf8", *entry, "--no-browser", "--port", str(port),
            "--data-dir", str(data), "--anima-tools-dir", str(tools),
            "--comfy-url", "http://127.0.0.1:1"]


def rejected(args):
    return subprocess.run(args, cwd=ROOT, capture_output=True, timeout=10,
                          encoding="utf-8", errors="replace")


@pytest.mark.parametrize("desktop", [True, False])
def test_competing_launch_does_not_interrupt_or_write(tmp_path, desktop):
    async def run():
        tools = _write_fake_tools(tmp_path)
        data = tmp_path / "data"
        app = create_app(comfy=FakeComfy(), data_dir=data, anima_tools_dir=tools)
        async with TestClient(TestServer(app)):
            await app[HISTORY_KEY].create_batch("in-flight", 1, DEFAULT_SETTINGS)
            before = (data / "history.sqlite3").read_bytes()
            equivalent = data / ".." / data.name
            result = await asyncio.to_thread(rejected, command(equivalent, tools, 0, desktop=desktop))
            assert (await app[HISTORY_KEY].get_batch("in-flight"))["status"] == "running"
            assert (data / "history.sqlite3").read_bytes() == before
            assert not (data / "webui.log").exists()
            assert result.returncode != 0 and "资料目录" in result.stderr
            other = create_app(comfy=FakeComfy(), data_dir=tmp_path / "other", anima_tools_dir=tools)
            async with TestClient(TestServer(other)) as peer:
                assert (await peer.get("/api/launcher-health")).status == 200
        reopened = create_app(comfy=FakeComfy(), data_dir=data, anima_tools_dir=tools)
        async with TestClient(TestServer(reopened)):
            assert (await reopened[HISTORY_KEY].get_batch("in-flight"))["status"] == "interrupted"
    asyncio.run(run())


def test_taken_port_leaves_foreign_listener_and_data_untouched(tmp_path):
    tools = _write_fake_tools(tmp_path)
    data = tmp_path / "data"
    with socket.create_server(("127.0.0.1", 0)) as foreign:
        address = foreign.getsockname()
        assert rejected(command(data, tools, address[1], desktop=True)).returncode != 0
        with socket.create_connection(address, timeout=2):
            foreign.accept()[0].close()
    assert not (data / "history.sqlite3").exists()
    assert not (data / "webui.log").exists()


def test_desktop_command_holds_lock_until_authenticated_exit(tmp_path):
    tools = _write_fake_tools(tmp_path)
    data = tmp_path / "data"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}/api/launcher-"
    http = build_opener(ProxyHandler({}))
    with subprocess.Popen(command(data, tools, port, desktop=True), cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    pytest.fail(process.stderr.read().decode("utf-8", "replace"))
                try:
                    with http.open(url + "health", timeout=1) as response:
                        health = json.load(response)
                    break
                except (URLError, TimeoutError):
                    time.sleep(0.05)
            else:
                pytest.fail("workbench did not start")
            assert Path(health["data_dir"]) == data.resolve() and health["idle_shutdown_supported"]
            second = rejected(command(data, tools, 0))
            assert second.returncode and "资料目录" in second.stderr
            stop = Request(url + "shutdown", data=b'{"token":"local-test-only"}',
                           headers={"Content-Type": "application/json"})
            with http.open(stop, timeout=5) as response:
                assert json.load(response)["stopping"]
            assert process.wait(timeout=8) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=8)


def test_alias_history_cannot_recover_a_running_batch(tmp_path):
    async def run():
        tools = _write_fake_tools(tmp_path)
        data = tmp_path / "data"
        app = create_app(comfy=FakeComfy(), data_dir=data, anima_tools_dir=tools)
        async with TestClient(TestServer(app)):
            await app[HISTORY_KEY].create_batch("owned", 1, DEFAULT_SETTINGS)
            other = tmp_path / "other"
            other.mkdir()
            os.link(data / "history.sqlite3", other / "history.sqlite3")
            peer = create_app(comfy=FakeComfy(), data_dir=other, anima_tools_dir=tools)
            async with TestClient(TestServer(peer)):
                assert not peer[HISTORY_KEY].available
                assert (await app[HISTORY_KEY].get_batch("owned"))["status"] == "running"
    asyncio.run(run())


def test_startup_error_does_not_strand_writer(tmp_path):
    async def fail(_):
        raise OSError("unavailable import directory")

    async def run():
        args = dict(comfy=FakeComfy(), data_dir=tmp_path / "data", anima_tools_dir=_write_fake_tools(tmp_path))
        app = create_app(**args)
        app.on_startup.append(fail)
        runner = web.AppRunner(app)
        try:
            with pytest.raises(OSError, match="unavailable"):
                await runner.setup()
        finally:
            await runner.cleanup()
        async with TestClient(TestServer(create_app(**args))) as client:
            assert (await client.get("/api/launcher-health")).status == 200
    asyncio.run(run())


def test_other_library_with_same_filename_is_not_our_queue(tmp_path):
    async def run():
        tools = _write_fake_tools(tmp_path)
        first, second = tmp_path / "first", tmp_path / "second"
        for path in (first, second):
            app = create_app(comfy=FakeComfy(), data_dir=path, anima_tools_dir=tools)
            async with TestClient(TestServer(app)):
                await app[HISTORY_KEY].create_batch(path.name, 1, DEFAULT_SETTINGS)
        shutil.copyfile(second / "history.sqlite3", first / "history.sqlite3")
        peer = create_app(comfy=FakeComfy(), data_dir=first, anima_tools_dir=tools)
        async with TestClient(TestServer(peer)):
            assert not peer[HISTORY_KEY].available
        assert (first / "history.sqlite3").read_bytes() == (second / "history.sqlite3").read_bytes()
    asyncio.run(run())


def test_shutdown_reserves_directory_until_listener_closes(tmp_path):
    async def run():
        args = dict(comfy=FakeComfy(), data_dir=tmp_path / "data", anima_tools_dir=_write_fake_tools(tmp_path))
        app = create_app(**args, shutdown_token="test")
        with patch("anima_webui.server.os._exit"):
            async with TestClient(TestServer(app)) as client:
                assert (await client.post("/api/launcher-shutdown", json={"token": "test"})).status == 200
                assert (await client.post("/api/prompt-rules", json={"from": "a", "to": "b"})).status == 503
                with pytest.raises(WorkbenchBusy):
                    create_app(**args)
            async with TestClient(TestServer(create_app(**args))) as second:
                assert (await second.get("/api/config")).status == 200
    asyncio.run(run())


def test_failed_construction_is_not_a_restart(tmp_path):
    async def run():
        args = dict(comfy=FakeComfy(), data_dir=tmp_path / "data", anima_tools_dir=_write_fake_tools(tmp_path))
        app = create_app(**args)
        async with TestClient(TestServer(app)):
            await app[HISTORY_KEY].create_batch("current", 1, DEFAULT_SETTINGS)
        path = tmp_path / "data" / "history.sqlite3"
        before = path.read_bytes()
        with patch("anima_webui.server.PromptCatalog", side_effect=RuntimeError("bad catalog")):
            with pytest.raises(RuntimeError, match="bad catalog"):
                create_app(**args)
        assert path.read_bytes() == before
        path.rename(path.with_suffix(".moved"))
    asyncio.run(run())


def test_explicit_memory_history_still_owns_the_data_directory(tmp_path):
    async def run():
        data = tmp_path / "data"
        options = dict(comfy=FakeComfy(), data_dir=data, history_path=":memory:",
                       anima_tools_dir=_write_fake_tools(tmp_path))
        app = create_app(**options)
        async with TestClient(TestServer(app)):
            assert app[HISTORY_KEY].available
            with pytest.raises(WorkbenchBusy):
                create_app(**options)
            assert not (data / "history.sqlite3").exists()
    asyncio.run(run())


def test_crashed_owner_releases_directory_for_one_recovery(tmp_path):
    tools = _write_fake_tools(tmp_path)
    data = tmp_path / "data"
    script = """
import asyncio, os, sys
from anima_webui.server import create_app, HISTORY_KEY
from anima_webui.workflow import DEFAULT_SETTINGS
app = create_app(data_dir=sys.argv[1], anima_tools_dir=sys.argv[2])
asyncio.run(app[HISTORY_KEY].create_batch('unfinished', 1, DEFAULT_SETTINGS))
os._exit(19)
"""
    result = subprocess.run([sys.executable, "-B", "-c", script, str(data), str(tools)],
                            cwd=ROOT, timeout=15)
    assert result.returncode == 19

    async def reopen():
        app = create_app(data_dir=data, anima_tools_dir=tools, comfy=FakeComfy())
        async with TestClient(TestServer(app)):
            return await app[HISTORY_KEY].get_batch("unfinished")
    first = asyncio.run(reopen())
    assert first["status"] == "interrupted"
    assert asyncio.run(reopen()) == first


@pytest.mark.parametrize("state", ["lost", "orphan", "corrupt", "empty", "future", "foreign", "damaged-journal",
                                   "lora_library.json", "favorites-lifecycle-anima.json", "catalog_natural_text.json"])
def test_suspicious_history_never_becomes_a_fresh_queue(tmp_path, state):
    tools = _write_fake_tools(tmp_path)
    data = tmp_path / "data"
    path = data / "history.sqlite3"
    sidecar = data / "history.sqlite3-journal"

    async def run():
        data.mkdir()
        if state in {"lost", "future", "damaged-journal"}:
            initial = create_app(comfy=FakeComfy(), data_dir=data, anima_tools_dir=tools)
            async with TestClient(TestServer(initial)):
                await initial[HISTORY_KEY].create_batch("in-flight", 1, DEFAULT_SETTINGS)
        if state == "lost":
            path.unlink()
        elif state == "empty":
            path.touch()
        elif state == "future":
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA user_version=9999")
        elif state == "foreign":
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        elif state == "corrupt":
            path.write_bytes(b"damaged history")
        elif state.endswith(".json"):
            (data / state).write_bytes(b"{}")
        if state in {"orphan", "corrupt", "damaged-journal"}:
            sidecar.write_bytes(b"unresolved sidecar")
        protected = {p: p.read_bytes() for p in data.glob("history.sqlite3*")}
        for _ in range(2):
            comfy = FakeComfy()
            app = create_app(comfy=comfy, data_dir=data, anima_tools_dir=tools)
            async with TestClient(TestServer(app)) as client:
                status = (await (await client.get("/api/config")).json())["storage_status"]["history"]
                assert status["read_only"] and not status["available"] and status["reason"]
                assert not (await (await client.get("/api/history")).json())["available"]
                with pytest.raises(StorageReadOnlyError):
                    await app[HISTORY_KEY].create_batch("unsafe", 1, DEFAULT_SETTINGS)
                assert not comfy.submissions
            assert {p: p.read_bytes() for p in data.glob("history.sqlite3*")} == protected
    asyncio.run(run())
