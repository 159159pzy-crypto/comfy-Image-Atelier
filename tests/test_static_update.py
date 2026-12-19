"""Workbench assets change independently of their packaged size and modification time."""
import gzip
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from anima_webui.server import create_app
from test_server import APP_DIR, FakeComfy, _write_fake_tools


class WorkbenchAssets:
    """Use the real entry points and the constant ZIP time from Build-Launcher.ps1."""

    def __init__(self, root: Path):
        self.root = root
        for folder in ("static", "templates"):
            shutil.copytree(APP_DIR / folder, root / folder)
        self.comfy = FakeComfy()
        self.app = create_app(app_dir=root, data_dir=root / "data", comfy=self.comfy,
                              anima_tools_dir=_write_fake_tools(root))

    def install(self, label):
        scripts = {
            "index.html": f'<meta name="build" content="{label}">',
            "app.js": f'globalThis.classicBuild = "{label}";',
            "modules/startup.mjs": f'globalThis.moduleBuild = "{label}";',
            "styles.css": f':root {{ --test-build: {label}; }}',
        }
        files = {}
        for name, marker in scripts.items():
            path = self.root / "static" / name
            data = (APP_DIR / "static" / name).read_bytes()
            if name == "index.html":
                data = data.replace(b"<head>", b"<head>" + marker.encode(), 1)
            else:
                data += b"\n" + marker.encode()
            path.write_bytes(data)
            os.utime(path, (946684800, 946684800))
            files["/" if name == "index.html" else f"/static/{name}"] = data
        return files


class StaticUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.assets = WorkbenchAssets(Path(tmp.name))
        self.client = TestClient(TestServer(self.assets.app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def test_same_size_and_packaged_timestamp_never_reuse_previous_bytes(self):
        old = self.assets.install("old")
        checks = {}
        for path, data in old.items():
            result = await self.client.get(path)
            self.assertEqual(result.status, 200)
            self.assertEqual(await result.read(), data)
            checks[path] = {"If-None-Match": result.headers["ETag"], "If-Modified-Since": result.headers["Last-Modified"]}

        for path, data in self.assets.install("new").items():
            self.assertEqual(len(old[path]), len(data))
            self.assertNotEqual(old[path], data)
            for condition in [checks[path], *({k: v} for k, v in checks[path].items())]:
                with self.subTest(path=path, condition=condition):
                    result = await self.client.get(path, headers=condition)
                    self.assertEqual(result.status, 200)
                    self.assertEqual(await result.read(), data)
                    self.assertEqual(result.headers["Cache-Control"], "no-cache, max-age=0, must-revalidate")
                    self.assertEqual(result.headers["X-Content-Type-Options"], "nosniff")
            head = await self.client.head(path, headers=checks[path])
            self.assertEqual(head.status, 200)
            self.assertEqual(head.content_length, len(data))
            self.assertEqual(await head.read(), b"")

    async def test_conditional_requests_keep_static_permissions_compression_and_ranges(self):
        path = "/static/modules/startup.mjs"
        old = self.assets.install("old")
        first = await self.client.get(path)
        self.assertEqual(await first.read(), old[path])
        stamp = first.headers["Last-Modified"]
        data = self.assets.install("new")[path]
        condition = {"If-Modified-Since": stamp}
        stale_range = await self.client.get(path, headers={"Range": "bytes=4-9", "If-Range": stamp})
        self.assertEqual(stale_range.status, 200)
        self.assertEqual(await stale_range.read(), data)
        partial = await self.client.get(path, headers={"Range": "bytes=4-9"})
        self.assertEqual(partial.status, 206)
        self.assertEqual(await partial.read(), data[4:10])
        precondition = await self.client.get(path, headers={**condition, "If-Match": '"another-file"'})
        self.assertEqual(precondition.status, 412)
        compressed = self.assets.root / "static/modules/startup.mjs.gz"
        compressed.write_bytes(gzip.compress(data))
        os.utime(compressed, (946684800, 946684800))
        zipped = await self.client.get(path, headers={**condition, "Accept-Encoding": "gzip"})
        self.assertEqual(zipped.status, 200)
        self.assertEqual(zipped.headers["Content-Encoding"], "gzip")
        self.assertEqual(zipped.headers["Vary"], "Accept-Encoding")
        self.assertEqual(await zipped.read(), data)
        self.assertEqual((await self.client.get(path, headers={**condition, "Host": "example.invalid"})).status, 403)
        self.assertEqual((await self.client.get("/static/modules/", headers=condition)).status, 403)
        self.assertEqual((await self.client.get("/static/unknown.js", headers=condition)).status, 404)
        self.assertEqual(self.assets.comfy.submissions, [])

    async def test_api_file_responses_keep_their_own_policy(self):
        items = (await (await self.client.get("/api/krea-motifs")).json())["items"]
        path = next(item["cover_url"] for item in items if item.get("cover_url"))
        first = await self.client.get(path)
        self.assertEqual(first.status, 200)
        self.assertEqual(first.headers["Cache-Control"], "no-store")
        self.assertTrue(await first.read())
        matching = await self.client.get(path, headers={"If-None-Match": first.headers["ETag"]})
        self.assertEqual(matching.status, 304)
        self.assertEqual(await matching.read(), b"")
