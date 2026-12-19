"""Local access and generation ownership are separate from shutdown credentials."""
import json
import os
import socket
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from test_workbench_directory import ROOT, command


@contextmanager
def running_workbench(tmp_path, comfy_port, *options):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    args = command(tmp_path / "library", tmp_path / "removed", port, desktop=True)
    args[-1] = f"http://127.0.0.1:{comfy_port}"
    http = build_opener(ProxyHandler({}))

    def request(path, body=None):
        value = Request(f"http://127.0.0.1:{port}/api/{path}",
                        data=None if body is None else json.dumps(body).encode(),
                        headers={"Content-Type": "application/json"})
        with http.open(value, timeout=5) as response:
            return json.load(response)

    request.origin = f"http://127.0.0.1:{port}"
    request.shutdown_body = {"token": "local-test-only"}
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            [*args, *options], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=errors) as process:
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    errors.seek(0)
                    pytest.fail(errors.read().decode("utf-8", "replace"))
                try:
                    health = request("launcher-health")
                    break
                except (URLError, TimeoutError):
                    time.sleep(0.05)
            else:
                pytest.fail("workbench did not start")
            try:
                assert health["pid"] > 0  # Windows venv redirector may be the parent.
                yield request, health
            finally:
                # Closing Chromium can leave a local search finishing. Respect
                # the normal idle guard and retry only its explicit refusal.
                until = time.monotonic() + 15
                while True:
                    try:
                        assert request("launcher-shutdown", request.shutdown_body)["stopping"]
                        break
                    except HTTPError as error:
                        if error.code != 409 or time.monotonic() >= until:
                            raise
                        error.close()
                        time.sleep(0.1)
                assert process.wait(timeout=10) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


@pytest.mark.parametrize("mapping", [None, "{", "null", '["unexpected"]', '{"a":"../a"}', '{"a":"a","a":"b"}'])
def test_missing_or_broken_launch_mapping_is_local_only(tmp_path, mapping):
    path = tmp_path / "mapping.json"
    if mapping is not None:
        path.write_text(mapping, encoding="utf-8")
    with socket.create_server(("127.0.0.1", 0)) as foreign, running_workbench(
            tmp_path, foreign.getsockname()[1], "--resource-paths", str(path)) as (request, health):
        assert request("history")["available"] is True
        assert any("映射" in warning for warning in request("config")["warnings"])
        status = request("status")
        assert status["online"] is False and status["environment_id"] is None
        assert status["capabilities"] == health["capabilities"] == {
            "local_read": True, "local_write": True, "environment_reachable": False,
            "creative_read": True, "creative_write": True,
            "generate": False, "idle_shutdown": True,
        }
        with pytest.raises(HTTPError) as blocked:
            request("batches", {})
        assert blocked.value.code == 503 and "映射" in json.load(blocked.value)["error"]
        foreign.setblocking(False)
        with pytest.raises(BlockingIOError):
            foreign.accept()
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == mapping


def test_switch_shutdown_rechecks_the_owner_and_the_current_freeze_in_a_real_process(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as foreign:
        with running_workbench(tmp_path, foreign.getsockname()[1], "--local-only") as (request, health):
            assert health["switch_supported"] and health["switch_id"] is None
            token = request.shutdown_body
            proof = {**token, "instance_id": health["instance_id"], "switch_id": uuid.uuid4().hex}
            assert request("launcher-switch", {**proof, "action": "wait"})["status"] == "ready"
            request.shutdown_body = proof
            for stale in (token, {**proof, "instance_id": uuid.uuid4().hex}, {**proof, "switch_id": uuid.uuid4().hex}):
                with pytest.raises(HTTPError) as denied:
                    request("launcher-shutdown", stale)
                assert denied.value.code == 409
                denied.value.close()
            assert request("launcher-switch", {**proof, "action": "cancel"})["status"] == "cancelled"
            request.shutdown_body = token
            with pytest.raises(HTTPError) as cancelled:
                request("launcher-shutdown", proof)
            assert cancelled.value.code == 409
            cancelled.value.close()
            active = {**proof, "switch_id": uuid.uuid4().hex}
            assert request("launcher-switch", {**active, "action": "wait"})["status"] == "ready"
            request.shutdown_body = active
            current = request("launcher-health")
            assert current["switch_id"] == active["switch_id"] and current["switch_status"] == "ready"
            assert request("history")["available"] is True
        # The fixture verifies a clean exit. The new process has no inherited
        # freeze, even though it opens the same library.
        with running_workbench(tmp_path, foreign.getsockname()[1], "--local-only") as (request, next_health):
            assert next_health["instance_id"] != health["instance_id"]
            assert next_health["library_id"] == health["library_id"]
            assert next_health["switch_id"] is None
        foreign.setblocking(False)
        with pytest.raises(BlockingIOError):
            foreign.accept()


def test_local_mode_does_not_probe_comfy_and_has_a_fresh_instance_on_restart(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as foreign:
        previous = None
        for _ in range(2):
            with running_workbench(tmp_path, foreign.getsockname()[1], "--local-only") as (request, health):
                assert health["local_only"] is True
                assert request("status")["capabilities"]["generate"] is False
                again = request("launcher-health")
                assert again["instance_id"] == health["instance_id"] and health["instance_id"]
                if previous:
                    assert health["instance_id"] != previous["instance_id"]
                    assert health["library_id"] == previous["library_id"]
                previous = health
        foreign.setblocking(False)
        with pytest.raises(BlockingIOError):
            foreign.accept()


@pytest.mark.skipif(os.environ.get("ANIMA_BROWSER_TESTS") != "1", reason="requires Chromium")
def test_offline_browser_can_edit_reload_and_browse_history():
    from pathlib import Path
    from playwright.sync_api import expect, sync_playwright

    with tempfile.TemporaryDirectory() as root, socket.create_server(("127.0.0.1", 0)) as foreign, running_workbench(
            Path(root), foreign.getsockname()[1], "--resource-paths", str(Path(root) / "missing.json")
    ) as (request, health), sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("ANIMA_BROWSER_CHANNEL") or None)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route("**/*", lambda route: route.continue_()
                          if route.request.url.startswith(request.origin + "/") else route.abort())
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(request.origin)
            page.wait_for_function("initialized || !document.getElementById('appError').hidden")
            expect(page.locator("#appError")).to_be_hidden()
            expect(page.locator("#historyCount")).to_contain_text("张图片")
            page.locator("#singleWorkbenchTab").click()
            page.locator("#single_positive_prompt").fill("quiet river, pine forest")
            page.wait_for_function("""() =>
                JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY))?.drafts.single.anima
                    ?.settings.single.positive_prompt === 'quiet river, pine forest'""")
            page.reload()
            page.wait_for_function("initialized")
            expect(page.locator("#single_positive_prompt")).to_have_value("quiet river, pine forest")
            expect(page.locator("#startButton")).to_be_disabled()
            expect(page.locator("#connection")).to_contain_text("离线")
            assert request("launcher-health")["instance_id"] == health["instance_id"]
            assert not errors
            foreign.setblocking(False)
            with pytest.raises(BlockingIOError):
                foreign.accept()
        finally:
            browser.close()
