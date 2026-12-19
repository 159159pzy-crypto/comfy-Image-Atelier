"""Controlled local Python listener with real process, command line and directory identity."""
import asyncio
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from anima_webui.comfy import ComfyClient, ComfyError
from test_local_workbench import running_workbench


pytestmark = pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="native listener inspection")

_SERVICE = (Path(__file__).parent / "fixtures" / "workbench_environment.py").read_text(encoding="utf-8")


@contextmanager
def service(root, port=0, *options):
    root.mkdir(exist_ok=True)
    (root / "output").mkdir(exist_ok=True)
    (root / "folder_paths.py").touch()
    (root / "main.py").write_text(_SERVICE, encoding="utf-8")
    marker = root / "port"
    marker.unlink(missing_ok=True)
    args = [sys._base_executable, "-I", "-S", "-B", str(root / "main.py"), *options, "--port", str(port)]
    with subprocess.Popen(args, cwd=root.parent, stderr=subprocess.PIPE) as child:
        try:
            deadline = time.monotonic() + 10
            while not marker.is_file() or not marker.stat().st_size:
                if child.poll() is not None:
                    pytest.fail(child.stderr.read().decode(errors="replace"))
                if time.monotonic() > deadline:
                    pytest.fail("fixture did not start")
                time.sleep(0.03)
            yield int(marker.read_text())
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)


def test_verified_source_is_stable_across_processes_but_an_old_connection_cannot_rebind(tmp_path):
    async def run():
        root = tmp_path / "local"
        with service(root) as port:
            first = ComfyClient(f"http://127.0.0.1:{port}")
            identity = await first.verify_environment()
            assert first.environment_id == identity and identity
            assert await first.verify_environment(identity) == identity
            with pytest.raises(ComfyError):
                await first.verify_environment("wrong")
        try:
            with service(tmp_path / "foreign", port):
                with pytest.raises(ComfyError):
                    await first.submit({"prompt": {}})
                with pytest.raises(ComfyError):
                    await first.verify_environment(identity)
                assert first.environment_id is None
                assert not (tmp_path / "foreign" / "sent").exists()
        finally:
            await first.close()
        with service(root) as port:
            second = ComfyClient(f"http://127.0.0.1:{port}")
            try:
                assert await second.verify_environment(identity) == identity
                assert await second.submit({"prompt": {}}) == "test"
            finally:
                await second.close()
    asyncio.run(run())


@pytest.mark.parametrize("replaced", ["output", "root"])
def test_replacing_directory_at_same_path_invalidates_the_verified_connection(tmp_path, replaced):
    async def run():
        root = tmp_path / "local"
        output = tmp_path / "custom output"
        output.mkdir()
        with service(root, 0, "--output-directory", str(output)) as port:
            client = ComfyClient(f"http://127.0.0.1:{port}")
            try:
                await client.verify_environment()
                original = output if replaced == "output" else root
                original.rename(tmp_path / "old")
                original.mkdir()
                with pytest.raises(ComfyError):
                    await client.submit({"prompt": {}})
                assert client.environment_id is None
                assert not (root / "sent").exists() and not (tmp_path / "old" / "sent").exists()
            finally:
                await client.close()
    asyncio.run(run())


def test_online_but_empty_model_inventory_keeps_local_access_without_generation(tmp_path):
    with service(tmp_path / "local") as port, running_workbench(tmp_path, port) as (request, health):
        status = request("status")
        assert status["online"] and status["environment_id"] and status["instance_id"] == health["instance_id"]
        assert status["capabilities"]["environment_reachable"]
        assert status["capabilities"]["local_read"] and status["capabilities"]["local_write"]
        assert not status["capabilities"]["generate"]
        proof = request("launcher-health")
        assert proof["environment_id"] == status["environment_id"]
        assert proof["environment_root"] == str(tmp_path / "local")
        assert proof["environment_pid"] > 0 and proof["environment_started"] > 0
        assert request("history")["available"]


def test_launcher_proof_binds_to_process_start_and_directory(tmp_path):
    root = tmp_path / "local"
    with service(root) as port:
        with running_workbench(tmp_path, port) as (request, _):
            assert request("status")["online"]
            proof = request("launcher-health")
        for directory, change, online in [(root, 0, True), (root, 1, False), (tmp_path, 0, False)]:
            with running_workbench(
                tmp_path, port, "--comfy-root", str(directory), "--comfy-pid", str(proof["environment_pid"]),
                "--comfy-started", str(proof["environment_started"] + change),
            ) as (request, _):
                assert request("status")["online"] is online
                assert request("history")["available"]
