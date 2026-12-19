"""Keep the Chromium HTTP cache active across a packaged WebUI update."""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workbench_races import browser_socket  # noqa: E402
from test_static_update import WorkbenchAssets  # noqa: E402


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "requires Chromium")
class StaticCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_reload_executes_the_new_classic_script_and_module_in_the_same_window(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        assets = WorkbenchAssets(Path(tmp.name))
        requests = set()

        @web.middleware
        async def record_checks(request, handler):
            if "If-None-Match" in request.headers or "If-Modified-Since" in request.headers:
                requests.add(request.path)
            return await handler(request)

        async def observe(request, response):
            # Playwright route interception disables caching. Keep this page local via CSP.
            response.headers.add("Content-Security-Policy",
                                 "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                 "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:")

        assets.app.middlewares.insert(0, record_checks)
        assets.app.on_response_prepare.append(observe)
        server = TestServer(assets.app, socket_factory=browser_socket)
        self.addAsyncCleanup(server.close)
        await server.start_server()
        api = importlib.import_module("playwright.async_api")
        playwright = await api.async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(channel=os.environ.get("ANIMA_BROWSER_CHANNEL") or None)
        self.addAsyncCleanup(browser.close)
        page = await browser.new_page(reduced_motion="reduce")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        for label in ("old", "new"):
            paths = assets.install(label)
            if label == "old":
                await page.goto(str(server.make_url("/")))
            else:
                await page.reload()
            await page.locator("#workbenchSwitch:not([inert])").wait_for()
            await api.expect(page.locator("#appError")).to_be_hidden()
            versions = await page.evaluate("""() => [
                document.querySelector('meta[name=build]').content,
                window.classicBuild, window.moduleBuild,
                getComputedStyle(document.documentElement).getPropertyValue('--test-build').trim()
            ]""")
            self.assertEqual(versions, [label] * 4, requests)
            self.assertEqual(errors, [])
        self.assertFalse(paths.keys() - requests)
        self.assertEqual(assets.comfy.submissions, [])
