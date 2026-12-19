"""Explicit user choices for integration fixtures whose subject is not first-use consent."""
from __future__ import annotations

import re

from aiohttp.test_utils import TestClient

from anima_webui.model_profiles import get_model_profile
from anima_webui.server import COMFY_KEY, HISTORY_KEY, MANAGER_KEY


class ConfirmingClient(TestClient):
    """Act like the user who accepts the first-use warning for a new creation.

    Send the unchanged body once more, only for this specific server challenge.
    Use the selected artwork version for history actions. Never confirm a resource change.
    """
    async def _request(self, method, path, **options):
        action = re.fullmatch(r"/api/history/(\d+)/regenerate", path)
        if action and method == "POST":
            data = options.get("json", {})
            if isinstance(data, dict) and "artwork" not in data:
                try:
                    record = await self.server.app[HISTORY_KEY].get_image_file(int(action[1]))
                except KeyError:
                    pass
                else:
                    options["json"] = {**data, "artwork": record["artwork_ref"]}
        response = await super()._request(method, path, **options)
        if (response.status != 409 or method != "POST" or "json" not in options
                or path not in {"/api/batches", "/api/launcher-test-generation"}
                or response.content_type != "application/json"):
            return response
        payload = await response.json()
        if payload.get("code") != "model_confirmation_required":
            return response
        assert payload.get("error") and re.fullmatch("[0-9a-f]{64}", payload["confirmation"])
        response.release()
        options["headers"] = {**options.get("headers", {}), "X-Atelier-Confirm-Model": payload["confirmation"]}
        return await super()._request(method, path, **options)


async def approved_fixture_models(app, *, fingerprints=None):
    """A returning user of the synthetic loader in count- and ordering-sensitive tests."""
    history = app[HISTORY_KEY]
    environment = app[COMFY_KEY].environment_id
    consent = app[MANAGER_KEY].requests.model_consent

    def seed():
        with history.connection as db:
            for profile in ("anima", "krea2", "moss_image"):
                name = get_model_profile(profile)["model_name"]
                selection = {"environment_id": environment, "unet_name": name,
                             "fingerprint": (fingerprints or {}).get(name, ""), "inspected_sha256": ""}
                db.execute("INSERT OR REPLACE INTO model_approvals VALUES(?,?,?)",
                           (environment, name, consent.approval_id(selection)))

    await history._call(seed)
