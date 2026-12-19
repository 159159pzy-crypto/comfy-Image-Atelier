"""Native browser downloads from the real export routes and a loopback /view fixture."""
import asyncio
import hashlib
import importlib
import io
import json
import os
import re
import sys
import unittest
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image, PngImagePlugin

from anima_webui.comfy import ComfyClient
from anima_webui.artwork_originals import original_receipt
from anima_webui.server import ARTWORK_EXPORTS_KEY, HISTORY_KEY

sys.path.insert(0, str(Path(__file__).resolve().parent))
fixture = importlib.import_module("test_workbench_races")


@unittest.skipUnless(os.environ.get("ANIMA_BROWSER_TESTS") == "1", "opt in to Chromium acceptance")
class ArtworkExportBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        try:
            self.assertNotIn(("GET", "/api/exports"), self.requests, "a workbench requested the global task list")
            self.assertFalse(any(path.endswith(("/cancel", "/retry")) for _, path in self.requests))
        finally:
            await fixture.WorkbenchRaceTests.asyncTearDown(self)

    async def asyncSetUp(self):
        await fixture.WorkbenchRaceTests.asyncSetUp(self)
        self.history = self.app[HISTORY_KEY]
        self.images = {}
        self.reads = []
        self.transient = set()
        self.hold_name = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

        async def view(request):
            self.assertEqual(set(request.query), {"filename", "subfolder", "type"})
            name = request.query["filename"]
            self.reads.append(name)
            if name == self.hold_name:
                self.entered.set()
                await self.release.wait()
            if name in self.transient:
                return web.Response(status=503, text="private upstream diagnostic")
            return web.Response(body=self.images[name], content_type="image/png")

        upstream = web.Application()
        upstream.router.add_get("/view", view)
        server = TestServer(upstream)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.upstream = ComfyClient(str(server.make_url("")))
        self.addAsyncCleanup(self.upstream.close)
        self.addCleanup(self.release.set)
        self.comfy.stream_image = self.upstream.stream_image

        async def preview(record, **kwargs):
            return self.images[record["filename"]], "image/png"

        self.comfy.image_bytes = preview
        self.downloads = []
        self.page.on("download", lambda download: self.downloads.append(download))

    async def seed(self, count, *, favorite=True):
        await self.history.create_batch("export", count, {"model_profile": "anima"})
        self.names = {}
        for index in range(1, count + 1):
            file = io.BytesIO()
            metadata = PngImagePlugin.PngInfo()
            metadata.add_text("workflow", "private fixture")
            with Image.new("RGBA", (32, 48), (index, 120, 212, 160)) as im:
                im.save(file, format="PNG", pnginfo=metadata)
            name = f"作品-{index}.png"
            self.names[index] = name
            self.images[name] = file.getvalue()
            await self.history.add_image(
                batch_id="export", sequence=index, prompt_id=f"export-{index}", image={"filename": name},
                original=original_receipt({"filename": name}, self.comfy.environment_id,
                                          len(self.images[name]), hashlib.sha256(self.images[name]).hexdigest()),
                sample_seed=index, prompt_seed=index, positive_prompt="", negative_prompt="",
                settings={"workbench": "single" if index % 2 == 0 else "random", "model_profile": "anima"},
            )
        folder = (await self.history.create_artwork_folder("导出测试"))["folder"]["id"]
        if favorite:
            await self.history.update_artwork_memberships(list(self.names), [folder])
        await self.page.evaluate("async () => { await artworkLoadFolders(); await loadHistory(1); }")
        await self.expect(self.page.locator("#gallery .image-card")).to_have_count(min(24, count))
        return folder

    def card(self, image_id):
        return self.page.locator(f'#gallery [data-record-id="{image_id}"] .image-card-open')

    async def assert_no_task_ui(self, page):
        await self.expect(page.locator("#exportTasksToggle, #exportTasksPanel, #exportTaskTemplate, "
                                       "#exportTaskList, [data-export-action]")).to_have_count(0)
        await self.expect(page.get_by_role("button", name=re.compile("导出任务|取消打包|重试失败项|重新下载"))).to_have_count(0)

    async def create_batch(self, mode="original"):
        await self.page.locator("#artworkBatchExport").click()
        await self.expect(self.page.locator('#exportBatchDialog [value=original]')).to_be_checked()
        if mode != "original":
            await self.page.locator(f'#exportBatchDialog [value={mode}]').check()
        await self.page.locator("#exportBatchConfirm").click()
        await self.expect(self.page.locator("#exportBatchDialog")).to_be_hidden()

    def delivery_requests(self):
        return [path for method, path in self.requests
                if method == "GET" and path.startswith("/api/exports/") and path.endswith("/download")]

    async def settle_browser_timers(self, page):
        # Advance the browser's timers past several export poll intervals.
        await page.clock.fast_forward(6000)
        await page.evaluate("fetch('/api/launcher-health').then(r => r.json())")

    async def test_zip_freezes_cross_page_and_source_selection_with_one_partial_download(self):
        folder = await self.seed(26)
        await self.page.clock.install()
        await self.assert_no_task_ui(self.page)
        await self.page.locator("#artworkFoldersToggle").click()
        await self.page.locator(f'#artworkFolderStrip [data-folder-id="{folder}"]').click()
        await self.page.locator("#artworkSelect").click()
        await self.card(26).click()
        await self.page.locator("#nextPage").click()
        await self.card(1).click()
        await self.page.locator('[data-history-source="single"]').click()
        await self.card(24).click()
        self.hold_name = self.names[26]
        self.transient.add(self.names[1])
        async with self.page.expect_download() as completed:
            await self.create_batch()
            await asyncio.wait_for(self.entered.wait(), 10)
            await self.card(24).click()
            self.release.set()
        download = await completed.value
        self.assertTrue(download.suggested_filename.endswith(".zip"))
        with zipfile.ZipFile(await download.path()) as archive:
            self.assertEqual(set(archive.namelist()), {self.names[26], self.names[24], "失败清单.json"})
            for index in (26, 24):
                data = archive.read(self.names[index])
                self.assertEqual(hashlib.sha256(data).digest(), hashlib.sha256(self.images[self.names[index]]).digest())
            report = json.loads(archive.read("失败清单.json"))
            self.assertEqual([r["image_id"] for r in report], [1])
            self.assertEqual(report[0]["filename"], self.names[1])
            self.assertTrue(all(set(r) == {"image_id", "filename", "reason"} for r in report))
            self.assertNotIn("private", str(report))
        await self.expect(self.page.locator("#toast")).to_contain_text("失败")
        await self.expect(self.page.locator("#toast")).to_contain_text("503")
        self.assertEqual(await self.page.evaluate("[...artworkFavoritesState.selected.keys()].map(Number)"), [26, 1])
        await self.settle_browser_timers(self.page)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(len(self.delivery_requests()), 1)
        await self.assert_no_task_ui(self.page)

    async def test_all_failed_pack_has_feedback_and_no_attachment(self):
        await self.seed(2)
        await self.page.clock.install()
        self.transient.update(self.names.values())
        await self.page.locator("#artworkSelect").click()
        for image_id in (1, 2):
            await self.card(image_id).click()
        await self.create_batch("clean")
        await self.expect(self.page.locator("#toast")).to_contain_text("失败")
        await self.expect(self.page.locator("#toast")).to_contain_text("2")
        await self.expect(self.page.locator("#toast")).to_contain_text("503")
        await self.settle_browser_timers(self.page)
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.delivery_requests(), [])
        await self.assert_no_task_ui(self.page)
        await self.expect(self.page.locator("#exportBatchDialog")).to_be_hidden()

    async def test_detail_click_freezes_id_and_single_workbench_cleans_its_image(self):
        await self.seed(2)
        await self.page.clock.install()
        self.hold_name = self.names[1]
        await self.card(1).click()
        async with self.page.expect_download() as first:
            await self.page.locator("#detailDownload").click()
            await self.page.locator("#detailDownloadOriginal").click()
            await asyncio.wait_for(self.entered.wait(), 10)
            await self.expect(self.page.locator("#detailDownload")).to_have_attribute("aria-busy", "true")
            await self.expect(self.page.locator("#detailExportStatus")).to_be_hidden()
            await self.page.locator("#detailDownload").press("ArrowDown")
            await self.expect(self.page.locator("#detailDownloadMenu")).to_be_hidden()
            await self.page.locator("#closeDialog").click()
            await self.card(2).click()
            self.release.set()
        first = await first.value
        self.assertEqual(first.suggested_filename, self.names[1])
        self.assertEqual((await first.path()).read_bytes(), self.images[self.names[1]])
        await self.page.locator("#closeDialog").click()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.page.locator("#singlePreviewOpen").click()
        async with self.page.expect_download() as second:
            await self.page.locator("#detailDownload").click()
            await self.page.locator("#detailDownloadClean").click()
        second = await second.value
        self.assertEqual(second.suggested_filename, self.names[2])
        raw = (await second.path()).read_bytes()
        self.assertNotIn(b"private fixture", raw)
        with Image.open(io.BytesIO(raw)) as image:
            self.assertEqual(image.getpixel((0, 0)), (2, 120, 212, 160))
        await self.settle_browser_timers(self.page)
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(len(set(self.delivery_requests())), 2)

    async def test_page_refresh_and_other_tab_never_resume_or_download(self):
        await self.seed(1)
        self.hold_name = self.names[1]
        await self.card(1).click()
        await self.page.locator("#detailDownload").click()
        await self.page.locator("#detailDownloadOriginal").click()
        await asyncio.wait_for(self.entered.wait(), 10)
        service = self.app[ARTWORK_EXPORTS_KEY]
        job, = service.jobs.values()
        other = await self.context.new_page()
        self.addAsyncCleanup(other.close)
        passive_requests = []
        passive_downloads = []

        def observe_request(request):
            path = urlsplit(request.url).path
            if path.startswith("/api/exports"):
                passive_requests.append((request.method, path))

        other.on("request", observe_request)
        other.on("download", lambda download: passive_downloads.append(download))
        await other.clock.install()
        await other.goto(self.origin)
        await other.wait_for_function("initialized")
        # The old document can poll until the replacement document commits.
        reloaded = False

        def observe_navigation(frame):
            nonlocal reloaded
            if frame == self.page.main_frame:
                reloaded = True

        def observe_reload(request):
            if reloaded:
                observe_request(request)

        self.page.on("framenavigated", observe_navigation)
        self.page.on("request", observe_reload)
        await self.page.reload()
        await self.page.wait_for_function("initialized")
        self.release.set()
        await asyncio.wait_for(job.worker, 10)
        self.assertEqual(job.status, "ready")
        for page in (self.page, other):
            await page.bring_to_front()
            await page.locator("#singleWorkbenchTab").click()
            await self.assert_no_task_ui(page)
            await page.locator("#randomWorkbenchTab").click()
            await self.assert_no_task_ui(page)
            await self.settle_browser_timers(page)
        self.assertEqual(passive_requests, [])
        self.assertEqual(self.downloads + passive_downloads, [])
        self.assertEqual(self.delivery_requests(), [])

    async def test_single_failures_belong_to_the_initiating_artwork(self):
        await self.seed(2)
        self.transient.update(self.names.values())
        await self.card(1).click()
        await self.page.locator("#detailDownload").click()
        await self.page.locator("#detailDownloadOriginal").click()
        await self.expect(self.page.locator("#detailExportStatus")).to_contain_text("503")
        await self.page.locator("#closeDialog").click()
        self.hold_name = self.names[2]
        await self.card(2).click()
        await self.expect(self.page.locator("#detailExportStatus")).to_be_hidden()
        await self.page.locator("#detailDownload").click()
        await self.page.locator("#detailDownloadOriginal").click()
        await asyncio.wait_for(self.entered.wait(), 10)
        await self.page.locator("#closeDialog").click()
        await self.card(1).click()
        self.release.set()
        await self.expect(self.page.locator("#toast")).to_contain_text("#2")
        await self.expect(self.page.locator("#toast")).to_contain_text("503")
        self.assertEqual(self.downloads, [])
        await self.assert_no_task_ui(self.page)

    async def assert_download_icon(self):
        button = self.page.locator("#detailDownload")
        await self.expect(button).to_be_visible()
        await self.expect(button).to_have_accessible_name(re.compile("下载"))
        await self.expect(button).to_have_attribute("title", re.compile("下载"))
        await self.expect(button.locator("svg")).to_have_count(1)
        await self.expect(button.locator("svg")).to_have_attribute("aria-hidden", "true")
        await self.expect(button).to_have_attribute("aria-expanded", "false")
        metrics = await self.page.locator("#detailDialog").evaluate("""dialog => {
            function measure(id) {
                const button = dialog.querySelector(id), icon = button.querySelector('svg');
                const shape = icon.querySelector('path,polyline,line,polygon') || icon;
                const b = button.getBoundingClientRect(), i = icon.getBoundingClientRect();
                const bs = getComputedStyle(button), s = getComputedStyle(shape);
                return {button: [b.width, b.height], icon: [i.width, i.height],
                        stroke: s.stroke, width: s.strokeWidth, cap: s.strokeLinecap, join: s.strokeLinejoin,
                        color: bs.color, background: bs.backgroundColor, radius: bs.borderRadius, fill: s.fill,
                        offset: [i.x + i.width / 2 - b.x - b.width / 2,
                                 i.y + i.height / 2 - b.y - b.height / 2]};
            }
            return {download: measure('#detailDownload'), star: measure('#detailFavorite')};
        }""")
        button_style, star = metrics["download"], metrics["star"]
        for key in ("button", "icon", "width", "cap", "join", "radius", "background", "color", "stroke"):
            self.assertEqual(button_style[key], star[key], f"{key}: {metrics}")
        self.assertEqual(button_style["button"], [44, 44])
        self.assertEqual(button_style["icon"], [22, 22])
        self.assertEqual(button_style["stroke"], button_style["color"])
        self.assertEqual(button_style["cap"], "round")
        self.assertEqual(button_style["join"], "round")
        self.assertIn(button_style["fill"], ("none", "transparent", "rgba(0, 0, 0, 0)"))
        self.assertTrue(all(abs(n) < 1 for n in button_style["offset"]))
        self.assertEqual((await button.inner_text()).strip(), "")
        await button.focus()
        await self.page.keyboard.press("ArrowDown")
        await self.expect(self.page.locator("#detailDownloadOriginal")).to_be_focused()
        await self.expect(button).to_have_attribute("aria-expanded", "true")
        await self.page.keyboard.press("Tab")
        await self.expect(self.page.locator("#detailDownloadClean")).to_be_focused()
        await self.page.keyboard.press("Escape")
        await self.expect(button).to_be_focused()
        self.assertTrue(await button.evaluate("b => b.matches(':focus-visible') && getComputedStyle(b).outlineStyle !== 'none'"))
        await self.expect(self.page.locator("#detailDownloadMenu")).to_be_hidden()
        await self.expect(self.page.locator("#detailDialog")).to_be_visible()
        await self.page.keyboard.press("Enter")
        await self.expect(self.page.locator("#detailDownloadMenu")).to_be_visible()
        await self.page.keyboard.press("Escape")

    async def check_workbench_icons(self, *, mobile):
        await self.page.locator("#randomWorkbenchTab").click()
        if mobile:
            await self.page.locator('button[data-mobile-view="gallery"]').tap()
        await self.card(1).click()
        if not mobile:
            await self.expect(self.page.locator("#detailFavorite svg")).to_be_visible()
            directory = fixture.APP_DIR / "output" / "playwright"
            directory.mkdir(parents=True, exist_ok=True)
            await self.page.locator("#detailDownloadControl").locator("..").screenshot(
                path=directory / "artwork-export-detail-icons.png",
            )
        await self.assert_download_icon()
        if mobile:
            await self.page.locator("#detailDownload").tap()
            await self.expect(self.page.locator("#detailDownloadClean")).to_be_visible()
            await self.page.locator("#detailDownload").tap()
        await self.page.locator("#closeDialog").click()
        await self.page.locator("#singleWorkbenchTab").click()
        await self.assert_no_task_ui(self.page)
        await self.page.locator("#singlePreviewOpen").click()
        await self.assert_download_icon()
        await self.page.locator("#closeDialog").click()

    async def test_detail_icons_match_favorite_and_work_with_keyboard_on_desktop_and_mobile(self):
        await self.seed(2, favorite=False)
        await self.check_workbench_icons(mobile=False)
        mobile = await self.browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, reduced_motion="reduce",
        )
        self.addAsyncCleanup(mobile.close)
        desktop = self.page
        self.page = await mobile.new_page()
        self.page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        try:
            await self.page.goto(self.origin)
            await self.page.wait_for_function("initialized")
            self.assertTrue(await self.page.evaluate("matchMedia('(pointer: coarse)').matches"))
            await self.check_workbench_icons(mobile=True)
        finally:
            self.page = desktop
