import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from anima_webui.draw_state import DrawStateStore


class DrawStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "draw.json"

    async def test_merge_is_serialized_bounded_and_survives_restart(self):
        store = DrawStateStore(self.path)
        await asyncio.gather(store.merge({"scope|a": ["one"]}), store.merge({"scope|a": ["two"]}))
        self.assertEqual(DrawStateStore(self.path).snapshot(), {"scope|a": ["one", "two"]})
        await store.merge({str(n): [str(i) for i in range(501)] for n in range(512)})
        data = DrawStateStore(self.path).snapshot()
        self.assertEqual(len(data), 512)
        self.assertNotIn("scope|a", data)
        self.assertEqual(data["1"], [str(i) for i in range(1, 501)])

    async def test_read_and_atomic_write_failures_only_disable_persistence(self):
        self.path.write_text("{", encoding="utf-8")
        with self.assertLogs("anima_webui.draw_state", level="WARNING"):
            store = DrawStateStore(self.path)
        self.assertEqual(store.snapshot(), {})
        await store.merge({"a": ["1"]})
        with patch("anima_webui.draw_state.os.replace", side_effect=PermissionError), self.assertLogs(
                "anima_webui.draw_state", level="WARNING"):
            await store.merge({"a": ["2"]})
        self.assertEqual(store.snapshot()["a"], ["1", "2"])
        self.assertEqual(json.loads(self.path.read_text())["pools"]["a"]["recent"], ["1"])
        self.assertFalse(list(self.path.parent.glob("*.tmp")))
