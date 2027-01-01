"""Full-page Chromium checks against a temporary app and a network-free Comfy fake.

Opt in with ANIMA_BROWSER_TESTS=1; the ordinary quality matrix needs no browser.
Response gates control ordering without timing sleeps or replacing app functions.
"""
import asyncio
import errno
import importlib
import io
import json
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_server import APP_DIR, FakeComfy, _write_fake_tools  # noqa: E402
from generation_client import approved_fixture_models  # noqa: E402
from anima_webui.comfy import ComfyAborted, ComfyResultUnavailable  # noqa: E402
from anima_webui.server import CATALOG_KEY, CUSTOM_PROMPTS_KEY, MANAGER_KEY, PROMPT_RULES_KEY, STYLE_PRESETS_KEY, create_app  # noqa: E402


@dataclass
class ResponseGate:
    method: str
    path: str
    profile: str = ""
    error: bool = False
    claimed: bool = False
    cancelled: bool = False
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)


class BrowserComfy(FakeComfy):
    async def object_info(self):
        # This fixture intentionally has no optional prompt-assistant/tagger nodes.
        return {}


def empty_motif_fixture(test):
    test.empty_motif_library = True
    return test


def first_model_use(test):
    test.first_model_use = True
    return test


def launcher_owned(test):
    test.launcher_owned = True
    return test


def browser_socket(host, port, family):
    """Bind once in the dynamic/private range. On some hosts port zero
    yields a service port such as 6667 that Chromium refuses to navigate to.
    The bound socket goes directly to aiohttp, with no probe/rebind race.
    """
    for attempt in range(32):
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((host, port or 49152 + secrets.randbelow(16384)))
            return sock
        except OSError as error:
            sock.close()
            if port or attempt == 31 or error.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "set ANIMA_BROWSER_TESTS=1 for Chromium integration")
class WorkbenchRaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="atelier-browser-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.gates = []
        self.requests = []
        self.comfy = BrowserComfy()
        test_method = getattr(self, self._testMethodName)
        self.switch_token = secrets.token_hex(32) if getattr(test_method, "launcher_owned", False) else None
        motif_pack = (patch("anima_webui.krea_motifs._read_defaults", return_value={})
                      if getattr(test_method, "empty_motif_library", False) else nullcontext())
        with motif_pack:
            self.app = create_app(app_dir=APP_DIR, comfy=self.comfy, data_dir=self.root / "data",
                                  common_dimensions_path=self.root / "dimensions.json",
                                  anima_tools_dir=_write_fake_tools(self.root), shutdown_token=self.switch_token)
        if not getattr(test_method, "first_model_use", False):
            await approved_fixture_models(self.app)

        @web.middleware
        async def gate_responses(request, handler):
            self.requests.append((request.method, request.path))
            gate = next((gate for gate in self.gates if not gate.claimed and gate.method == request.method
                         and gate.path == request.path and (not gate.profile or request.query.get("model_profile") == gate.profile)), None)
            if gate is not None:
                gate.claimed = True
            response = await handler(request)
            if gate is not None:
                gate.entered.set()
                try:
                    await gate.release.wait()
                except asyncio.CancelledError:
                    # Read gates deliberately abort their HTTP request when the
                    # user changes context. The server handler may stop too.
                    gate.cancelled = True
                    raise
                finally:
                    gate.finished.set()
                if gate.error:
                    return web.json_response({"error": "delayed old preview failure"}, status=400)
            return response

        self.app.middlewares.insert(0, gate_responses)
        self.server = TestServer(self.app, socket_factory=browser_socket)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.origin = str(self.server.make_url(""))
        api = importlib.import_module("playwright.async_api")
        self.expect = api.expect
        self.playwright = await api.async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch(channel=os.environ.get("ANIMA_BROWSER_CHANNEL") or None)
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context(viewport={"width": 1440, "height": 1000}, reduced_motion="reduce")
        self.addAsyncCleanup(self.context.close)

        async def local_only(route):
            if route.request.url.startswith(self.origin + "/"):
                await route.continue_()
            else:
                await route.abort()
        await self.context.route("**/*", local_only)
        await self.context.tracing.start(screenshots=True, snapshots=True)
        self.page = await self.context.new_page()
        self.page_errors = []
        self.page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        await self.page.goto(self.origin)
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.expect(self.page.locator("#appError")).to_be_hidden()
        await self.page.wait_for_function("typeof stylePresetProfile !== 'undefined' && stylePresetProfile === 'anima'")

    async def asyncTearDown(self):
        for gate in self.gates:
            gate.release.set()
        if hasattr(self, "context"):
            artifacts = APP_DIR / "output" / "playwright"
            artifacts.mkdir(parents=True, exist_ok=True)
            if hasattr(self, "page") and not self.page.is_closed():
                await self.page.screenshot(path=str(artifacts / f"{self._testMethodName}.png"))
            await self.context.tracing.stop(path=str(artifacts / f"{self._testMethodName}.zip"))
        expected = getattr(self, "expected_fake_submissions", 0)
        self.assertEqual(len(self.comfy.submissions), expected)
        requests = getattr(self, "expected_batch_requests", expected) + getattr(self, "receipt_retries", 0)
        self.assertEqual(self.requests.count(("POST", "/api/batches")), requests)
        self.assertEqual(getattr(self, "page_errors", []), [])

    def hold(self, method, path, **kwargs):
        gate = ResponseGate(method, path, **kwargs)
        self.gates.append(gate)
        return gate

    async def entered(self, gate):
        await asyncio.wait_for(gate.entered.wait(), 10)

    async def release(self, gate):
        gate.release.set()
        await asyncio.wait_for(gate.finished.wait(), 10)
        # A roundtrip through the real event loop, not an arbitrary delay.
        await self.page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

    async def open_import(self):
        if not await self.page.locator("#poolDrawer.open").count():
            await self.page.locator('[data-manage="pose"]').click()
        await self.page.locator("#importCustom").click()
        await self.expect(self.page.locator("#importDialog")).to_be_visible()

    async def test_profile_directory_uses_config_and_rejects_unknown_before_editing(self):
        page = self.page
        result = await page.evaluate("""() => {
            const before = JSON.stringify(readSettings());
            const errors = [];
            for (const marker of [null, "", "new-krea2", "__proto__", "future"]) {
                try { applySettings({...readSettings(), model_profile: marker}); }
                catch (error) { errors.push(error.code); }
            }
            return {same: before === JSON.stringify(readSettings()), errors,
                    profiles: Array.from(ui.model_profile.options, option => option.value),
                    aliases: ["Anima1", "Krea 2", "krea-2", "moss"].map(value => normalizeProfileId(value))};
        }""")
        self.assertTrue(result["same"])
        self.assertEqual(result["errors"], ["unknown_model_profile"] * 5)
        self.assertEqual(result["profiles"], ["anima", "krea2", "moss_image"])
        self.assertEqual(result["aliases"], ["anima", "krea2", "krea2", "moss_image"])
        await self.switch_profile("moss_image")
        await page.locator("#mossPromptSource").select_option("krea_cards")
        self.assertTrue(await page.evaluate("kreaCastActive()"))
        await page.locator("#mossPromptSource").select_option("anima_tags")
        self.assertFalse(await page.evaluate("kreaCastActive()"))
        await page.locator("#singleWorkbenchTab").click()
        self.assertEqual(await page.evaluate("readSettings().model_profile"), "moss_image")

    async def test_local_lora_selection_and_usage_without_manager(self):
        from test_local_lora_catalog import LocalOnlyPeer
        from anima_webui.server import LORA_TRIGGER_OVERRIDES_KEY

        peer = LocalOnlyPeer(self.root)
        self.addAsyncCleanup(peer.close)
        other_resources = self.comfy.resource_classifications

        async def classify(kind, *, refresh=False):
            if kind == "loras":
                return await peer.resource_classifications(kind, refresh=refresh)
            return await other_resources(kind, refresh=refresh)

        self.comfy.resource_classifications = classify
        await self.page.reload()
        await self.page.wait_for_function("initialized && loraInventoryLoaded")
        await self.page.locator(".lora-section > summary").click()
        await self.page.locator("#addLora").click()
        await self.page.locator("#lmExpandCompact").click()
        card = self.page.locator("#lmCatalog .lm-card").filter(has_text="Local artist")
        add = card.locator(".lm-card-add")
        await add.click()
        await self.expect(add).to_have_attribute("aria-label", "移出当前配置 Local artist")
        await self.expect(card.locator(".lm-card-star")).to_be_disabled()
        # Select a usage on the cached card before the fresh detail response arrives.
        # A new trigger word proves the response was rendered before we try to save.
        await self.app[LORA_TRIGGER_OVERRIDES_KEY].set(peer.filename, ["fresh-style"])
        gate = self.hold("GET", "/api/lora-library/items/" + await card.get_attribute("data-lm-card"))
        await card.locator(".lm-card-open").click()
        await self.entered(gate)
        detail = self.page.locator("#lmDetail")
        await self.expect(detail).to_contain_text("artist-style")
        usage = detail.get_by_role("combobox", name="artist.safetensors 的用途")
        await usage.select_option("exclude")
        await self.release(gate)
        await self.expect(detail).to_contain_text("fresh-style")
        await self.expect(usage).to_have_value("exclude")
        await detail.get_by_role("button", name="保存用途").click()
        await self.expect(detail).to_contain_text("手动用途：排除全部用途")
        await detail.get_by_role("button", name="恢复自动识别").click()
        await self.expect(card.locator(".lm-card-add")).to_be_visible()
        await self.expect(detail.get_by_role("button", name="恢复自动识别")).to_have_count(0)
        await self.expect(usage).to_have_value("")

    async def choose_file(self, name):
        content = {"items": [{"section": "pose", "title": name, "prompt": f"pose {name}", "groups": ["Examples"]}]}
        await self.page.locator("#importFile").set_input_files({"name": name + ".json", "mimeType": "application/json",
                                                               "buffer": json.dumps(content).encode()})

    async def preview_ready(self, name):
        await self.expect(self.page.locator("#importHint")).to_contain_text(name + ".json · 已完成校验")
        await self.expect(self.page.locator("#commitImport")).to_be_enabled()

    async def open_presets(self):
        if not await self.page.locator(".preset-section").get_attribute("open") == "":
            await self.page.locator(".preset-section > summary").click()
        await self.expect(self.page.locator("#manageStylePresets")).to_be_visible()

    async def new_preset(self, name):
        await self.open_presets()
        await self.page.locator("#savePreset").click()
        await self.expect(self.page.locator("#stylePresetEditor")).to_be_visible()
        await self.page.locator("#stylePresetName").fill(name)

    async def close_preset_editor(self):
        await self.page.locator("#stylePresetEditor .spm-heading button").click()
        await self.expect(self.page.locator("#stylePresetEditor")).to_be_hidden()

    async def switch_profile(self, profile):
        await self.page.locator("#model_profile").select_option(profile)
        await self.page.wait_for_function("profile => currentProfile() === profile && stylePresetProfile === profile", arg=profile)

    async def resource_fixture(self, seed_models):
        """Exercise real editor events against an explicit resolver contract, never GPU work."""
        response = await self.context.request.get(self.origin + "/api/resources?model_profile=anima")
        payload = await response.json()
        catalog = []
        for profile in ("anima", "krea2"):
            definition = payload["model_profiles"][profile]
            for kind, resource_field, role in (("models", "model_name", "model"), ("clips", "clip_name", "clip"), ("vaes", "vae_name", "vae")):
                existing = next((item for item in catalog if item["kind"] == kind and item["name"] == definition[resource_field]), None)
                if existing:
                    existing["roles"].append(profile + "." + role)
                else:
                    catalog.append({"kind": kind, "name": definition[resource_field], "roles": [profile + "." + role], "status": "recognized", "source": "fixture", "fingerprint": "fixture"})
        for name in ("custom/clip-a.safetensors", "custom/clip-b.safetensors"):
            catalog.append({"kind": "clips", "name": name, "roles": ["anima.clip"], "status": "recognized", "source": "manual", "fingerprint": "fixture"})
        catalog.extend({"kind": "models", "name": name, "roles": ["seedvr2.model"], "status": "recognized", "source": "fixture", "fingerprint": "fixture"} for name in seed_models)
        catalog.append({"kind": "vaes", "name": "custom/seed-vae.safetensors", "roles": ["seedvr2.vae"], "status": "recognized", "source": "fixture", "fingerprint": "fixture"})
        payload["resource_catalog"] = catalog
        payload["model_profiles"]["anima"]["missing"] = ["old-default-seed.safetensors"]

        async def inventory(route):
            await route.fulfill(json=payload)

        async def resolve(route):
            settings = route.request.post_data_json["settings"]
            replacements, issues = [], []
            seed = settings["upscalers"]["seedvr2"]
            if seed["enabled"]:
                if not seed_models:
                    issues.append({"module": "seedvr2", "field": "upscalers.seedvr2.model_name", "code": "missing_model", "message": "缺少可用 SeedVR2 模型"})
                elif seed.get("model_name") not in seed_models:
                    replacements.append({"module": "seedvr2", "field": "upscalers.seedvr2.model_name", "from": seed.get("model_name", ""), "to": seed_models[0]})
                    seed["model_name"] = seed_models[0]
                if seed.get("vae_name") != "custom/seed-vae.safetensors":
                    replacements.append({"module": "seedvr2", "field": "upscalers.seedvr2.vae_name", "from": seed.get("vae_name", ""), "to": "custom/seed-vae.safetensors"})
                    seed["vae_name"] = "custom/seed-vae.safetensors"
            await route.fulfill(json={"version": 1, "ready": not issues, "effective_settings": settings, "replacements": replacements, "issues": issues})

        await self.page.route("**/api/resources?*", inventory)
        await self.page.route("**/api/resources/resolve", resolve)
        await self.page.evaluate("() => loadResources({refresh: true})")
        await self.page.wait_for_function("resourceResolutionState.result !== null")
        return catalog

    async def configure_geometry(self):
        await self.resource_fixture([])
        await self.page.evaluate("""() => {
            const settings = readSettings();
            for (const section of SECTIONS) {
                settings["random_" + section] = false;
                settings["fixed_" + section] = "";
            }
            for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
            applySettings({...settings, count:1, base_mode:'normal', sampler_name:'euler', scheduler:'karras',
              loras:[], lora_managed_triggers:[], female_count:0, male_count:0,
              quality_prompt:'', manual_artist:'', extra_prompt:'blue cube on gray stone'});
        }""")

    async def test_recovery_after_partial_disconnect_refreshes_work_and_preserves_remaining_attempt(self):
        from anima_webui.comfy import ComfyTransportError

        await self.configure_geometry()
        await self.page.evaluate("applySettings({...readSettings(), count: 2})")
        submit = self.comfy.submit
        offline = True

        async def send(payload):
            await submit(payload)
            return f"remote-{len(self.comfy.submissions)}"

        async def lost(prompt_id, **_):
            raise ComfyResultUnavailable(prompt_id)

        checked = []

        async def check(prompt_id):
            checked.append(prompt_id)
            if len(self.comfy.submissions) < 2:
                return None  # Still missing during the automatic pre-resume check.
            index = int(prompt_id.split("-")[1])
            if offline and index == 2:
                raise ComfyTransportError("第二项核对断连")
            item = self.comfy.submissions[index - 1]
            return {"prompt": [index, prompt_id, item["prompt"], item["extra_data"]],
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {"output": {"images": [
                        {"filename": f"blue-{index}-{n}.png", "type": "output"} for n in range(2)]}}}

        self.comfy.submit = send
        self.comfy.wait_for_history = lost
        self.comfy.history_receipt = check
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as accepted:
            await self.page.locator("#startButton").click()
        self.assertEqual((await accepted.value).status, 201)
        self.expected_batch_requests = self.expected_fake_submissions = 1
        self.assertEqual((await self.app[MANAGER_KEY].wait())["unknown_count"], 1)
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.page.locator("#queueBadge").click()
        row = self.page.locator(".queue-recovery")
        async with self.page.expect_response(lambda r: r.url.endswith("/resume")) as resumed:
            await row.get_by_role("button", name="从序号 2 继续").click()
        response = await resumed.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 2
        self.assertEqual((await self.app[MANAGER_KEY].wait())["unknown_count"], 2)
        self.assertEqual(checked, ["remote-1"])
        if not await row.is_visible():
            await self.page.locator("#queueBadge").click()
        await self.expect(row).to_contain_text("待核对 2")

        async def verify(status, message):
            async with self.page.expect_response(lambda r: r.url.endswith("/check")) as response:
                await row.get_by_role("button", name="重新核对").click()
            self.assertEqual((await response.value).status, status)
            await self.expect(self.page.locator("#toast")).to_contain_text(message)
            self.assertEqual(len(self.comfy.submissions), 2)

        await verify(200, "已找回 2 张作品")
        await self.expect(self.page.locator("#toast")).to_contain_text("第二项核对断连")
        await self.expect(row).to_contain_text("待核对 1")
        await self.expect(row).to_contain_text("输出 2 张")
        await self.expect(self.page.locator("#progressCount")).to_have_text("1 / 2")
        await self.page.wait_for_function("historyItems.length === 2")
        await verify(503, "第二项核对断连")
        await self.expect(row).to_contain_text("待核对 1")
        offline = False
        await verify(200, "已找回 2 张作品")
        await self.expect(row).to_have_count(0)
        await self.expect(self.page.locator("#progressCount")).to_have_text("2 / 2")
        await self.page.wait_for_function("historyItems.length === 4")
        self.assertEqual(checked, ["remote-1", "remote-1", "remote-2", "remote-2", "remote-2"])

    async def test_native_resume_confirms_the_unchanged_action_and_cancel_sends_nothing(self):
        await self.configure_geometry()
        await self.page.evaluate("applySettings({...readSettings(), count: 2})")
        wait = self.comfy.wait_for_history

        async def lost(prompt_id, **kwargs):
            if len(self.comfy.submissions) == 1:
                raise ComfyResultUnavailable(prompt_id)
            return await wait(prompt_id, **kwargs)

        async def missing(_):
            return None

        async def not_queued(_):
            return False

        self.comfy.wait_for_history = lost
        self.comfy.history_receipt = missing
        self.comfy.prompt_queued = not_queued
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as sent:
            await self.page.locator("#startButton").click()
        batch = await (await sent.value).json()
        self.expected_batch_requests = self.expected_fake_submissions = 1
        manager = self.app[MANAGER_KEY]
        self.assertEqual((await manager.wait())["status"], "unknown")

        def expire():
            with manager.history.connection as db:
                db.execute("DELETE FROM model_approvals")
        await manager.history._call(expire)
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.page.locator("#queueBadge").click()
        row = self.page.locator(".queue-recovery")
        resume = row.get_by_role("button", name="从序号 2 继续")
        path = self.origin + "/api/batches/" + batch["id"] + "/resume"
        sent, dialogs = [], []

        async def choose(dialog):
            dialogs.append(dialog.message)
            if len(dialogs) == 2:
                await dialog.accept()
            else:
                await dialog.dismiss()

        self.page.on("dialog", choose)
        self.page.on("request", lambda request: sent.append(request) if request.url == path else None)
        async with self.page.expect_response(lambda r: r.url == path and r.status == 409) as denied:
            await resume.click()
        self.assertEqual((await (await denied.value).json())["code"], "model_confirmation_required")
        await self.expect(resume).to_be_enabled()
        self.assertEqual(len(dialogs), 1)
        self.assertIn("继续原批次", dialogs[0])
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(self.comfy.submissions), 1)
        async with self.page.expect_response(lambda r: r.url == path and r.status == 201):
            await resume.click()
        self.expected_fake_submissions = 2
        await manager.wait()
        self.assertEqual(dialogs, [dialogs[0]] * 2)
        self.assertEqual(len(sent), 3)
        self.assertEqual([r.post_data for r in sent], [sent[0].post_data] * 3)
        self.assertEqual(["x-atelier-confirm-model" in r.headers for r in sent], [False, False, True])
        self.assertEqual([s["extra_data"]["extra_pnginfo"]["anima_random_webui"]["sequence"]
                          for s in self.comfy.submissions], [1, 2])

    async def test_recovery_controls_check_before_resuming_and_confirm_supplements(self):
        await self.configure_geometry()
        await self.page.evaluate("applySettings({...readSettings(), count: 2})")
        wait = self.comfy.wait_for_history
        checked = []

        async def lost(prompt_id, **kwargs):
            if len(self.comfy.submissions) == 1:
                raise ComfyResultUnavailable(prompt_id)
            return await wait(prompt_id, **kwargs)

        async def check(prompt_id):
            checked.append(prompt_id)
            return None

        async def queued(_):
            return False

        self.comfy.wait_for_history = lost
        self.comfy.history_receipt = check
        self.comfy.prompt_queued = queued
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as sent:
            await self.page.locator("#startButton").click()
        receipt = await (await sent.value).json()
        self.expected_batch_requests = self.expected_fake_submissions = 1
        await self.app[MANAGER_KEY].wait()
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        await self.page.locator("#queueBadge").click()
        row = self.page.locator(".queue-recovery")
        await self.expect(row).to_contain_text("原环境 " + self.comfy.environment_id)
        await self.expect(row).to_contain_text("待核对 1")
        check_button = row.get_by_role("button", name="重新核对")
        async with self.page.expect_response(lambda r: r.url.endswith("/check")) as response:
            await check_button.click()
        self.assertEqual((await response.value).status, 200)
        self.assertEqual(checked, ["prompt-id"])
        self.assertEqual(len(self.comfy.submissions), 1)
        resume = row.get_by_role("button", name="从序号 2 继续")
        await resume.focus()
        async with self.page.expect_response(lambda r: r.url.endswith("/resume")) as response:
            await resume.press("Enter")
        self.assertEqual((await response.value).status, 201)
        self.expected_fake_submissions = 2
        await self.app[MANAGER_KEY].wait()
        await self.expect(self.page.locator("#progressCount")).to_have_text("1 / 2")
        if not await row.is_visible():
            await self.page.locator("#queueBadge").click()
        replace = row.get_by_role("button", name="补图 1")
        await self.expect(replace).to_be_visible()
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        await replace.click()
        self.assertEqual(len(self.comfy.submissions), 2)
        self.page.once("dialog", lambda dialog: dialog.accept())
        async with self.page.expect_response(lambda r: r.url.endswith("/replace")) as response:
            await replace.click()
        self.assertEqual((await response.value).status, 201)
        self.expected_fake_submissions = 3
        final = await self.app[MANAGER_KEY].wait()
        self.assertEqual((final["completed"], final["unknown_count"]), (2, 1))
        self.assertEqual([s["extra_data"]["extra_pnginfo"]["anima_random_webui"]["sequence"]
                          for s in self.comfy.submissions], [1, 2, 1])
        self.assertEqual(self.requests.count(("POST", f"/api/batches/{receipt['id']}/replace")), 1)
        await self.expect(self.page.locator("#progressCount")).to_have_text("2 / 2")

        # The original attempt can fail even though its replacement succeeded.
        # Removing its last pending row must not claim the earlier works were just recovered.
        async def late_failure(prompt_id):
            first = self.comfy.submissions[0]
            return {"prompt": [1, prompt_id, first["prompt"], first["extra_data"]],
                    "status": {"status_str": "error", "completed": False}}

        self.comfy.history_receipt = late_failure
        if not await row.is_visible():
            await self.page.locator("#queueBadge").click()
        await self.expect(row).to_contain_text("输出 2 张")
        async with self.page.expect_response(lambda r: r.url.endswith("/check")) as response:
            await check_button.click()
        self.assertEqual((await response.value).status, 200)
        await self.expect(self.page.locator("#toast")).to_contain_text("本次没有找回新作品")
        await self.expect(row).to_have_count(0)
        self.assertEqual(len(self.comfy.submissions), 3)

    async def test_multiple_outputs_complete_one_sequence_in_the_workbench(self):
        await self.configure_geometry()
        entered, release = asyncio.Event(), asyncio.Event()
        wait = self.comfy.wait_for_history

        async def grouped(prompt_id, **kwargs):
            entered.set()
            await release.wait()
            entry = await wait(prompt_id, **kwargs)
            entry["outputs"]["more"] = {"images": [{"type": "temp", "filename": "preview.png"},
                                                     {"filename": "second.png"}, {"filename": "third.png"}]}
            return entry

        self.comfy.wait_for_history = grouped
        try:
            async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as sent:
                await self.page.locator("#startButton").click()
            self.assertEqual((await sent.value).status, 201)
            self.expected_fake_submissions = 1
            await asyncio.wait_for(entered.wait(), 8)
            count = self.page.locator("#batchOutputs")
            await self.expect(count).to_have_text("序号 1 · 输出 0 张")
            await self.expect(self.page.locator("#progressCount")).to_have_text("0 / 1")
            await self.expect(count).to_be_visible()
            release.set()
            await self.expect(count).to_have_text("输出 3 张")
            await self.expect(self.page.locator("#progressCount")).to_have_text("1 / 1")
            await self.expect(self.page.locator("#batchState")).to_have_text("批次完成")
            self.assertEqual(await self.page.evaluate("document.documentElement.scrollWidth"), self.page.viewport_size["width"])
        finally:
            release.set()

    async def test_keep_waiting_queue_from_keyboard_cancels_only_the_granted_attempt(self):
        await self.configure_geometry()
        running, cancelled = asyncio.Event(), asyncio.Event()
        history = self.comfy.wait_for_history
        seen = []

        async def controlled(prompt_id, **kwargs):
            if len(self.comfy.submissions) == 1:
                running.set()
                await cancelled.wait()
                if kwargs["should_abort"]():
                    raise ComfyAborted("only the first")
            return await history(prompt_id, **kwargs)

        async def cancel(prompt_id):
            seen.append(prompt_id)
            cancelled.set()

        async def queued(_):
            return False

        self.comfy.wait_for_history = controlled
        self.comfy.cancel_prompt = cancel
        self.comfy.prompt_queued = queued
        try:
            receipts = []
            for index in range(2):
                async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as sent:
                    await self.page.locator("#startButton").click()
                response = await sent.value
                receipt = await response.json()
                self.assertEqual(response.status, 201, receipt)
                receipts.append(receipt)
                self.expected_fake_submissions = index + 1
                await self.page.wait_for_function("!submitInFlight")
                await asyncio.wait_for(running.wait(), 5)
            self.assertEqual(receipts[1]["status"], "queued")
            await self.page.locator("#queueBadge").click()
            button = self.page.locator("#stopCurrentOnly")
            await self.expect(button).to_be_visible()
            await button.focus()
            async with self.page.expect_response(lambda r: r.url.endswith("/stop?clearQueue=false")) as stopped:
                await button.press("Enter")
            self.assertEqual((await stopped.value).status, 200)
            last = await self.app[MANAGER_KEY].wait()
            self.assertEqual((last["id"], last["status"]), (receipts[1]["id"], "completed"))
            self.assertEqual(seen, ["prompt-id"])
        finally:
            cancelled.set()

    @first_model_use
    async def test_model_warning_review_uses_one_request_identity_and_does_not_repeat_for_same_selection(self):
        await self.configure_geometry()
        dialogs, posts = [], []
        self.page.on("request", lambda r: posts.append(r) if r.url == self.origin + "/api/batches" else None)

        async def answer(dialog):
            dialogs.append(dialog.message)
            if len(dialogs) == 1:
                await dialog.dismiss()
            else:
                await dialog.accept()

        self.page.on("dialog", answer)
        button = self.page.locator("#startButton")
        await button.click()
        await self.expect(self.page.locator("#toast")).to_contain_text("本次没有入队")
        self.expected_batch_requests = 1
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.comfy.submissions, [])
        self.assertIn("无法直接重生成", dialogs[0])
        await self.page.wait_for_function("!submitInFlight")
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches") and r.status == 201):
            await button.click()
        self.expected_batch_requests = 3
        self.expected_fake_submissions = 1
        await self.app[MANAGER_KEY].wait()
        self.assertEqual(posts[1].post_data, posts[2].post_data)
        self.assertNotEqual(posts[0].post_data_json["request_id"], posts[2].post_data_json["request_id"])
        self.assertNotIn("x-atelier-confirm-model", posts[1].headers)
        self.assertRegex(posts[2].headers["x-atelier-confirm-model"], "^[a-f0-9]{64}$")
        await self.expect(self.page.locator("#batchModelWarning")).to_contain_text("可能无法直接重生成")
        await self.page.wait_for_function("!submitInFlight")
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches") and r.status == 201):
            await button.click()
        self.expected_batch_requests = 4
        self.expected_fake_submissions = 2
        await self.app[MANAGER_KEY].wait()
        self.assertEqual(len(dialogs), 2)
        self.assertNotIn("x-atelier-confirm-model", posts[3].headers)
        await self.expect(self.page.locator("#batchModelWarning")).to_be_visible()

    @first_model_use
    async def test_lost_model_confirmation_reply_survives_reload_without_reusing_the_confirmation(self):
        await self.configure_geometry()
        path = self.origin + "/api/batches"
        sent, dialogs = [], []
        lost = asyncio.Event()

        async def approve(dialog):
            dialogs.append(dialog.message)
            await dialog.accept()

        async def intercept(route):
            if "x-atelier-confirm-model" not in route.request.headers:
                await route.continue_()
                return
            response = await route.fetch()
            sent.append((response.status, await response.json(), route.request))
            await route.abort()
            lost.set()

        self.page.on("dialog", approve)
        await self.page.route(path, intercept, times=2)
        button = self.page.locator("#startButton")
        await button.click()
        await asyncio.wait_for(lost.wait(), 12)
        status, first, confirmation = sent[0]
        self.assertEqual(status, 201, first)
        self.expected_batch_requests = 2
        self.expected_fake_submissions = 1
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        await self.page.wait_for_function("!submitInFlight")
        stored = await self.page.evaluate("""() => Object.entries(sessionStorage)
            .filter(([name]) => name.startsWith('atelier-batch-v1:'))""")
        self.assertEqual(len(stored), 1)
        self.assertNotIn(confirmation.headers["x-atelier-confirm-model"], str(stored))
        await self.page.reload()
        await self.page.wait_for_function("initialized && resourceResolutionState.result !== null")
        await self.expect(self.page.locator("#extra_prompt")).to_have_value("blue cube on gray stone")
        self.assertEqual(self.requests.count(("POST", "/api/batches")), 2)
        async with self.page.expect_response(path) as pending:
            await button.click()
        reply = await pending.value
        self.expected_batch_requests = 3
        self.assertEqual(reply.status, 201, await reply.text())
        self.assertNotIn("x-atelier-confirm-model", reply.request.headers)
        self.assertEqual(reply.request.post_data_json, confirmation.post_data_json)
        receipt = await reply.json()
        self.assertTrue(receipt["recalled"])
        self.assertEqual(receipt["id"], first["id"])
        self.assertEqual(len(dialogs), 1)

    async def test_lost_admission_reply_and_explicit_retry_submit_once(self):
        await self.configure_geometry()
        first = []
        intercepted = asyncio.Event()

        async def drop_reply(route):
            if route.request.url != self.origin + "/api/batches":
                return await route.abort()
            response = await route.fetch()
            first.append((response.status, await response.json(), route.request.post_data_json))
            await route.abort()
            intercepted.set()

        await self.page.route("**/api/batches", drop_reply, times=1)
        button = self.page.locator("#startButton")
        await button.click()
        await asyncio.wait_for(intercepted.wait(), 12)
        status, state, sent = first[0]
        self.assertEqual(status, 201, state)
        self.expected_fake_submissions = 1
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        await self.page.wait_for_function("!submitInFlight")
        pending = await self.page.evaluate("""() => Object.entries(sessionStorage)
            .filter(([name]) => name.startsWith('atelier-batch-v1:'))""")
        self.assertEqual(len(pending), 1)
        self.assertNotIn("blue cube", str(pending))
        self.assertEqual(json.loads(pending[0][1])["request_id"], sent["request_id"])
        async with self.page.expect_response(lambda r: r.url.endswith("/api/batches")) as replied:
            await button.click()
        response = await replied.value
        self.receipt_retries = 1
        receipt = await response.json()
        self.assertEqual(response.status, 201, receipt)
        self.assertEqual(receipt["id"], state["id"])
        self.assertEqual(receipt["request_id"], sent["request_id"])
        self.assertTrue(receipt["recalled"])
        self.assertEqual(receipt["status"], "completed")
        await self.page.wait_for_function("!submitInFlight")
        self.assertEqual(await self.page.evaluate("""() => Object.keys(sessionStorage)
            .filter(name => name.startsWith('atelier-batch-v1:'))"""), [])
        self.assertEqual(len(self.comfy.submissions), 1)

    async def test_random_preview_undo_reload_and_immediate_submission_use_authored_text(self):
        await self.resource_fixture([])
        for source, target in [("acorn", "oak"), ("oak", "forest")]:
            response = await self.context.request.post(self.origin + "/api/prompt-rules", data={
                "from": source, "to": target, "scopes": ["positive"], "enabled": True})
            self.assertEqual(response.status, 201)
        await self.page.evaluate("""() => {
            const settings = readSettings();
            for (const section of SECTIONS) {
                settings['random_' + section] = false;
                settings['fixed_' + section] = '';
            }
            for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
            applySettings({...settings, count:1, base_mode:'normal', sampler_name:'euler', scheduler:'karras',
              loras:[], lora_managed_triggers:[],
              female_count:0, male_count:0, quality_prompt:'', manual_artist:'', negative_prompt:'haze'});
        }""")
        field = self.page.locator("#extra_prompt")
        await field.locator("xpath=ancestor::details/summary").click()
        await field.fill("acorn")
        await field.press("Tab")
        await self.expect(field).to_have_value("oak")
        await field.focus()
        async with self.page.expect_response(lambda resp: resp.url.endswith("/api/prompts/normalize")):
            await field.press("Tab")
        await self.expect(field).to_have_value("oak")
        await self.page.locator("#undoPromptNormalization").click()
        await self.expect(field).to_have_value("acorn")
        await field.focus()
        await field.press("Tab")
        await self.expect(field).to_have_value("oak")
        await self.page.reload()
        await self.page.wait_for_function("initialized && singleWorkbenchState.ready")
        await self.expect(field).to_have_value("oak")
        self.assertEqual(await self.page.evaluate("readSettings().extra_prompt"), "acorn")

        if not await field.is_visible():
            await field.locator("xpath=ancestor::details/summary").click()
        await self.new_preset("Oak preview")
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#stylePresetEditor")).to_be_hidden()
        await field.fill("other")
        await self.page.locator(".preset-apply").filter(has_text="Oak preview").click()
        await self.expect(field).to_have_value("oak")
        self.assertEqual(await self.page.evaluate("readSettings().extra_prompt"), "acorn")
        gate = self.hold("POST", "/api/prompts/normalize")
        await field.fill("acorn")
        async with self.page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/batches")) as sent:
            await self.page.locator("#startButton").click()
        await self.entered(gate)
        response = await sent.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 1
        settings = response.request.post_data_json
        self.assertEqual(settings["extra_prompt"], "acorn")
        await self.release(gate)
        await self.expect(field).to_have_value("oak")
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        graph = self.comfy.submissions[0]["prompt"]
        self.assertEqual(graph["1010:995"]["inputs"]["text"], await field.input_value())
        self.assertEqual(graph["1010:1004"]["inputs"]["text"], "haze")

    async def test_single_manual_normalization_repeats_from_source_and_submits_visible_text(self):
        await self.resource_fixture([])
        for source, target in [("acorn", "oak"), ("oak", "forest")]:
            await self.app[PROMPT_RULES_KEY].create({"from": source, "to": target, "scopes": ["positive"]})
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.evaluate("""() => {
            const settings = readSettings();
            for (const stage of Object.values(settings.upscalers)) stage.enabled = false;
            applySettings({...settings, base_mode:'normal', sampler_name:'euler', scheduler:'karras'});
        }""")
        field = self.page.locator("#single_positive_prompt")
        await field.fill("acorn")

        async def normalize(source, expected):
            async with self.page.expect_response(lambda response: response.url.endswith("/api/prompts/normalize")) as received:
                await self.page.locator("#singleNormalize").click()
            response = await received.value
            self.assertEqual(response.request.post_data_json["fields"], {"single_positive_prompt": source})
            await self.expect(field).to_have_value(expected)

        await normalize("acorn", "oak")
        await normalize("acorn", "oak")
        await self.page.reload()
        await self.page.wait_for_function("initialized && singleWorkbenchState.ready")
        await self.expect(self.page.locator("#singleUndoNormalization")).to_be_visible()
        await normalize("acorn", "oak")
        async with self.page.expect_response(lambda response: response.url.endswith("/api/batches")
                                             and response.request.method == "POST") as sent:
            await self.page.locator("#startButton").click()
        response = await sent.value
        self.assertEqual(response.status, 201, await response.text())
        self.expected_fake_submissions = 1
        self.assertEqual(response.request.post_data_json["single"]["positive_prompt"], "oak")
        self.assertEqual((await self.app[MANAGER_KEY].wait())["status"], "completed")
        self.assertEqual(self.comfy.submissions[0]["prompt"]["single:primary:positive"]["inputs"]["text"], "oak")
        await self.page.locator("#singleUndoNormalization").click()
        await self.expect(field).to_have_value("acorn")
        await normalize("acorn", "oak")
        await field.fill("")
        await field.fill("oak")
        await normalize("oak", "forest")
        await self.page.locator("#singleUndoNormalization").click()
        await self.expect(field).to_have_value("oak")

    async def test_custom_pool_entry_saves_the_source_of_a_blur_preview(self):
        for source, target in [("acorn", "oak"), ("oak", "forest")]:
            await self.app[PROMPT_RULES_KEY].create({"from": source, "to": target, "scopes": ["positive"]})
        await self.page.locator('[data-manage="pose"]').click()
        await self.page.locator("#addCustom").click()
        await self.page.locator("#customTitle").fill("Oak study")
        prompt = self.page.locator("#customPrompt")
        await prompt.fill("acorn")
        await prompt.press("Tab")
        await self.expect(prompt).to_have_value("oak")
        async with self.page.expect_response(lambda response: response.request.method == "POST"
                                            and response.url.endswith("/api/custom-prompts")) as saved:
            await self.page.locator('#customForm [type="submit"]').click()
        response = await saved.value
        self.assertEqual(response.status, 201, await response.text())
        item = await response.json()
        self.assertEqual(item["prompt"], "acorn")
        settings = await self.page.evaluate("readSettings()")
        settings.update(random_pose=True, random_pose_count=1)
        settings["pools"]["pose"] = {"mode": "include", "ids": [item["id"]]}
        resolved = self.app[CATALOG_KEY].resolve_prompt(settings, 11, rules=self.app[PROMPT_RULES_KEY].freeze())
        emitted = [row["text"] for row in resolved["assembly"]["fragments"] if row["source"] == "pose" and row["emitted"]]
        self.assertEqual(emitted, ["oak"])

    @empty_motif_fixture
    async def test_krea_cast_create_import_select_and_submit(self):
        await self.resource_fixture([])
        await self.switch_profile("krea2")
        await self.expect(self.page.locator("#kreaCastAxes .dimension-row")).to_have_count(3)
        await self.expect(self.page.locator("#kreaCastIssue-motif")).to_contain_text("母题库为空")
        await self.expect(self.page.locator("#startButton")).to_be_disabled()
        pool_entry = self.page.locator("#openKreaMotifs")
        await pool_entry.click()
        await self.expect(self.page.locator("#kreaMotifList")).to_contain_text("还没有母题")
        await self.page.keyboard.press("Escape")
        await self.page.locator("#kreaCastCreateMotif").click()
        await self.page.locator("#kreaMotifTitle").fill("车站")
        await self.page.get_by_label("作者", exact=True).fill("春晓")
        await self.expect(self.page.locator("#kreaMotifSave")).to_be_disabled()
        await self.page.locator("#kreaMotifText").fill("On an empty platform.")
        await self.page.get_by_role("tab", name="组合正文").click()
        body = self.page.locator("#kreaMotifComposition")
        await body.fill("On the platform .")
        await body.press("End")
        await body.press("ArrowLeft")
        await self.page.locator("#kreaMotifSlot").select_option("{{cast}}")
        await self.page.locator("#kreaMotifInsertSlot").click()
        await self.expect(body).to_have_value("On the platform {{cast}}.")
        await self.expect(body).to_be_focused()
        await self.page.locator("#kreaMotifSave").click()
        await self.expect(self.page.locator("#kreaCastCreateMotif")).to_be_hidden()
        await self.expect(pool_entry).to_be_focused()
        await pool_entry.click()
        await self.expect(self.page.locator("#kreaMotifList")).to_contain_text("车站")
        await self.expect(self.page.locator("#kreaMotifList .motif-credit")).to_have_text("作者：春晓")
        edit = self.page.locator("#kreaMotifList article").filter(has_text="车站").get_by_role("button", name="编辑")
        await edit.click()
        await self.expect(self.page.get_by_label("作者", exact=True)).to_have_value("春晓")
        await self.expect(self.page.locator("#kreaMotifText")).to_have_value("On an empty platform.")
        await self.page.get_by_role("tab", name="组合正文").click()
        await self.expect(body).to_have_value("On the platform {{cast}}.")
        await body.fill("At the station, {{cast}} waits for a train.")
        await self.page.locator("#kreaMotifSave").click()
        await self.expect(self.page.locator("#kreaMotifList")).to_contain_text("waits for a train")
        await self.expect(edit).to_be_focused()
        await self.page.get_by_role("button", name="收藏 车站").click()
        await self.expect(self.page.get_by_role("button", name="取消收藏 车站")).to_be_visible()
        await self.page.locator("#kreaMotifImport").click()
        await self.page.locator("#kreaMotifFormat").select_option("csv")
        await self.page.locator("#kreaMotifImportText").fill('title,text,weight\n画廊,"A gallery.\n{{cast}}",2')
        await self.page.locator("#kreaMotifValidate").click()
        await self.expect(self.page.locator("#kreaMotifCommit")).to_be_enabled()
        await self.page.locator("#kreaMotifCommit").click()
        await self.expect(self.page.locator("#kreaMotifList")).to_contain_text("画廊")
        await self.page.locator("#kreaMotifsDialog").get_by_role("button", name="完成", exact=True).click()
        await self.page.locator("#kreaCastPeopleCount").fill("6")
        await self.expect(self.page.locator("#kreaCastIssue-character")).to_contain_text("需要 6 位")
        await self.page.locator("#kreaCastPeopleCount").fill("1")
        await self.page.locator("#kreaCastCharacters").click()
        await self.expect(self.page.locator("#poolGrid")).to_contain_text("alpha", ignore_case=True)
        await self.page.locator("#confirmPool").click()
        clothing_off = self.page.locator('#kreaCastAxis-clothing [data-mode="off"]')
        await clothing_off.click()
        await self.expect(self.page.locator("#kreaCastWardrobe")).to_be_hidden()
        await self.page.reload()
        await self.expect(clothing_off).to_have_attribute("aria-pressed", "true")
        await self.page.route("**/api/batches", lambda route: route.fulfill(status=400, json={"error": "captured"}))
        await self.expect(self.page.locator("#startButton")).to_be_enabled()
        async with self.page.expect_request(lambda req: req.method == "POST" and req.url.endswith("/api/batches")) as submission:
            await self.page.locator("#startButton").click()
        payload = (await submission.value).post_data_json
        self.assertEqual(payload["krea_cast"]["people_count"], 1)
        self.assertEqual(payload["krea_cast"]["clothing_mode"], "off")
        self.assertNotIn("krea_prompt_pool", payload)
        self.assertEqual(self.comfy.submissions, [])

    async def test_krea_cast_shared_catalog_and_legacy_draft(self):
        await self.switch_profile("krea2")
        await self.page.locator("#kreaCastClothing").click()
        button = self.page.locator("#poolGrid .favorite-toggle").first
        await self.expect(button).to_be_enabled()
        async with self.page.expect_request(lambda req: req.method == "PUT" and "/favorites/clothing/item" in req.url) as favorite:
            await button.click()
        self.assertIn("model_profile=anima", (await favorite.value).url)
        await self.expect(self.page.locator("#poolGrid .favorite-toggle.active")).to_have_count(1)
        await self.page.get_by_role("button", name="新建自定义分组").click()
        await self.page.locator("#customGroupName").fill("衣橱")
        await self.page.locator('#customGroupForm [type="submit"]').click()
        await self.expect(self.page.locator("#poolSidebar")).to_contain_text("衣橱")
        await self.page.locator("#addCustom").click()
        await self.page.locator("#customTitle").fill("雨衣")
        await self.page.locator("#customPrompt").fill("blue raincoat")
        await self.page.locator('#customForm [type="submit"]').click()
        await self.expect(self.page.locator("#poolGrid")).to_contain_text("雨衣")
        await self.page.locator("#importCustom").click()
        await self.expect(self.page.locator("#importCsvTemplate")).to_have_attribute(
            "href", "/api/custom-prompts/templates/clothing/csv?model_profile=anima")
        await self.page.locator("#importDialog").press("Escape")
        await self.page.locator("#clearPool").click()
        await self.expect(self.page.locator("#poolGrid input:checked")).to_have_count(0)
        await self.page.locator("#confirmPool").click()
        await self.switch_profile("anima")
        await self.switch_profile("krea2")
        pool = await self.page.evaluate("readSettings().krea_cast.clothing_pool")
        self.assertEqual(pool["mode"], "include")
        self.assertEqual(pool["ids"], [])
        # Emulate storage written by the previous release after the current
        # document's pagehide autosave and before the new app initializes.
        await self.page.add_init_script("""(() => {
          for (const key of ["anima-random-studio:draft:v4", "anima-studio:workbenches:v1"]) {
            const value = localStorage.getItem(key);
            if (value) localStorage.setItem(key, JSON.stringify(JSON.parse(value), (k, v) => k === "krea_cast" ? undefined : v));
          }
        })()""")
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized && currentProfile() === 'krea2'")
        await self.expect(self.page.locator("#kreaCastMode, #openKreaPromptPool")).to_have_count(0)
        await self.expect(self.page.locator("#kreaCastAxes")).to_be_visible()
        self.assertEqual(await self.page.evaluate("readSettings().krea_cast.version"), 2)

    @empty_motif_fixture
    async def test_motif_import_from_empty_card_validates_the_current_content(self):
        await self.switch_profile("moss_image")
        page = self.page
        await page.locator("#mossPromptSource").select_option("krea_cards")
        create = page.locator("#kreaCastCreateMotif")
        await create.click()
        await self.expect(page.locator("#kreaMotifTitle")).to_be_focused()
        await page.keyboard.press("Escape")
        await self.expect(create).to_be_focused()

        entry = page.locator("#kreaCastImportMotif")
        await entry.click()
        form = page.locator("#kreaMotifImportDialog")
        await page.keyboard.press("Escape")
        await self.expect(entry).to_be_focused()
        await entry.click()
        check = page.locator("#kreaMotifValidate")
        commit = page.locator("#kreaMotifCommit")
        status = page.locator("#kreaMotifImportStatus")
        content = page.locator("#kreaMotifImportText")
        file = page.locator("#kreaMotifFile")
        csv = "title,text\n候车厅,A quiet station."
        upload = {"name": "stations.csv", "mimeType": "text/csv", "buffer": csv.encode()}
        oversized = {"name": "large.csv", "mimeType": "text/csv", "buffer": b"x" * (5 * 1024 * 1024 + 1)}
        await self.expect(check).to_be_disabled()
        await self.expect(commit).to_be_disabled()
        await file.set_input_files(upload)
        file_name = page.locator("#kreaMotifFileName")
        await self.expect(file_name).to_contain_text("stations.csv")
        await self.expect(content).to_have_value(csv)
        await self.expect(page.locator("#kreaMotifFormat")).to_have_value("csv")
        await check.click()
        await self.expect(commit).to_be_enabled()
        await file.set_input_files(oversized)
        await self.expect(status).to_contain_text("5 MiB")
        await self.expect(content).to_have_value("")
        await self.expect(check).to_be_disabled()
        await self.expect(commit).to_be_disabled()
        await file.set_input_files(upload)
        await self.expect(content).to_have_value(csv)
        await check.click()
        await self.expect(commit).to_be_enabled()

        await content.fill("title,text\n候车厅,")
        await self.expect(file).to_have_value("")
        await self.expect(file_name).not_to_contain_text("stations.csv")
        await self.expect(commit).to_be_disabled()
        await check.click()
        await self.expect(status).to_contain_text("第 2 行")
        self.assertEqual((await status.inner_text()).count("第 2 行"), 1)
        await self.expect(commit).to_be_disabled()
        await content.fill("missing,columns")
        await check.click()
        await self.expect(status).to_contain_text("CSV 表头")
        await self.expect(status).not_to_contain_text("第 0 行")
        await self.expect(commit).to_be_disabled()

        pasted = "title,text\n旧城,A narrow street."
        await content.fill(pasted)
        await check.click()
        await self.expect(commit).to_be_enabled()
        await file.set_input_files(oversized)
        await self.expect(status).to_contain_text("5 MiB")
        await self.expect(status).to_contain_text("保留")
        await self.expect(content).to_have_value(pasted)
        await self.expect(check).to_be_enabled()
        await self.expect(commit).to_be_disabled()

        await file.set_input_files(upload)
        await self.expect(content).to_have_value(csv)
        await check.click()
        await commit.click()
        await self.expect(form).to_be_hidden()
        await page.locator("#openKreaMotifs").click()
        await self.expect(page.locator("#kreaMotifList")).to_contain_text("候车厅")

    @empty_motif_fixture
    async def test_motif_drawer_in_krea_and_moss_random_workbenches(self):
        motifs = [{"title": f"车站 {i:02}", "text": f"Platform {i} at dawn.", "groups": ["海边" if i == 0 else f"车站分组 {i}"]}
                  for i in range(35)]
        await self.app[MANAGER_KEY].krea_motifs.import_items({"format": "json", "content": json.dumps(motifs)})
        page = self.page
        drawer = page.locator("#kreaMotifsDialog")
        opener = page.locator("#openKreaMotifs")
        results = page.locator("#kreaMotifList")
        footer = drawer.locator(".drawer-footer")
        groups = page.locator("#kreaMotifToggleGroups")

        for profile in ("krea2", "moss_image"):
            with self.subTest(profile=profile):
                await page.set_viewport_size({"width": 1440, "height": 1000})
                await self.switch_profile(profile)
                if profile == "moss_image":
                    await page.locator("#mossPromptSource").select_option("krea_cards")
                await page.locator("#kreaCastCharacters").click()
                character_box = await page.locator("#poolDrawer").bounding_box()
                await page.locator("#confirmPool").click()
                await opener.click()
                await self.expect(page.locator("#kreaMotifSearch")).to_be_focused()
                await self.expect(results.get_by_role("checkbox")).to_have_count(32)
                motif_box = await drawer.bounding_box()
                for key, value in character_box.items():
                    self.assertAlmostEqual(motif_box[key], value, delta=1, msg=f"{profile}: {key}")

                await page.locator("#kreaMotifNone").click()
                footer_box = await footer.bounding_box()
                self.assertGreater(await results.evaluate("e => { e.scrollTop = e.scrollHeight; return e.scrollTop; }"), 0)
                self.assertEqual(await footer.bounding_box(), footer_box)
                await page.locator("#kreaMotifNext").click()
                await self.expect(page.locator("#kreaMotifPage")).to_have_text("2 / 2")
                await self.expect(results.get_by_role("checkbox")).to_have_count(3)
                chosen = results.get_by_role("checkbox").first
                chosen_id = await chosen.get_attribute("id")
                await chosen.check()
                await self.expect(page.locator("#kreaMotifSelectionLabel")).to_contain_text("1")
                await footer.get_by_role("button", name="完成").click()
                await self.expect(opener).to_be_focused()
                await opener.click()
                await page.locator("#kreaMotifSelectedOnly").check()
                await self.expect(results.locator("#" + chosen_id)).to_be_checked()
                await page.locator("#kreaMotifSelectedOnly").uncheck()

                for trigger, dialog_id in (("kreaMotifCreate", "kreaMotifEditor"), ("kreaMotifImport", "kreaMotifImportDialog"),
                                           ("kreaMotifGroups", "kreaMotifGroupDialog")):
                    entry = page.locator("#" + trigger)
                    form = page.locator("#" + dialog_id)
                    await entry.click()
                    await self.expect(form).to_be_visible()
                    box = await form.bounding_box()
                    self.assertGreater(box["x"], motif_box["x"])
                    self.assertEqual(box["x"] + box["width"], motif_box["x"] + motif_box["width"])
                    self.assertEqual((box["y"], box["height"]), (motif_box["y"], motif_box["height"]))
                    await page.set_viewport_size({"width": 390, "height": 844})
                    self.assertEqual(await form.bounding_box(), {"x": 0, "y": 0, "width": 390, "height": 844})
                    self.assertTrue(await form.evaluate("f => f.scrollWidth <= f.clientWidth + 1"))
                    action_bar = form.locator("footer")
                    await self.expect(action_bar).to_be_in_viewport()
                    if dialog_id == "kreaMotifEditor":
                        before = await action_bar.bounding_box()
                        self.assertGreater(await form.locator(".motif-form-body").evaluate(
                            "e => { e.scrollTop = e.scrollHeight; return e.scrollTop; }"), 0)
                        self.assertEqual(await action_bar.bounding_box(), before)
                        await action_bar.get_by_role("button", name="取消").click()
                    else:
                        await page.keyboard.press("Escape")
                    await self.expect(form).to_be_hidden()
                    await self.expect(drawer).to_be_visible()
                    await page.set_viewport_size({"width": 1440, "height": 1000})
                    if trigger != "kreaMotifGroups":
                        await self.expect(entry).to_be_focused()
                await page.mouse.click(motif_box["x"] / 2, motif_box["y"] + 30)
                await self.expect(drawer).to_be_hidden()
                await self.expect(opener).to_be_focused()

                await page.set_viewport_size({"width": 390, "height": 844})
                await opener.click()
                self.assertEqual(await drawer.bounding_box(), {"x": 0, "y": 0, "width": 390, "height": 844})
                self.assertTrue(await drawer.evaluate("d => d.scrollWidth <= d.clientWidth + 1"))
                await self.expect(footer.get_by_role("button", name="完成")).to_be_in_viewport()
                await groups.click()
                await self.expect(groups).to_have_attribute("aria-expanded", "true")
                await page.locator("#kreaMotifGroups").click()
                await self.expect(page.locator("#kreaMotifGroupDialog")).to_be_visible()
                await page.keyboard.press("Escape")
                await self.expect(page.locator("#kreaMotifGroups")).to_be_focused()
                await page.locator("#kreaMotifSidebar").get_by_role("button", name="海边").click()
                await self.expect(groups).to_have_attribute("aria-expanded", "false")
                await self.expect(groups).to_be_focused()
                await self.expect(results.get_by_role("checkbox")).to_have_count(1)
                await self.expect(results).to_contain_text("车站 00")
                await groups.click()
                await page.locator("#kreaMotifSidebar").get_by_role("button", name="全部母题").click()
                if profile == "krea2":
                    await drawer.locator("header").get_by_role("button", name="关闭", exact=False).click()
                else:
                    await page.keyboard.press("Escape")
                await self.expect(drawer).to_be_hidden()
                await self.expect(opener).to_be_focused()

    async def test_default_motif_folder_navigation(self):
        await self.switch_profile("krea2")
        page = self.page
        await page.locator("#openKreaMotifs").click()
        tree = page.get_by_role("tree", name="母题目录")
        status = page.locator("#kreaMotifListStatus")
        await self.expect(tree.get_by_role("treeitem")).to_have_count(3)
        await self.expect(status).to_contain_text("114 条匹配")
        dawn = tree.get_by_role("treeitem", name="晨曦光", exact=True)
        await dawn.focus()
        await dawn.press("ArrowRight")
        await self.expect(dawn).to_have_attribute("aria-expanded", "true")
        await dawn.press("Enter")
        await self.expect(status).to_contain_text("80 条匹配")
        await tree.get_by_role("button", name="装置与展陈", exact=True).click()
        await self.expect(status).to_contain_text("24 条匹配")
        dawn_child = tree.get_by_role("treeitem", name="装置与展陈", exact=True)
        await dawn_child.press("ArrowLeft")
        await self.expect(dawn).to_be_focused()
        await dawn.press("ArrowLeft")
        await self.expect(dawn).to_have_attribute("aria-expanded", "false")
        await page.set_viewport_size({"width": 390, "height": 844})
        toggle = page.locator("#kreaMotifToggleGroups")
        await toggle.click()
        await tree.get_by_role("button", name="展开白垩光").click()
        await self.expect(toggle).to_have_attribute("aria-expanded", "true")
        await tree.get_by_role("button", name="白垩光", exact=True).click()
        await self.expect(status).to_contain_text("34 条匹配")
        await self.expect(toggle).to_be_focused()
        await toggle.click()
        await tree.get_by_role("button", name="装置与展陈", exact=True).click()
        await self.expect(toggle).to_have_attribute("aria-expanded", "false")
        await self.expect(status).to_contain_text("23 条匹配")
        await self.expect(page.locator("#kreaMotifList .motif-categories").first).to_contain_text("白垩光")
        await page.locator("#kreaMotifNone").click()
        await page.locator("#kreaMotifSelectMatches").click()
        await self.expect(page.locator("#kreaMotifSelectionLabel")).to_contain_text("23 项")

    @empty_motif_fixture
    async def test_manage_motif_folder_paths_and_recursive_removal(self):
        store = self.app[MANAGER_KEY].krea_motifs
        first = await store.save_group({"name": "第一册"})
        second = await store.save_group({"name": "第二册"})
        page = self.page
        await self.switch_profile("krea2")
        await page.locator("#openKreaMotifs").click()
        await page.locator("#kreaMotifGroups").click()
        editor = page.locator("#kreaMotifGroupDialog")
        parent = editor.get_by_label("上级目录")
        name = editor.get_by_label("分组名称")
        group = editor.get_by_label("分组", exact=True)
        save = editor.get_by_role("button", name="保存")

        async def save_group():
            async with page.expect_response(lambda response: response.request.method == "GET"
                                            and response.url.endswith("/api/krea-motifs")):
                await save.click()
            await self.expect(editor).to_be_hidden()

        await name.fill("海岸")
        await parent.select_option(first["id"])
        await save_group()
        coast = next(g for g in store.list()["groups"] if g["name"] == "海岸")
        child = await store.save_group({"name": "远景", "parentId": coast["id"]})
        item = await store.save_item({"title": "海上明月", "text": "Moonlight on the water.",
                                      "group_ids": [coast["id"], child["id"], first["id"]]})
        await page.locator("#kreaMotifsDialog").press("Escape")
        async with page.expect_response(lambda r: r.url.endswith("/api/krea-motifs")):
            await page.locator("#openKreaMotifs").click()
        await page.locator("#kreaMotifGroups").click()
        await group.select_option(label="第一册 / 海岸")
        await self.expect(parent.locator(f'option[value="{child["id"]}"]')).to_have_count(0)
        await self.expect(parent.locator(f'option[value="{coast["id"]}"]')).to_have_count(0)
        await name.fill("海景")
        await parent.select_option(second["id"])
        await save_group()
        await page.locator("#kreaMotifList").get_by_role("button", name="编辑").click()
        checks = page.locator("#kreaMotifGroupChecks")
        await self.expect(checks.get_by_label("第二册 / 海景 / 远景", exact=True)).to_be_checked()
        await self.expect(checks.get_by_label("第二册 / 海景", exact=True)).to_be_checked()
        await page.locator("#kreaMotifEditor").press("Escape")
        await page.locator("#kreaMotifGroups").click()
        await group.select_option(label="第二册 / 海景")
        messages = []

        async def confirm(dialog):
            messages.append(dialog.message)
            await dialog.accept()

        page.once("dialog", confirm)
        async with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/api/krea-motifs")):
            await editor.get_by_role("button", name="删除分组").click()
        self.assertEqual(len(messages), 1)
        self.assertIn("2 个文件夹", messages[0])
        self.assertIn("1 条母题", messages[0])
        self.assertIn("保留母题正文", messages[0])
        retained = store.list()["items"][0]
        self.assertEqual((retained["id"], retained["text"], retained["group_ids"]), (item["id"], item["text"], [first["id"]]))
        await self.expect(page.locator("#kreaMotifList")).to_contain_text("海上明月")

    async def test_default_motif_covers_credits_and_category_search(self):
        store = self.app[MANAGER_KEY].krea_motifs
        library = store.list()
        authored = [item for item in library["items"] if item["author"] == "辞雪沐春"]
        self.assertEqual(len(authored), 114)
        self.assertFalse(any(item["adapted"] for item in authored))
        original = authored[0]
        for alternate in authored:
            with Image.open(store.cover_path(alternate["cover_url"].rsplit("/", 1)[1])) as image:
                if image.height > image.width:
                    break
        else:
            self.fail("Expected a portrait cover in the defaults")
        broken = next(item for item in authored if item["id"] not in {original["id"], alternate["id"]})
        group_name = next(g["name"] for g in library["groups"] if g["id"] == original["group_ids"][0])
        custom = await store.save_item({"title": "候船室习作", "text": "A ferry terminal.", "author": "岸青", "adapted": True})
        await self.page.route("**" + broken["cover_url"], lambda route: route.fulfill(status=404))
        await self.switch_profile("krea2")
        await self.page.locator("#openKreaMotifs").click()
        search = self.page.locator("#kreaMotifSearch")
        results = self.page.locator("#kreaMotifList")
        await search.fill(original["author"])
        await self.expect(results.get_by_role("checkbox")).to_have_count(32)
        await self.expect(self.page.locator("#kreaMotifListStatus")).to_contain_text(f"{len(authored)} 条匹配")
        await search.fill(group_name)
        await self.expect(results.locator(".motif-categories").first).to_contain_text(group_name)
        await search.fill(original["title"])
        row = results.locator("article").filter(has=self.page.get_by_role("checkbox", name=original["title"], exact=True))
        await self.expect(row.locator(".motif-credit")).to_have_text("作者：辞雪沐春")
        cover = row.get_by_role("img")
        await self.expect(cover).to_have_attribute("loading", "lazy")
        await self.expect(cover).to_have_attribute("src", original["cover_url"])
        await self.expect(cover).to_have_js_property("complete", True)
        self.assertGreater(await cover.evaluate("e => e.naturalWidth"), 0)
        editor = self.page.locator("#kreaMotifEditor")
        preview = editor.locator("#kreaMotifEditorCover img")
        thumbnail = await cover.bounding_box()
        self.assertAlmostEqual(thumbnail["width"], 180, delta=1)
        self.assertAlmostEqual(thumbnail["width"] / thumbnail["height"],
                               await cover.evaluate("e => e.naturalWidth / e.naturalHeight"), delta=0.02)
        await row.get_by_role("button", name="编辑").click()
        await self.expect(preview).to_have_attribute("src", original["cover_url"])
        await preview.evaluate("e => e.decode()")
        large = await preview.bounding_box()
        self.assertGreater(max(large["width"], large["height"]), max(thumbnail["width"], thumbnail["height"]))
        await self.page.keyboard.press("Escape")
        await self.expect(preview).to_have_count(0)
        await self.page.set_viewport_size({"width": 390, "height": 844})
        await self.expect(cover).to_be_in_viewport()
        self.assertEqual(await cover.evaluate("e => getComputedStyle(e).objectFit"), "contain")
        # The cover is visible in both layouts. Wait for Chromium to apply the mobile width.
        await self.expect(cover).to_have_css("width", "112px")
        self.assertTrue(await row.evaluate("e => e.scrollWidth <= e.clientWidth + 1"))
        await self.expect(row.get_by_role("button", name="编辑")).to_be_visible()
        await search.fill(alternate["title"])
        portrait = results.get_by_role("img")
        # A lazy image can enter the DOM before Chromium starts its request.
        # decode() can reject in that interval even for a valid WebP.
        await self.expect(portrait).to_have_attribute("src", alternate["cover_url"])
        await self.expect(portrait).to_have_js_property("complete", True)
        await portrait.evaluate("e => e.decode()")
        portrait_box = await portrait.bounding_box()
        self.assertGreater(portrait_box["height"], portrait_box["width"])
        self.assertLessEqual(portrait_box["height"], 100)
        await results.get_by_role("button", name="编辑").click()
        await self.expect(preview).to_have_attribute("src", alternate["cover_url"])
        await preview.evaluate("e => e.decode()")
        await self.expect(preview).to_be_in_viewport()
        self.assertEqual(await preview.evaluate("e => getComputedStyle(e).objectFit"), "contain")
        mobile_preview = await preview.bounding_box()
        self.assertLessEqual(mobile_preview["height"], 250)
        natural_ratio = await preview.evaluate("e => e.naturalWidth / e.naturalHeight")
        self.assertAlmostEqual(mobile_preview["width"] / mobile_preview["height"], natural_ratio, delta=0.02)
        await self.expect(editor.get_by_role("button", name="保存母题")).to_be_in_viewport()
        await self.expect(self.page.get_by_label("作者", exact=True)).to_have_value(alternate["author"])
        await self.expect(self.page.locator("#kreaMotifText")).to_have_value(alternate["text"])
        await self.page.locator("#kreaMotifText").scroll_into_view_if_needed()
        await self.expect(self.page.locator("#kreaMotifText")).to_be_in_viewport()
        await self.page.get_by_text("来源图片", exact=True).click()
        await self.expect(self.page.locator("#kreaMotifSourceFiles li")).to_have_text(alternate["sources"])
        await self.page.keyboard.press("Escape")
        for item in (broken, custom):
            await search.fill(item["title"])
            await self.expect(results.get_by_role("checkbox", name=item["title"], exact=True)).to_be_visible()
            await self.expect(results.get_by_role("img")).to_have_count(0)
            await results.get_by_role("button", name="编辑").click()
            await self.expect(editor).to_be_visible()
            await self.expect(preview).to_have_count(0)
            await self.page.keyboard.press("Escape")
        await self.page.locator("#kreaMotifCreate").click()
        await self.expect(editor).to_be_visible()
        await self.expect(preview).to_have_count(0)
        await self.page.keyboard.press("Escape")
        await search.fill(custom["author"])
        await self.expect(results.get_by_role("checkbox")).to_have_count(1)
        await self.expect(results.locator(".krea-prompt-body")).to_have_text(custom["text"])
        await self.expect(results.locator(".motif-credit")).to_have_text("适龄改编 · 原作：岸青")

    async def test_legacy_draw_controls_stay_removed_across_all_pool_views(self):
        await self.switch_profile("krea2")
        await self.page.evaluate("persistNow()")
        await self.switch_profile("anima")
        # Install old settings before the new document reads its saved drafts.
        await self.page.add_init_script("""(() => {
          const policy = {mode: 'uniform', avoid_recent: 90};
          let count = 0;
          for (const storageKey of ['anima-random-studio:draft:v4', 'anima-studio:workbenches:v1']) {
            const raw = localStorage.getItem(storageKey);
            if (!raw) continue;
            const draft = JSON.parse(raw, (key, value) => {
              if (key === 'pools' && value) {
                for (const section of Object.values(value)) { section.draw = policy; count++; }
              }
              if (['character_pool', 'clothing_pool', 'motif_pool'].includes(key) && value) {
                value.draw = policy;
                count++;
              }
              if (key === 'settings' && value.model_profile === 'krea2') {
                value.krea_prompt_pool = {enabled:true, ids:['legacy-prose'], excluded_ids:[], draw:policy};
                count++;
              }
              if (key === 'profileDrafts' && value.krea2) {
                value.krea2.kreaPromptPoolEnabled = true;
                value.krea2.kreaPromptPoolSelection = ['legacy-prose'];
                value.krea2.kreaPromptPoolMode = 'uniform';
                value.krea2.kreaPromptPoolAvoid = 90;
              }
              return value;
            });
            localStorage.setItem(storageKey, JSON.stringify(draft));
          }
          window.legacyPoolsSeeded = count;
        })()""")
        await self.page.reload()
        await self.page.wait_for_function("typeof initialized !== 'undefined' && initialized")
        self.assertGreater(await self.page.evaluate("window.legacyPoolsSeeded"), 0)

        async def assert_automatic_draws():
            controls = self.page.locator("[data-draw-mode], [data-cast-draw], [data-cast-recent], "
                                         "#krea_prompt_pool_mode, #krea_prompt_pool_avoid")
            await self.expect(controls).to_have_count(0)
            settings = await self.page.evaluate("readSettings()")
            self.assertNotIn("krea_prompt_pool", settings)
            pools = list(settings["pools"].values())
            if settings["model_profile"] == "krea2":
                pools.extend(settings["krea_cast"][key] for key in ("character_pool", "clothing_pool", "motif_pool"))
            self.assertTrue(all("draw" not in pool for pool in pools), pools)

        await self.expect(self.page.locator('[data-manage="pose"]')).to_be_visible()
        await assert_automatic_draws()
        await self.switch_profile("krea2")
        await self.expect(self.page.locator("#kreaCastMode, #openKreaPromptPool")).to_have_count(0)
        self.assertFalse(await self.page.evaluate("Object.keys(profileDrafts.krea2).some(key => key.startsWith('kreaPromptPool'))"))
        await assert_automatic_draws()
        await self.expect(self.page.locator("#openKreaMotifs")).to_be_visible()
        await assert_automatic_draws()

    async def test_resource_modules_warn_only_when_enabled_and_clear_on_disable(self):
        await self.resource_fixture([])
        await self.expect(self.page.locator("#resourceWarning")).to_be_hidden()
        await self.page.locator('[data-workbench="single"]').click()
        await self.page.locator('[data-single-category="repair"]').click()
        await self.page.locator("#seedvr2_enabled").check()
        await self.expect(self.page.locator("#resourceIssue_seedvr2")).to_contain_text("缺少可用 SeedVR2 模型")
        await self.expect(self.page.locator("#resourceIssue_seedvr2")).to_be_visible()
        await self.expect(self.page.locator("#resourceWarning")).to_be_hidden()
        await self.expect(self.page.locator("#startButton")).to_be_disabled()
        await self.page.screenshot(path=str(APP_DIR / "output" / "playwright" / "resource-seed-missing-enabled.png"))
        await self.page.locator("#seedvr2_enabled").uncheck()
        await self.expect(self.page.locator("#resourceIssue_seedvr2")).to_be_hidden()
        await self.expect(self.page.locator("#startButton")).to_be_enabled()

    async def test_resource_auto_replacement_persists_actual_choice_and_origin(self):
        await self.resource_fixture(["custom/seed-7b.safetensors"])
        await self.page.locator('[data-workbench="single"]').click()
        await self.page.locator('[data-single-category="repair"]').click()
        await self.page.locator("#seedvr2_enabled").check()
        await self.expect(self.page.locator("#seedvr2_model_name")).to_have_value("custom/seed-7b.safetensors")
        await self.expect(self.page.locator("#seedvr2_vae_name")).to_have_value("custom/seed-vae.safetensors")
        await self.expect(self.page.locator("#resourceIssue_seedvr2")).to_be_hidden()
        await self.page.wait_for_function("JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY)).drafts.single.anima.settings.upscalers.seedvr2.model_name === 'custom/seed-7b.safetensors'")
        saved = await self.page.evaluate("JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY)).drafts.single.anima.settings")
        self.assertTrue(any(item["to"] == "custom/seed-7b.safetensors" for item in saved["resource_replacements"]))
        await self.page.locator("#seedvr2_enabled").uncheck()
        await self.expect(self.page.locator("#seedvr2_model_name")).to_have_value("custom/seed-7b.safetensors")
        await self.page.wait_for_function("JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY)).drafts.single.anima.settings.upscalers.seedvr2.enabled === false")
        await self.page.reload()
        await self.page.wait_for_function("initialized && singleWorkbenchState.ready")
        await self.expect(self.page.locator("#seedvr2_model_name")).to_have_value("custom/seed-7b.safetensors")
        await self.expect(self.page.locator("#seedvr2_enabled")).not_to_be_checked()
        restored = await self.page.evaluate("readSettings().resource_replacements")
        self.assertTrue(any(item["to"] == "custom/seed-7b.safetensors" for item in restored))

    async def test_resource_codecs_keep_independent_single_and_random_drafts(self):
        await self.resource_fixture([])
        await self.page.locator("#clip_name").select_option("custom/clip-a.safetensors")
        await self.page.locator('[data-workbench="single"]').click()
        await self.page.locator("#clip_name").select_option("custom/clip-b.safetensors")
        await self.page.locator('[data-workbench="random"]').click()
        await self.expect(self.page.locator("#clip_name")).to_have_value("custom/clip-a.safetensors")
        await self.page.locator('[data-workbench="single"]').click()
        await self.expect(self.page.locator("#clip_name")).to_have_value("custom/clip-b.safetensors")
        values = await self.page.evaluate("({form: ui.clip_name.value, submitted: readSettings().clip_name})")
        self.assertEqual(values, {"form": "custom/clip-b.safetensors", "submitted": "custom/clip-b.safetensors"})

    def use_inspected_resources(self):
        from test_resource_resolution_api import InspectedComfy
        peer = InspectedComfy()
        self.comfy.resource_inventory = peer.resource_inventory
        self.comfy.resource_inspection = peer.resource_inspection
        return peer

    @launcher_owned
    async def test_switch_drops_both_old_scan_replies_and_keeps_window_edits(self):
        peer = self.use_inspected_resources()
        peer.inventory["models"].append("old-scan.safetensors")
        self.comfy.preview_items = [{"filename": "old-lora.safetensors"}]
        self.comfy.scan_resources = peer.scan_resources
        gates = [self.hold("POST", "/api/resources/scan") for _ in range(2)]
        owner = await (await self.context.request.get(self.origin + "/api/launcher-health")).json()
        switch_id = secrets.token_hex(16)

        async def switch(action):
            response = await self.context.request.post(self.origin + "/api/launcher-switch", data={
                "action": action, "switch_id": switch_id, "instance_id": owner["instance_id"],
                "token": self.switch_token,
            })
            self.assertEqual(response.status, 200, await response.text())

        field = self.page.locator("#extra_prompt")
        await field.locator("xpath=ancestor::details/summary").click()
        await field.fill("geometric landscape")
        await self.page.locator("#manageResourceOwnership").click()
        refresh = self.page.locator("#refreshResourceClassification")
        await refresh.click()
        await asyncio.gather(*(self.entered(gate) for gate in gates))
        await switch("wait")
        await self.expect(self.page.locator("#connection")).to_contain_text("切换中", timeout=12000)
        await self.expect(refresh).to_be_disabled()
        await self.expect(self.page.locator("#startButton")).to_be_disabled()
        self.assertTrue(await self.page.evaluate("!ownershipScans.busy && !resourceResolutionState.result"))
        peer.inventory["models"][-1] = "new-scan.safetensors"
        self.comfy.preview_items = [{"filename": "new-lora.safetensors"}]
        await switch("cancel")
        await self.expect(refresh).to_be_enabled(timeout=12000)
        await self.page.wait_for_function("""resources.models.includes('new-scan.safetensors') &&
            loraInventory.some(row => row.filename === 'new-lora.safetensors')""")
        await self.page.locator("#ownershipKind").select_option("loras")
        await self.page.locator("#ownershipSearch").fill("new-lora")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("new-lora.safetensors")
        for gate in gates:
            await self.release(gate)
        await self.expect(self.page.locator("#ownershipSearch")).to_have_value("new-lora")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("new-lora.safetensors")
        await self.expect(self.page.locator("#extra_prompt")).to_have_value("geometric landscape")
        self.assertTrue(await self.page.evaluate("""resources.models.includes('new-scan.safetensors') &&
            !resources.models.includes('old-scan.safetensors') &&
            loraInventory.some(row => row.filename === 'new-lora.safetensors') &&
            !loraInventory.some(row => row.filename === 'old-lora.safetensors')"""))
        self.assertCountEqual(peer.scan_calls, ["models", "loras"])

    async def test_resource_scan_preserves_an_unsaved_and_cleared_role_and_reports_each_side(self):
        from anima_webui.comfy import ResourceScanError

        peer = self.use_inspected_resources()
        name = peer.probes[2]["name"]
        self.comfy.preview_items = [{"filename": "before.safetensors"}]
        calls = []
        lora_entered, release_lora = asyncio.Event(), asyncio.Event()

        async def scan(kind):
            calls.append(kind)
            if kind == "loras" and calls.count(kind) == 1:
                lora_entered.set()
                await release_lora.wait()
                raise ResourceScanError("scan_cancelled", "插件已取消扫描")
            if kind == "loras":
                self.comfy.preview_items = [{"filename": "after.safetensors"}]
            elif calls.count(kind) == 1:
                peer.inventory["models"].append("added.safetensors")

        self.comfy.scan_resources = scan
        await self.page.locator("#manageResourceOwnership").click()
        kind = self.page.locator("#ownershipKind")
        refresh = self.page.locator("#refreshResourceClassification")
        search = self.page.locator("#ownershipSearch")
        await kind.select_option("loras")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("before.safetensors")
        await kind.select_option("clips")
        await search.fill(name)
        row = self.page.locator(".ownership-row").filter(has_text=name)
        await row.locator("select").select_option("anima.clip")
        self.assertEqual(calls, [])
        try:
            await refresh.click()
            await asyncio.wait_for(lora_entered.wait(), 10)
            await self.expect(refresh).to_be_disabled()
            await self.expect(self.page.locator("#ownershipModelsScan")).to_contain_text("已完成扫描")
            await self.expect(self.page.locator("#ownershipLorasScan")).to_contain_text("正在扫描")
            await self.expect(kind).to_have_value("clips")
            await self.expect(search).to_have_value(name)
            await self.expect(row.locator("select")).to_have_value("anima.clip")
            await self.page.wait_for_function("resources.models.includes('added.safetensors')")
        finally:
            release_lora.set()
        await self.expect(refresh).to_be_enabled()
        await self.expect(self.page.locator("#ownershipLorasScan")).to_contain_text("已取消扫描，保留")
        await search.fill("")
        await kind.select_option("loras")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("before.safetensors")
        await kind.select_option("clips")
        await self.expect(row.locator("select")).to_have_value("anima.clip")
        await row.get_by_role("button", name="保存用途").click()
        await self.expect(row).to_contain_text("手动用途")
        self.assertCountEqual(calls, ["models", "loras"])
        await row.locator("select").select_option("")
        await refresh.click()
        await self.expect(self.page.locator("#ownershipLorasScan")).to_contain_text("已完成扫描")
        await self.expect(refresh).to_be_enabled()
        await self.expect(row.locator("select")).to_have_value("")
        await self.expect(row.get_by_role("button", name="保存用途")).to_be_disabled()
        await kind.select_option("loras")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("after.safetensors")
        self.assertCountEqual(calls, ["models", "loras"] * 2)
        self.assertEqual(self.requests.count(("POST", "/api/resources/scan")), 4)

    async def test_metadata_foreground_progress_results_and_fresh_selectors(self):
        peer = self.use_inspected_resources()
        self.comfy.scan_resources = peer.scan_resources
        self.comfy.preview_items = [{"filename": "ocean.safetensors", "base_model": "Unknown"}]
        release = asyncio.Event()
        calls = []

        async def fetch(kind, report):
            calls.append(kind)
            self.assertCountEqual(peer.scan_calls, ["models", "loras"])
            if kind == "loras":
                report({"status": "processing", "total": 4, "handled": 2, "updated": 1, "skipped_count": 1,
                        "failure_count": 0, "current_name": "Ocean <test>"})
                await release.wait()
                self.comfy.preview_items[0].update(base_model="Anima", trigger_words=["waves"], display_name="Ocean")
                return {"status": "completed", "total": 4, "updated": 2, "skipped_count": 1,
                        "failure_count": 1, "unprocessed": 0,
                        "failures": [{"name": "missing.safetensors", "error": "资料来源未找到此模型"}]}
            peer.inventory["models"].append("fresh-model.safetensors")
            peer.probes.append(peer.item("models", "fresh-model.safetensors", ["anima.model"]))
            return {"status": "completed", "total": 1, "updated": 1, "skipped_count": 0,
                    "failure_count": 0, "unprocessed": 0}

        self.comfy.fetch_manager_metadata = fetch
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("loras")
        await self.page.locator("#ownershipSearch").fill("ocean")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("ocean.safetensors")
        self.assertFalse(calls or peer.scan_calls)
        dialog = self.page.locator("#metadataDialog")
        start = self.page.locator("#fetchResourceMetadata")
        await start.click()
        try:
            await self.expect(dialog).to_contain_text("Ocean <test>")
            await self.expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "50")
            await self.expect(start).to_be_disabled()
            await self.expect(self.page.locator("#refreshResourceClassification")).to_be_disabled()
            await self.page.keyboard.press("Escape")
            await self.page.mouse.click(4, 4)
            await self.expect(dialog).to_be_visible()
            self.assertEqual(calls, ["loras"])
            await self.page.set_viewport_size({"width": 375, "height": 740})
            self.assertTrue(await dialog.evaluate("el => el.scrollWidth <= el.clientWidth"))
            await self.page.screenshot(path=str(APP_DIR / "output" / "playwright" / "metadata-running.png"))
        finally:
            release.set()
        await self.expect(self.page.locator("#metadataDone")).to_be_visible()
        self.assertEqual(calls, ["loras", "models"])
        await self.expect(dialog).to_contain_text("部分失败")
        await self.expect(dialog).to_contain_text("已更新 2 项")
        await dialog.locator("summary").click()
        await self.expect(dialog).to_contain_text("资料来源未找到此模型")
        await self.expect(dialog.locator("li").filter(has_text="missing.safetensors")).to_be_visible()
        self.assertTrue(await dialog.evaluate("el => el.scrollWidth <= el.clientWidth"))
        await self.page.screenshot(path=str(APP_DIR / "output" / "playwright" / "metadata-result.png"))
        await self.page.locator("#metadataDone").click()
        await self.expect(dialog).to_be_hidden()
        await self.expect(self.page.locator("#ownershipSearch")).to_have_value("ocean")
        await self.expect(self.page.locator("#ownershipList")).to_contain_text("Anima")
        await self.expect(self.page.locator("#loraCatalog")).to_contain_text("waves")
        await self.expect(self.page.locator("#model_name option[value='fresh-model.safetensors']")).to_have_count(1)
        self.assertEqual(self.requests.count(("POST", "/api/resources/scan")), 2)

    async def test_metadata_cancel_waits_for_plugin_and_does_not_continue(self):
        self.comfy.scan_resources = self.use_inspected_resources().scan_resources
        cancelled, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def fetch(kind, report):
            calls.append(kind)
            report({"status": "started", "total": 3, "handled": 0, "updated": 0,
                    "failure_count": 0, "skipped_count": 0})
            await release.wait()
            return {"status": "cancelled", "updated": 1, "skipped_count": 0,
                    "failure_count": 0, "unprocessed": 2, "total": 3}

        async def cancel(kind):
            calls.append("cancel-" + kind)
            cancelled.set()

        self.comfy.fetch_manager_metadata = fetch
        self.comfy.cancel_manager_metadata = cancel
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#fetchResourceMetadata").click()
        try:
            await self.expect(self.page.locator("#metadataHandled")).to_contain_text("0 / 3")
            await self.page.locator("#metadataCancel").click()
            await self.expect(self.page.locator("#metadataWarning")).to_contain_text("其他窗口")
            await self.page.locator("#metadataContinue").click()
            self.assertFalse(cancelled.is_set())
            await self.page.locator("#metadataCancel").click()
            await self.page.locator("#metadataConfirmCancel").click()
            await asyncio.wait_for(cancelled.wait(), 5)
            await self.expect(self.page.locator("#metadataDone")).to_be_hidden()
        finally:
            release.set()
        await self.expect(self.page.locator("#metadataResults")).to_contain_text("已取消")
        await self.expect(self.page.locator("#metadataResults")).to_contain_text("未执行 2 项")
        self.assertEqual(calls, ["loras", "cancel-loras"])

    async def test_metadata_refresh_preserves_saved_settings_draft_and_cached_library(self):
        from anima_webui.server import LORA_LIBRARY_KEY, LORA_TRIGGER_OVERRIDES_KEY

        peer = self.use_inspected_resources()
        self.comfy.scan_resources = peer.scan_resources
        name = "tide.safetensors"
        self.comfy.preview_items = [{"filename": name, "display_name": "Old tide", "trigger_words": ["old"],
                                     "file_path": str(self.root / name), "base_model": "Anima"}]
        library = self.app[LORA_LIBRARY_KEY]
        item, = await library.inventory(refresh=True)
        await library.update_item(item["id"], {"default_strength": 0.65})
        await self.app[LORA_TRIGGER_OVERRIDES_KEY].set(name, ["my-override"])

        async def fetch(kind, report):
            if kind == "loras":
                self.comfy.preview_items[0].update(display_name="New tide", trigger_words=["new"])
            return {"status": "completed", "total": 1, "updated": int(kind == "loras"),
                    "skipped_count": int(kind == "models"), "failure_count": 0, "unprocessed": 0}

        self.comfy.fetch_manager_metadata = fetch
        page = self.page
        await page.reload()
        await page.wait_for_function("initialized && resourcesLoaded && loraInventoryLoaded")
        model = page.locator("#model_name")
        await model.select_option("custom-anima.safetensors")
        await page.locator(".lora-section > summary").click()
        await page.locator("#addLora").click()
        await page.locator("#lmExpandCompact").click()
        await self.expect(page.locator("#lmCatalog")).to_contain_text("Old tide")
        await page.keyboard.press("Escape")
        await page.locator("#loraDialog").get_by_role("button", name="完成", exact=True).click()
        await self.expect(page.locator("#loraDialog")).to_be_hidden()
        self.assertNotIn(("POST", "/api/resources/metadata/fetch"), self.requests)
        await page.locator("#manageResourceOwnership").click()
        await page.locator("#ownershipKind").select_option("clips")
        row = page.locator(".ownership-row").filter(has_text=peer.probes[2]["name"])
        await row.locator("select").select_option("anima.clip")
        await row.get_by_role("button", name="保存用途").click()
        await self.expect(row).to_contain_text("手动用途")
        await row.locator("select").select_option("")
        await page.locator("#fetchResourceMetadata").click()
        await self.expect(page.locator("#metadataResults")).to_contain_text("已跳过 1 项")
        await page.locator("#metadataDone").click()
        await self.expect(row).to_contain_text("手动用途")
        await self.expect(row.locator("select")).to_have_value("")
        await page.locator("#closeResourceOwnership").click()
        await self.expect(model).to_have_value("custom-anima.safetensors")
        await page.locator("#addLora").click()
        await self.expect(page.locator("#loraCatalog")).to_contain_text("my-override")
        refreshed = await page.evaluate("loraInventory[0]")
        self.assertEqual(refreshed["source_trigger_words"], ["new"])
        self.assertEqual(refreshed["default_strength"], 0.65)
        await page.locator("#lmExpandCompact").click()
        await self.expect(page.locator("#lmCatalog")).to_contain_text("New tide")
        self.assertEqual(self.requests.count(("POST", "/api/resources/metadata/fetch")), 2)

    async def test_metadata_reload_does_not_resume_or_send_the_next_request(self):
        peer = self.use_inspected_resources()
        self.comfy.scan_resources = peer.scan_resources
        calls = []

        async def fetch(kind, report):
            calls.append(kind)
            return {"status": "completed", "total": 1, "updated": 1,
                    "skipped_count": 0, "failure_count": 0, "unprocessed": 0}

        self.comfy.fetch_manager_metadata = fetch
        gate = self.hold("POST", "/api/resources/metadata/fetch")
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#fetchResourceMetadata").click()
        await self.entered(gate)
        await self.expect(self.page.locator("#metadataDialog")).to_be_visible()
        await self.page.reload()
        await self.page.wait_for_function("initialized && resourcesLoaded && loraInventoryLoaded")
        await self.release(gate)
        await self.page.locator("#manageResourceOwnership").click()
        await self.expect(self.page.locator("#metadataDialog")).to_be_hidden()
        await self.expect(self.page.locator("#fetchResourceMetadata")).to_be_enabled()
        self.assertEqual(calls, ["loras"])
        self.assertCountEqual(peer.scan_calls, ["models", "loras"])
        self.assertNotIn(("POST", "/api/resources/metadata/cancel"), self.requests)

    async def test_resource_explicit_unknown_has_separate_reassign_and_switch_actions(self):
        await self.page.wait_for_function("resourcesLoaded && resourceResolutionState.result !== null")
        selected = await self.page.locator("#model_name").input_value()
        self.assertTrue(selected)
        await self.page.locator("#model_name").select_option(selected)
        await self.page.wait_for_function(
            "name => JSON.parse(localStorage.getItem(WORKBENCH_DRAFT_KEY))?.drafts.random.anima.settings.model_name === name",
            arg=selected)
        # Introduce the alternative only after the initial choice has been saved.
        peer = self.use_inspected_resources()
        self.assertNotIn(selected, peer.inventory["models"])
        self.comfy.base_models[selected] = "Unknown"
        peer.inventory["models"].append(selected)
        peer.probes.append(peer.item("models", selected, []))
        await self.page.reload()
        await self.page.wait_for_function("initialized && resourcesLoaded && resourceResolutionState.result !== null")
        warning = self.page.locator("#resourceWarning")
        change = warning.get_by_role("button", name="改用 custom-anima.safetensors")
        await self.expect(change).to_be_visible()
        await self.expect(self.page.locator("#model_name")).to_have_value(selected)
        await self.expect(self.page.locator("#startButton")).to_be_disabled()
        await warning.get_by_role("button", name="重新指定用途").click()
        await self.expect(self.page.locator("#ownershipKind")).to_have_value("models")
        await self.expect(self.page.locator("#ownershipSearch")).to_have_value(selected)
        await self.expect(self.page.locator("#ownershipList select")).to_be_focused()
        await self.page.locator("#closeResourceOwnership").click()
        await change.click()
        await self.expect(self.page.locator("#model_name")).to_have_value("custom-anima.safetensors")
        await self.expect(change).to_have_count(0)
        self.assertEqual(await self.page.evaluate("readSettings().model_name"), "custom-anima.safetensors")

    async def test_resource_conflict_prompts_before_saving_and_survives_reload(self):
        peer = self.use_inspected_resources()
        name = peer.probes[2]["name"]
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("clips")
        row = self.page.locator(".ownership-row").filter(has_text=name)
        await row.locator("select").select_option("krea2.clip")
        save = row.get_by_role("button", name="保存用途")
        prompts = []

        async def decide(dialog):
            prompts.append(dialog.message)
            if len(prompts) == 1:
                await dialog.dismiss()
            else:
                await dialog.accept()

        self.page.on("dialog", decide)
        await save.click()
        self.assertIn("冲突", prompts[0])
        self.assertNotIn(("PUT", "/api/resource-usages"), self.requests)
        await save.click()
        await self.expect(row).to_contain_text("手动用途：Krea 2 文本编码器")
        self.assertEqual(len(prompts), 2)
        await self.page.reload()
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("clips")
        await self.expect(row).to_contain_text("仅供主动选择")
        await self.expect(row.locator("select")).to_have_value("krea2.clip")
        await row.get_by_role("button", name="恢复自动识别").click()
        await self.expect(row).not_to_contain_text("手动用途")

    async def test_resource_name_only_and_replacement_carry_never_write_to_later_file(self):
        peer = self.use_inspected_resources()
        name = "loader-only.safetensors"
        peer.inventory["clips"].append(name)
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("clips")
        row = self.page.locator(".ownership-row").filter(has_text=name)
        await self.expect(row).to_contain_text("暂时无法核实文件身份")
        await row.locator("select").select_option("anima.clip")
        await row.get_by_role("button", name="保存用途").click()
        await self.expect(row).to_contain_text("手动用途：Anima 文本编码器")
        probe = peer.item("clips", name, [])
        peer.probes.append(probe)
        await self.page.reload()
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("clips")
        carry = row.get_by_role("button", name="沿用旧文件用途", exact=False)
        await self.expect(carry).to_be_visible()
        original = probe["fingerprint"]
        probe["fingerprint"] = "v2:replacement"
        await carry.click()
        await self.expect(self.page.locator("#ownershipError")).to_contain_text("文件已变化")
        stored = await (await self.context.request.get(self.origin + "/api/resource-usages")).json()
        self.assertEqual([entry["fingerprint"] for entry in stored["items"]], [""])
        probe["fingerprint"] = original
        await carry.click()
        await self.expect(row).to_contain_text("手动用途：Anima 文本编码器")
        stored = await (await self.context.request.get(self.origin + "/api/resource-usages")).json()
        self.assertEqual([entry["fingerprint"] for entry in stored["items"]], ["", original])

    async def test_resource_unknown_usage_can_be_assigned_and_removed_in_narrow_dialog(self):
        peer = self.use_inspected_resources()
        unknown = peer.item("clips", "my-models/unknown-encoder.safetensors", [])
        peer.inventory["clips"].append(unknown["name"])
        peer.probes.append(unknown)
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("clips")
        row = self.page.locator(".ownership-row").filter(has_text="unknown-encoder.safetensors")
        await row.locator("select").select_option("anima.clip")
        await row.get_by_role("button", name="保存用途").click()
        await self.expect(row).to_contain_text("用途：Anima 文本编码器")
        stored = await (await self.context.request.get(self.origin + "/api/resource-usages")).json()
        self.assertEqual(stored["items"], [{"kind": "clips", "name": unknown["name"], "roles": ["anima.clip"], "fingerprint": unknown["fingerprint"]}])
        await self.page.set_viewport_size({"width": 390, "height": 844})
        await self.expect(row.get_by_role("button", name="恢复自动识别")).to_be_visible()
        width = await self.page.locator("#resourceOwnershipDialog").evaluate("el => ({scroll: el.scrollWidth, client: el.clientWidth})")
        self.assertLessEqual(width["scroll"], width["client"])
        await row.scroll_into_view_if_needed()
        await self.page.screenshot(path=str(APP_DIR / "output" / "playwright" / "resource-usage-narrow.png"))
        await row.get_by_role("button", name="恢复自动识别").click()
        await self.expect(row).not_to_contain_text("手动用途")
        stored = await (await self.context.request.get(self.origin + "/api/resource-usages")).json()
        self.assertEqual(stored["items"], [])

    async def test_recognized_shared_vae_can_be_excluded_then_restored_to_auto(self):
        peer = self.use_inspected_resources()
        vae = next(item for item in peer.probes if item["roles"] == ["anima.vae", "krea2.vae"])
        vae.update(architecture="wan21_vae", evidence=["decoder.middle.0.residual.0.gamma"])
        await self.page.locator("#manageResourceOwnership").click()
        await self.page.locator("#ownershipKind").select_option("vaes")
        row = self.page.locator(".ownership-row").filter(has_text=vae["name"])
        await self.expect(row).to_contain_text("架构：Wan 2.1 VAE")
        await row.locator("select").select_option("exclude")
        await row.get_by_role("button", name="保存用途").click()
        await self.expect(row).to_contain_text("自动兼容用途：Anima、Krea 2")
        await self.expect(row).to_contain_text("手动用途：排除全部用途")
        stored = await (await self.context.request.get(self.origin + "/api/resource-usages")).json()
        self.assertEqual(stored["items"], [{"kind": "vaes", "name": vae["name"], "roles": [], "fingerprint": vae["fingerprint"]}])
        await row.get_by_role("button", name="恢复自动识别").click()
        await self.expect(row).not_to_contain_text("手动用途")
        await self.expect(row).to_contain_text("自动兼容用途：Anima、Krea 2")
        payload = await (await self.context.request.get(self.origin + "/api/resources?refresh=1")).json()
        result = next(item for item in payload["resource_catalog"] if item["name"] == vae["name"])
        self.assertIsNone(result["manual_roles"])
        self.assertEqual(result["roles"], vae["roles"])

    async def test_pool_and_import_dialog_keep_favorites_local(self):
        self.comfy.favorites_data["pose"]["items"] = [{"id": "stand", "groupIds": ["default"]}]
        await self.page.locator('[data-manage="pose"]').click()
        star = self.page.locator('[data-item-id="pose:stand"] .favorite-toggle')
        await self.expect(star).to_have_attribute("title", "加入收藏")
        await self.expect(self.page.locator("#importLegacyFavorites, #legacyFavoritesDialog")).to_have_count(0)
        # An empty thumbnail is part of the selection label, not an upload action.
        await self.expect(self.page.locator('[data-item-id="pose:stand"] .pool-thumb')).to_have_text("")
        await self.page.locator("#importCustom").click()
        await self.expect(self.page.locator("#importDialog")).to_be_visible()
        await self.expect(self.page.get_by_text("导入旧收藏", exact=True)).to_have_count(0)
        self.assertFalse(any(path.endswith("/legacy-import") for _, path in self.requests))

    async def test_clothing_review_applies_only_the_selected_update_and_keeps_explicit_triggers(self):
        page = self.page
        url = self.origin + "/api/custom-prompts"
        originals = []
        for title in ("River jacket", "Hill jacket"):
            response = await page.request.post(url, data={
                "section": "clothing", "title": title, "prompt": "blue coat", "trigger": ["Jacket_v1"],
                "subtitle": "initial", "natural_text": "A jacket."})
            self.assertEqual(response.status, 201)
            originals.append(await response.json())
        await page.locator('[data-manage="clothing"]').click()
        await page.locator("#importCustom").click()
        content = [{"section": "clothing", "title": item["title"], "prompt": "green coat", "subtitle": ""}
                   for item in originals]
        upload = page.locator("#importFile")
        await upload.set_input_files({"name": "changed.json", "mimeType": "application/json",
                                      "buffer": json.dumps({"items": content}).encode()})
        button = page.locator("#commitImport")
        await self.expect(page.locator(".import-differences").first).to_contain_text("请复核适配正文")
        await self.expect(page.locator(".import-differences").first).to_contain_text("将清空 说明")
        await self.expect(button).to_be_disabled()
        await page.get_by_role("checkbox", name="选择更新 River jacket").check()
        await page.get_by_role("button", name="采用所选更新").click()
        await self.expect(page.locator("#importSummary")).to_contain_text("更新 1")
        await self.expect(button).to_be_enabled()
        await button.click()
        await self.expect(page.locator("#importDialog")).to_be_hidden()
        values = (await (await page.request.get(url + "?section=clothing")).json())["items"]
        self.assertEqual([item["prompt"] for item in values], ["green coat", "blue coat"])
        self.assertEqual([item["subtitle"] for item in values], ["", "initial"])
        self.assertEqual(values[0]["trigger"], ["Jacket_v1"])
        self.assertEqual(values[0]["natural_text"], "A jacket.")
        await page.locator(f'[data-item-id="{values[0]["id"]}"] .item-edit').click()
        await self.expect(page.locator("#customClothingTrigger")).to_have_value("Jacket_v1")
        await page.locator("#customClothingTrigger").fill("Jacket_v2\nLining")
        await page.locator("#saveCustomEntry").click()
        await self.expect(page.locator("#customDialog")).to_be_hidden()
        self.assertEqual((await (await page.request.get(url + "?section=clothing")).json())["items"][0]["trigger"],
                         ["Jacket_v2", "Lining"])

    async def test_import_change_disables_previous_rows_and_keeps_editable_destination(self):
        await self.open_import()
        await self.choose_file("A")
        await self.preview_ready("A")
        delayed = self.hold("POST", "/api/custom-prompts/import/preview")
        await self.choose_file("B")
        await self.entered(delayed)
        await self.expect(self.page.locator("#commitImport")).to_be_disabled()
        # The native button suppresses .click() while disabled as well.
        await self.page.locator("#commitImport").evaluate("button => button.click()")
        self.assertNotIn(("POST", "/api/custom-prompts/import"), self.requests)
        await self.release(delayed)
        await self.preview_ready("B")
        await self.page.locator("#importBundleName").fill("Renamed B")
        async with self.page.expect_response(lambda response: response.url.endswith("/api/custom-prompts/import")):
            await self.page.locator("#commitImport").click()
        self.assertEqual([item["title"] for item in self.app[CUSTOM_PROMPTS_KEY].list("pose")], ["B"])
        with closing(sqlite3.connect(self.root / "data" / "creative.sqlite3")) as db:
            saved = json.loads(db.execute("SELECT content FROM pool_documents WHERE name='custom'").fetchone()[0])
        self.assertFalse((self.root / "data" / "custom_prompts.json").exists())
        self.assertIn("Renamed B", json.dumps(saved))
        await self.expect(self.page.locator("#poolGrid").get_by_text("B", exact=True)).to_be_visible()

    async def test_late_preview_success_or_failure_cannot_replace_newer_file(self):
        await self.open_import()
        for error in (False, True):
            old = self.hold("POST", "/api/custom-prompts/import/preview", error=error)
            await self.choose_file("Old" + str(error))
            await self.entered(old)
            await self.choose_file("New" + str(error))
            await self.preview_ready("New" + str(error))
            await self.release(old)
            await self.preview_ready("New" + str(error))
        await self.page.locator("#importFile").set_input_files({"name": "bad.txt", "mimeType": "text/plain", "buffer": b"bad"})
        await self.expect(self.page.locator("#commitImport")).to_be_disabled()

    async def test_old_import_commit_does_not_close_reopened_dialog(self):
        await self.open_import()
        await self.choose_file("A")
        await self.preview_ready("A")
        old = self.hold("POST", "/api/custom-prompts/import")
        await self.page.locator("#commitImport").click()
        await self.entered(old)
        await self.page.locator("#closeImport").click()
        await self.open_import()
        await self.choose_file("B")
        await self.preview_ready("B")
        await self.release(old)
        self.assertFalse(old.cancelled, "changing the view must not cancel a committed write")
        await self.expect(self.page.locator("#importDialog")).to_be_visible()
        await self.expect(self.page.locator("#importBundleName")).to_have_value("B")
        await self.preview_ready("B")
        self.assertEqual([item["title"] for item in self.app[CUSTOM_PROMPTS_KEY].list("pose")], ["A"])

    async def test_preset_switch_does_not_mix_profiles_or_change_saved_models(self):
        await self.open_presets()
        await self.new_preset("Anima style")
        old = self.hold("POST", "/api/style-presets")
        await self.page.locator("#stylePresetSave").click()
        await self.entered(old)
        before = self.app[STYLE_PRESETS_KEY].list("anima")["items"][0]
        await self.close_preset_editor()
        await self.switch_profile("krea2")
        await self.release(old)
        self.assertFalse(old.cancelled, "changing profiles must not cancel a committed write")
        await self.expect(self.page.locator("#presetList")).not_to_contain_text("Anima style")
        await self.switch_profile("anima")
        await self.expect(self.page.locator("#presetList")).to_contain_text("Anima style")
        row = self.page.locator(".preset-row").filter(has_text="Anima style")
        async with self.page.expect_response(lambda response: response.request.method == "PUT" and "/api/style-presets/" in response.url):
            await row.locator("[data-preset-favorite]").click()
        after = self.app[STYLE_PRESETS_KEY].list("anima")["items"][0]
        self.assertTrue(after["favorite"])
        self.assertEqual(after["settings"], before["settings"])
        self.assertEqual(self.app[STYLE_PRESETS_KEY].list("krea2")["count"], 0)

    async def test_preset_round_trip_keeps_new_input_and_shows_committed_save(self):
        await self.open_presets()
        await self.new_preset("Original")
        old = self.hold("POST", "/api/style-presets")
        await self.page.locator("#stylePresetSave").click()
        await self.entered(old)
        await self.close_preset_editor()
        await self.switch_profile("krea2")
        await self.switch_profile("anima")
        await self.new_preset("New draft name")
        await self.release(old)
        await self.expect(self.page.locator("#stylePresetName")).to_have_value("New draft name")
        await self.expect(self.page.locator("#presetList")).to_contain_text("Original")

    async def test_old_preset_list_cannot_hide_successful_save(self):
        await self.open_presets()
        await self.switch_profile("krea2")
        old = self.hold("GET", "/api/style-presets", profile="anima")
        await self.switch_profile("anima")
        await self.entered(old)
        await self.new_preset("New style")
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#presetList")).to_contain_text("New style")
        await self.release(old)
        await self.expect(self.page.locator("#presetList")).to_contain_text("New style")

    async def test_cross_profile_update_is_atomic_and_same_profile_edits_work(self):
        await self.open_presets()
        await self.new_preset("Protected")
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#presetList")).to_contain_text("Protected")
        item = self.app[STYLE_PRESETS_KEY].list("anima")["items"][0]
        path = self.root / "data" / "style_presets.json"
        before = path.read_bytes()
        response = await self.context.request.put(self.origin + "/api/style-presets/" + item["id"],
                                                  data={"favorite": True, "model_profile": "krea2"})
        self.assertEqual(response.status, 400)
        self.assertEqual(path.read_bytes(), before)
        await self.page.locator("[data-preset-rename]").click()
        await self.page.locator("#stylePresetName").fill("Renamed")
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#presetList")).to_contain_text("Renamed")
        await self.page.locator("[data-preset-update]").click()
        async with self.page.expect_response(lambda response: response.request.method == "PUT" and "/api/style-presets/" in response.url):
            await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#presetList")).to_contain_text("Renamed")
        after = self.app[STYLE_PRESETS_KEY].list("anima")["items"][0]
        self.assertEqual(after["settings"]["model_name"], item["settings"]["model_name"])
        self.assertEqual(after["settings"]["clip_name"], item["settings"]["clip_name"])

    async def test_preset_home_six_rows_and_scroll_edge_fades(self):
        await self.open_presets()
        await self.expect(self.page.locator("#presetEmpty")).to_be_visible()
        store = self.app[STYLE_PRESETS_KEY]
        for count in range(1, 8):
            await store.create({"name": f"风格 {count}", "settings": {"pipeline_version": 5}})
            if count not in {1, 6, 7}:
                continue
            await self.page.evaluate("loadStylePresets()")
            await self.expect(self.page.locator(".preset-row")).to_have_count(count)
            metrics = await self.page.locator("#presetList").evaluate("el => ({height: el.clientHeight, total: el.scrollHeight, rows: [...el.children].slice(0, 6).reduce((n,row) => n + row.getBoundingClientRect().height, 0), gap: parseFloat(getComputedStyle(el).rowGap)})")
            preview = metrics["gap"] + 24 if count > 6 else 0
            self.assertAlmostEqual(metrics["height"], metrics["rows"] + (min(count, 6) - 1) * metrics["gap"] + preview, delta=1)
            if count <= 6:
                await self.expect(self.page.locator("#presetScroll")).not_to_have_class(__import__("re").compile("can-scroll"))
        await self.expect(self.page.locator("#presetScroll")).to_have_class(__import__("re").compile("can-scroll-down"))
        await self.page.locator("#presetList").evaluate("el => { el.scrollTop = el.scrollHeight; }")
        await self.expect(self.page.locator("#presetScroll")).to_have_class(__import__("re").compile("can-scroll-up"))
        await self.expect(self.page.locator("#presetScroll")).not_to_have_class(__import__("re").compile("can-scroll-down"))

    async def test_preset_library_cover_groups_tags_and_batch(self):
        await self.new_preset("晨雾")
        for key in ("size", "repair", "img2img", "affixes"):
            await self.expect(self.page.locator("#stylePresetInclude_" + key)).not_to_be_checked()
        image = Image.new("RGB", (960, 720), "#778e9e")
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        await self.page.locator("#stylePresetCoverFile").set_input_files({"name": "mist.png", "mimeType": "image/png", "buffer": buffer.getvalue()})
        await self.expect(self.page.locator("#stylePresetCoverZoom")).to_be_visible()
        await self.page.locator("#stylePresetCoverZoom").evaluate("el => { el.value = '1.5'; el.dispatchEvent(new Event('input', {bubbles:true})); }")
        crop = await self.page.locator("#stylePresetCropStage").bounding_box()
        await self.page.mouse.move(crop["x"] + crop["width"] / 2, crop["y"] + crop["height"] / 2)
        await self.page.mouse.down()
        await self.page.mouse.move(crop["x"] + crop["width"] / 2 + 30, crop["y"] + crop["height"] / 2 + 15, steps=5)
        await self.page.mouse.up()
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#presetList")).to_contain_text("晨雾")
        store = self.app[STYLE_PRESETS_KEY]
        first = store.list("anima")["items"][0]
        self.assertTrue(first["cover_id"])
        saved_settings = json.loads(json.dumps(first["settings"]))
        await self.page.locator("#manageStylePresets").click()
        await self.page.get_by_role("button", name="新建收藏分组", exact=True).click()
        await self.page.locator("#stylePresetGroupName").fill("自然光")
        await self.page.locator("#stylePresetOrganizeSave").click()
        await self.expect(self.page.get_by_role("button", name="自然光", exact=True)).to_be_visible()
        await self.page.get_by_role("button", name="查看 晨雾", exact=True).click()
        await self.page.locator("#stylePresetGroups").get_by_label("自然光", exact=True).check()
        await self.page.locator("#stylePresetTags").fill("柔光, 水彩")
        await self.page.locator("#stylePresetSave").click()
        await self.expect(self.page.locator("#stylePresetEditor")).to_be_hidden()
        updated = store.list("anima")["items"][0]
        self.assertEqual(updated["settings"], saved_settings)
        self.assertTrue(updated["favorite"])
        self.assertEqual(updated["tags"], ["柔光", "水彩"])
        await store.create({"name": "工笔", "settings": {"pipeline_version": 5}, "tags": ["水彩"]})
        await self.page.evaluate("loadStylePresets()")
        await self.expect(self.page.locator(".spm-card")).to_have_count(2)
        await self.page.locator("#stylePresetSearch").fill("柔光")
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        await self.page.locator("#stylePresetSearch").fill("")
        await self.page.locator("#stylePresetSelect").click()
        await self.page.get_by_role("button", name="选择当前结果", exact=True).click()
        await self.page.locator('[data-batch-action="tags"]').click()
        await self.page.locator("#stylePresetBatchTags").fill("常用")
        await self.page.locator("#stylePresetOrganizeSave").click()
        await self.expect(self.page.locator("#stylePresetOrganize")).to_be_hidden()
        self.assertTrue(all("常用" in item["tags"] for item in store.list("anima")["items"]))
        await self.page.locator("#stylePresetSelect").click()
        await self.page.screenshot(path=str(APP_DIR / "output/playwright/preset-library-desktop.png"))
        await self.page.set_viewport_size({"width": 390, "height": 844})
        await self.page.evaluate("document.documentElement.dataset.theme = 'dark'")
        await self.page.screenshot(path=str(APP_DIR / "output/playwright/preset-library-mobile-dark.png"))
        bounds = await self.page.locator("#stylePresetManager").bounding_box()
        self.assertLessEqual(bounds["width"], 390)
        self.assertGreaterEqual(bounds["x"], 0)
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#stylePresetManager")).to_be_hidden()

    async def test_preset_apply_retains_current_fields_in_both_profiles_and_workbenches(self):
        for model in ("anima", "krea2"):
            for workbench in ("random", "single"):
                await self.page.locator(f'#{workbench}WorkbenchTab').click()
                await self.switch_profile(model)
                if workbench == "single":
                    await self.page.locator("#single_positive_prompt").fill("current scene stays")
                await self.page.evaluate("draft.fixed.pose = 'inactive pool draft'")
                current = await self.page.evaluate("readSettings()")
                captured = json.loads(json.dumps(current))
                captured["cfg"] = 7
                captured["width"] = 1024
                captured["single"]["positive_prompt"] = "must never replace current scene"
                captured["single"]["weight_dtype"] = "fp8_e4m3fn"
                captured["single"]["vae_decode"]["tile_size"] = 1024
                item = await self.app[STYLE_PRESETS_KEY].create({"name": f"Portable {model} {workbench}", "model_profile": model, "settings": captured})
                if workbench == "single":
                    await self.page.locator("#singleCategory_more").click()
                await self.open_presets()
                await self.page.evaluate("loadStylePresets()")
                await self.page.locator(f'[data-preset-id="{item["id"]}"] .preset-apply').click()
                await self.page.wait_for_function("readSettings().cfg === 7")
                after = await self.page.evaluate("readSettings()")
                self.assertEqual(await self.page.evaluate("draft.fixed.pose"), "inactive pool draft")
                self.assertNotIn("krea_prompt_pool", after)
                self.assertEqual(after.get("krea_cast"), current.get("krea_cast"))
                for key in ("width", "height", "pipeline_version", "workbench", "generation_mode", "pools", "upscalers"):
                    self.assertEqual(after[key], current[key], (model, workbench, key))
                for key in ("positive_prompt", "prefix", "suffix", "prompt_processing", "weight_dtype", "vae_encode", "vae_decode", "input_image_id"):
                    self.assertEqual(after["single"][key], current["single"][key], (model, workbench, key))
                if workbench == "single":
                    await self.page.locator("#singleCategory_common").click()

    async def test_preset_polish_motion_dirty_mobile_and_read_only(self):
        await self.page.emulate_media(reduced_motion="no-preference")
        await self.new_preset("尚未保存的柔光")
        await self.page.wait_for_function("document.querySelector('#stylePresetEditor').dataset.motionState === 'open'")
        artifacts = APP_DIR / "output" / "playwright"
        artifacts.mkdir(parents=True, exist_ok=True)
        await self.page.evaluate("document.documentElement.dataset.theme = 'light'")
        await self.page.wait_for_function("() => !document.querySelector('#stylePresetEditor').getAnimations({subtree: true}).some(a => a.playState === 'running' && Number.isFinite(a.effect?.getComputedTiming().iterations))", timeout=5000)
        await self.page.screenshot(path=str(artifacts / "preset-editor-light.png"))
        await self.page.evaluate("document.documentElement.dataset.theme = 'dark'")
        await self.page.wait_for_function("() => !document.querySelector('#stylePresetEditor').getAnimations({subtree: true}).some(a => a.playState === 'running' && Number.isFinite(a.effect?.getComputedTiming().iterations))", timeout=5000)
        await self.page.screenshot(path=str(artifacts / "preset-editor-dark.png"))
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#stylePresetConfirm")).to_be_visible()
        await self.page.locator("#stylePresetConfirm").get_by_role("button", name="取消", exact=True).click()
        await self.expect(self.page.locator("#stylePresetConfirm")).to_be_hidden()
        await self.expect(self.page.locator("#stylePresetName")).to_have_value("尚未保存的柔光")
        await self.page.keyboard.press("Escape")
        await self.page.locator("#stylePresetConfirmAccept").click()
        await self.expect(self.page.locator("#stylePresetEditor")).to_be_hidden()
        await self.expect(self.page.locator("#savePreset")).to_be_focused()
        self.assertEqual(self.app[STYLE_PRESETS_KEY].list("anima")["count"], 0)

        await self.page.locator("#manageStylePresets").click()
        await self.page.wait_for_function("document.querySelector('#stylePresetManager').dataset.motionState === 'open'")
        reversal = await self.page.evaluate("""async () => {
          const dialog = document.querySelector('#stylePresetManager');
          dialog.querySelector('.spm-heading .spm-icon-button').click();
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const before = StudioMotion.snapshot(dialog, 'presence');
          void StylePresetManager.open();
          const after = StudioMotion.snapshot(dialog, 'presence');
          return {before: before.value.progress, after: after.value.progress,
                  moving: before.active, target: StudioMotion.target(dialog)};
        }""")
        self.assertTrue(reversal["moving"])
        self.assertLess(reversal["before"], 1)
        self.assertEqual(reversal["before"], reversal["after"], "reopening must start from the presented frame")
        self.assertTrue(reversal["target"])
        await self.page.wait_for_function("document.querySelector('#stylePresetManager').dataset.motionState === 'open'")
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#stylePresetManager")).to_be_hidden()
        await self.expect(self.page.locator("#manageStylePresets")).to_be_focused()

        await self.page.set_viewport_size({"width": 390, "height": 844})
        await self.page.locator("#manageStylePresets").click()
        await self.page.locator("#stylePresetFiltersToggle").click()
        await self.expect(self.page.locator("#stylePresetFiltersToggle")).to_have_attribute("aria-expanded", "true")
        await self.expect(self.page.locator("#stylePresetFilters")).to_be_visible()
        await self.page.locator('#stylePresetFilters [data-collection="favorite"]').click()
        await self.expect(self.page.locator('#stylePresetFilters [data-collection="favorite"]')).to_be_focused()
        await self.page.locator("#stylePresetFiltersToggle").click()
        await self.expect(self.page.locator("#stylePresetFilters")).to_be_hidden()
        await self.expect(self.page.locator("#stylePresetFiltersToggle")).to_have_attribute("aria-expanded", "false")
        await self.page.keyboard.press("Escape")
        await self.expect(self.page.locator("#stylePresetManager")).to_be_hidden()

        await self.app[STYLE_PRESETS_KEY].create({"name": "只读收藏", "favorite": True, "settings": {"pipeline_version": 5}})
        await self.page.evaluate("""() => {
          config.storage_status.style_presets = {read_only: true, reason: '验收用只读状态'};
          renderStorageStatus();
        }""")
        await self.page.locator("#manageStylePresets").click()
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        await self.expect(self.page.locator("#stylePresetNew")).to_be_disabled()
        await self.expect(self.page.locator(".spm-star")).to_be_disabled()
        await self.expect(self.page.locator(".spm-apply")).to_be_enabled()
        await self.expect(self.page.locator("#stylePresetSearch")).to_be_enabled()
        await self.page.locator("#stylePresetSearch").fill("只读")
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        await self.expect(self.page.locator(".spm-content > .spm-error")).to_contain_text("只读")
        await self.page.get_by_role("button", name="查看 只读收藏", exact=True).click()
        await self.expect(self.page.locator("#stylePresetSave")).to_be_disabled()
        await self.expect(self.page.locator("#stylePresetCoverFile")).to_be_disabled()

    async def test_preset_polish_repair_version_confirmation_preserves_current_content(self):
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#single_positive_prompt").fill("current portrait remains")
        current = await self.page.evaluate("readSettings()")
        self.assertEqual(current["pipeline_version"], 5)
        captured = json.loads(json.dumps(current))
        captured["pipeline_version"] = 2
        captured["cfg"] = 7
        captured["width"] = 1024
        captured["single"]["positive_prompt"] = "old scene must not return"
        captured["single"]["prefix"] = "old prefix"
        item = await self.app[STYLE_PRESETS_KEY].create({"name": "旧版放大修复", "settings": captured, "include": {"repair": True}})
        await self.page.locator("#singleCategory_more").click()
        await self.open_presets()
        await self.page.evaluate("loadStylePresets()")
        apply = self.page.locator(f'[data-preset-id="{item["id"]}"] .preset-apply')
        await apply.click()
        await self.expect(self.page.locator("#stylePresetConfirm")).to_contain_text("v5 切换到 v2")
        await self.page.locator("#stylePresetConfirm").get_by_role("button", name="取消", exact=True).click()
        await self.expect(self.page.locator("#stylePresetConfirm")).to_be_hidden()
        self.assertEqual(await self.page.evaluate("readSettings()"), current)
        await apply.click()
        await self.page.locator("#stylePresetConfirmAccept").click()
        await self.page.wait_for_function("readSettings().pipeline_version === 2")
        after = await self.page.evaluate("readSettings()")
        self.assertEqual(after["cfg"], 7)
        self.assertNotIn("krea_prompt_pool", after)
        for key in ("width", "height", "workbench", "generation_mode", "pools"):
            self.assertEqual(after[key], current[key], key)
        for key in ("positive_prompt", "prefix", "suffix", "prompt_processing", "weight_dtype", "vae_encode", "vae_decode", "input_image_id"):
            self.assertEqual(after["single"][key], current["single"][key], key)

    async def test_preset_polish_closed_library_ignores_pending_resolve(self):
        current = await self.page.evaluate("readSettings()")
        item = await self.app[STYLE_PRESETS_KEY].create({"name": "迟到的风格", "settings": {**current, "cfg": 7}})
        await self.open_presets()
        await self.page.locator("#manageStylePresets").click()
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        gate = self.hold("POST", f'/api/style-presets/{item["id"]}/resolve')
        await self.page.locator(".spm-apply").click()
        await self.entered(gate)
        await self.page.locator("#stylePresetManager .spm-heading .spm-icon-button").click()
        await self.expect(self.page.locator("#stylePresetManager")).to_be_hidden()
        await self.page.locator("#manageStylePresets").click()
        await self.expect(self.page.locator("#stylePresetManager")).to_be_visible()
        async with self.page.expect_response(lambda response: response.url.endswith(f'/api/style-presets/{item["id"]}/resolve')):
            await self.release(gate)
        await self.page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        self.assertEqual(await self.page.evaluate("readSettings()"), current)
        await self.expect(self.page.locator("#stylePresetManager")).to_be_visible()

    async def test_preset_polish_old_batch_failure_does_not_unlock_new_profile(self):
        for model in ("anima", "krea2"):
            await self.app[STYLE_PRESETS_KEY].create({"name": "Batch " + model, "model_profile": model, "settings": {"model_profile": model, "pipeline_version": 5}})
        await self.open_presets()
        await self.page.locator("#manageStylePresets").click()
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        await self.page.locator("#stylePresetSelect").click()
        await self.page.get_by_role("button", name="选择当前结果", exact=True).click()
        old = self.hold("POST", "/api/style-presets/batch", error=True)
        await self.page.locator('[data-batch-action="favorite"]').click()
        await self.entered(old)
        await self.page.locator("#stylePresetManager .spm-heading .spm-icon-button").click()
        await self.expect(self.page.locator("#stylePresetManager")).to_be_hidden()
        await self.switch_profile("krea2")
        await self.page.locator("#manageStylePresets").click()
        await self.expect(self.page.locator(".spm-card")).to_have_count(1)
        await self.page.locator("#stylePresetSelect").click()
        await self.page.get_by_role("button", name="选择当前结果", exact=True).click()
        newer = self.hold("POST", "/api/style-presets/batch")
        await self.page.locator('[data-batch-action="favorite"]').click()
        await self.entered(newer)
        await self.release(old)
        await self.expect(self.page.locator('[data-batch-action="favorite"]')).to_be_disabled()
        await self.expect(self.page.locator(".spm-content > .spm-error")).to_be_hidden()
        await self.release(newer)
        await self.expect(self.page.locator('[data-batch-action="favorite"]')).to_be_enabled()
        self.assertTrue(self.app[STYLE_PRESETS_KEY].list("krea2")["items"][0]["favorite"])
