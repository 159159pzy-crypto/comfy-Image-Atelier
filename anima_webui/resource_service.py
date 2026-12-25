"""Inventory orchestration shared by HTTP diagnostics and queue admission."""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any

from .comfy import ComfyError, ResourceScanError, checked_index_digest
from .comfy_extension.atelier_resources.model_protocol import ModelAttempt
from .model_load import checked_attempt
from .workflow import WorkflowError, WorkflowTemplates
from .pipeline_v3 import refresh_submission_workflow, required_node_classes
from .workflow_requirements import bypass_legacy_image_debug, graph_issues, main_model_loader, submission_issues
from .model_profiles import MODEL_PROFILE_IDS
from .resource_resolution import build_resource_catalog, changed_frozen_resources, dispatch_files, resolve_resources
from .resource_usage import resource_environment
from .resource_classification import classify_resources


class DispatchInventory(dict[str, Any]):
    """A one-graph snapshot, with live schemas and only the requested loader choices."""


async def _verify_old_digests(client: Any, expected: list[dict], actual: list[dict]) -> list[dict]:
    """Request hashes only for files referenced by a SHA-only legacy confirmation."""
    def key(row):
        return row.get("kind"), str(row.get("name", "")).replace("\\", "/").casefold()

    needed = {key(row) for row in expected if str(row.get("fingerprint", "")).startswith("sha256:")}
    if not needed:
        return actual
    verified = []
    digest_for = getattr(client, "resource_file_sha256", None)
    for row in actual:
        fingerprint = row.get("fingerprint", "")
        if key(row) in needed and fingerprint.startswith("v2:") and row.get("status") != "invalid":
            digest = row.get("verified_sha256") or row.get("sha256")
            if not digest and digest_for:
                try:
                    digest = await digest_for(row["kind"], row["name"], fingerprint)
                except ComfyError:
                    digest = None
            if digest:
                row = {**row, "verified_sha256": digest.lower()}
        verified.append(row)
    return verified


async def compare_frozen_resources(client: Any, expected: dict, actual: dict) -> list[dict]:
    rows = await _verify_old_digests(client, expected.get("resources", []), actual.get("resources", []))
    return changed_frozen_resources(expected, {"resources": rows})


@dataclass
class _MetadataRequest:
    """Only the live HTTP request owns these counters. Never queue or resume a fetch."""
    kind: str
    environment_id: str
    request_id: str
    progress: dict = field(default_factory=lambda: {"status": "waiting"})
    cancel_done: asyncio.Event | None = None
    cancelling: bool = False
    submitting: bool = False

    def report(self, update: dict) -> None:
        if update["status"] == "submitting":
            if self.cancelling:
                raise ResourceScanError("fetch_cancelled", "已停止获取")
            self.submitting = True
        else:
            if update["status"] in ("started", "processing"):
                self.submitting = True
            self.progress = update


class ResourceService:
    def __init__(self, client: Any, usage_store: Any):
        self.client = client
        self.usage_store = usage_store
        self._scanning: set[str] = set()
        self._fetch: _MetadataRequest | None = None

    async def _check_scan_environment(self, expected: str) -> None:
        error = ResourceScanError("scan_environment_changed", "无法确认原生成环境，请重读资源清单")
        if not expected or resource_environment(self.client) != expected:
            raise error
        verify = getattr(self.client, "verify_environment", None)
        if verify:
            try:
                actual = await verify(expected)
            except ComfyError as exc:
                raise error from exc
            if actual != expected:
                raise error

    async def scan(self, kind: str, environment_id: str, lora_library: Any) -> dict[str, Any]:
        """Report success only after the plugin finishes and its index is readable."""
        if self._fetch:
            raise ResourceScanError("scan_busy", "正在获取模型资料，请稍后再扫描")
        if kind in self._scanning:
            raise ResourceScanError("scan_busy", "此分类已在扫描中，请稍后重试")
        scan = getattr(self.client, "scan_resources", None)
        if not scan:
            raise ResourceScanError("scan_unavailable", "当前环境不支持 LoRA Manager 本地扫描")
        self._scanning.add(kind)
        try:
            async with asyncio.timeout(300):
                await self._check_scan_environment(environment_id)
                await scan(kind)
                await self._check_scan_environment(environment_id)
                try:
                    if kind == "models":
                        inventory = await self.inventory(refresh=True)
                    else:
                        inventory = await lora_library.classifications(refresh=True)
                except ComfyError as exc:
                    raise ResourceScanError("scan_read_failed", f"扫描后读取清单失败：{exc}") from exc
                await self._check_scan_environment(environment_id)
                if inventory.get("environment_id") != environment_id:
                    raise ResourceScanError("scan_environment_changed", "资源清单所属环境已变化")
                if (inventory.get("manager_available") is False or inventory.get("classification_error")
                        or inventory.get("manager_warning") or inventory.get("manager_error")):
                    raise ResourceScanError("scan_read_failed", "扫描后无法读取插件索引，请重试")
                return inventory
        except TimeoutError as exc:
            raise ResourceScanError("scan_timeout", "等待扫描结果超时，插件可能仍在运行") from exc
        finally:
            self._scanning.discard(kind)

    async def metadata(self, action: str, kind: str, environment_id: str, request_id: str) -> dict:
        """The plugin broadcasts progress without task IDs, so serialize both kinds."""
        if action == "fetch":
            if self._scanning or self._fetch:
                raise ResourceScanError("scan_busy", "正在扫描或获取模型资料，请稍后重试")
            fetch = getattr(self.client, "fetch_manager_metadata", None)
            if not fetch:
                raise ResourceScanError("fetch_unavailable", "当前环境不支持 LoRA Manager 获取资料")
            current = self._fetch = _MetadataRequest(kind, environment_id, request_id)
            try:
                await self._check_scan_environment(environment_id)
                if current.cancelling:
                    raise ResourceScanError("fetch_cancelled", "已停止获取")
                result = await fetch(kind, current.report)
                current.submitting = False
                await self._check_scan_environment(environment_id)
                return result
            finally:
                # The plugin cancels by kind. Keep the slot until any cancel
                # already on the wire has returned, even if the fetch won.
                try:
                    if current.cancel_done:
                        await current.cancel_done.wait()
                finally:
                    self._fetch = None

        current = self._fetch
        if not current or (current.kind, current.environment_id, current.request_id) != (
                kind, environment_id, request_id):
            raise ResourceScanError("fetch_inactive", "本次获取尚未开始或已结束")
        if resource_environment(self.client) != environment_id:
            raise ResourceScanError("scan_environment_changed", "生成环境已变化，已停止获取")
        if action == "progress":
            return current.progress
        await self._check_scan_environment(environment_id)
        # A late cancel must never reach the next request using the same scanner.
        if self._fetch is not current:
            raise ResourceScanError("fetch_inactive", "本次获取已结束")
        if not current.cancelling:
            current.cancelling = True
            if current.submitting:
                current.cancel_done = asyncio.Event()
                try:
                    await self.client.cancel_manager_metadata(kind)
                finally:
                    current.cancel_done.set()
        return {"status": "cancelling"}

    async def verify_indexed_models(self, resolution: dict, inventory: dict) -> None:
        """An index label may disambiguate a file but never identify its bytes.

        Obtain the actual digest for just the selected index-only models
        before consent. Later selected lookups must have that same identity,
        even if the extension did not yet have this digest in its cache.
        """
        if resolution["issues"]:
            return
        indexed = {row["name"]: row for row in inventory["model_items"] if row.get("source") == "lora-manager"}
        for item in resolution["resources"]:
            if item["kind"] != "models" or item["name"] not in indexed:
                continue
            if not str(item.get("fingerprint", "")).startswith("v2:"):
                continue  # Native peers have no inspector. The separate new-work consent still applies.
            name = item["name"]
            try:
                item["verified_sha256"] = await checked_index_digest(
                    self.client, "models", name, item["fingerprint"],
                    str(indexed[name].get("sha256") or "").lower(), item.get("verified_sha256"))
            except ComfyError as error:
                resolution["issues"].append({"module": "base", "field": item["field"],
                                             "code": "unverified_index", "message": f"{name}：{error}"})

    async def for_dispatch(self, settings: dict, graph: dict, modules: list[str], *, lora_loader: str | None) -> dict:
        """Re-evaluate this graph against live node definitions and the files it can actually load."""
        initial = resource_environment(self.client)
        selection = dispatch_files(settings)
        inspect = getattr(self.client, "selected_inspection", None)
        scanned = await inspect(selection, modules=modules) if inspect else None
        if scanned is None:
            # An old inspect-v1 service can only report a complete snapshot.
            return await self.inventory(refresh=True, modules=modules)
        classes = {node["class_type"] for node in graph.values()}
        if settings["pipeline_version"] >= 3:
            classes.update(required_node_classes(settings))
        if lora_loader and settings.get("model_profile") != "moss_image":
            classes.add(lora_loader)
        inventory = await self.client.dispatch_inventory(classes, selection)
        inventory["resource_inspection"] = scanned
        inventory["environment_id"] = initial
        local = build_resource_catalog(inventory, usage_store=self.usage_store)
        # A manually assigned role is independent of the plugin. Query it
        # only when the file's own data and current user decisions fall short.
        unresolved = {row["name"].replace("\\", "/").casefold() for row in local
                      if row["kind"] == "models" and row["status"] == "unknown"}
        files = [row for row in scanned["items"] if row["kind"] == "models"
                 and row["name"].replace("\\", "/").casefold() in unresolved]
        metadata, roots = await self.client.selected_metadata("models", files)
        try:
            items = classify_resources(inventory["models"], metadata, roots)
        except (ValueError, WorkflowError) as error:
            raise ComfyError("无法确认当前主模型的插件分类") from error
        return DispatchInventory(await self._assemble(inventory, {"items": items, "source": "local-inspection"}, initial))

    async def inventory(self, *, refresh: bool = False, modules: list[str] | None = None) -> dict[str, Any]:
        initial = resource_environment(self.client)
        classification_error = None
        try:
            classified = await self.client.resource_classifications("models", refresh=refresh)
        except ComfyError as error:
            classified = {"items": [], "source": "unavailable", "manager_url": ""}
            classification_error = str(error)
        # A live classification refresh invalidates the client's cached
        # object_info. Read the loader choices and node schemas afterwards.
        inventory = copy.deepcopy(await self.client.resource_inventory())
        inspection = getattr(self.client, "resource_inspection", None)
        if inspection:
            try:
                inventory["resource_inspection"] = await inspection(refresh=refresh, **({"modules": modules} if modules else {}))
            except ComfyError as error:
                inventory["resource_inspection"] = {"supported": False, "version": 1, "items": [], "error": str(error)}
        return await self._assemble(inventory, classified, initial, classification_error)

    async def _assemble(self, inventory: dict, classified: dict, initial: str | None,
                        classification_error: str | None = None) -> dict:
        if classification_error is not None:
            inventory["classification_error"] = classification_error
        inventory["source"] = classified.get("source", "")
        inventory["manager_available"] = classified.get("manager_available", classification_error is None)
        inventory["manager_url"] = classified.get("manager_url", "")
        scanned = inventory.get("resource_inspection", {})
        environment_id = resource_environment(self.client)
        if initial and environment_id != initial:
            raise ComfyError("读取资源时生成环境已变化，请重新刷新")
        inventory["environment_id"] = environment_id
        if self.usage_store and scanned.get("items"):
            legacy = self.usage_store.legacy_entries
            if legacy and not self.usage_store.read_only_reason:
                rows = await _verify_old_digests(self.client, list(legacy.values()), scanned["items"])
                await self.usage_store.upgrade_fingerprints(rows, environment_id=environment_id)
        if classification_error and scanned.get("supported"):
            inventory["source"] = "local-inspection"
            inventory["manager_warning"] = inventory.pop("classification_error")
        inventory["resource_catalog"] = build_resource_catalog(inventory, classified["items"], self.usage_store)
        inventory["capabilities"] = inventory.get("resource_inspection", {}).get("capabilities", {})
        lora_files = inventory.get("resource_inspection", {}).get("lora_files")
        if isinstance(lora_files, list):
            inventory["lora_files"] = copy.deepcopy(lora_files)
        # Compatibility is an architectural fact, independent of which model
        # happens to be the recommended download in a profile.
        catalog = inventory["resource_catalog"]
        indexed = {row["name"].replace("\\", "/").casefold(): row for row in classified["items"]}
        model_items = []
        for resource in catalog:
            if resource["kind"] != "models":
                continue
            name = resource["name"]
            metadata = indexed.get(name.replace("\\", "/").casefold(), {})
            profile = next((p for p in MODEL_PROFILE_IDS if p + ".model" in resource["roles"]), None)
            uses_index = resource["source"] in {"lora-manager", "inventory"} and bool(metadata)
            model_item = {**metadata, **resource, "filename": metadata.get("filename", name), "model_profile": profile,
                          "classification_source": resource["source"], "classification_status": resource["status"]}
            if uses_index:
                model_item.update({key: metadata[key] for key in ("classification_source", "classification_status") if key in metadata})
            if resource["source"] == "manual":
                model_item["classification_reason"] = "已手动指定用途" if resource["roles"] else "已手动排除全部用途"
            model_items.append(model_item)
        inventory["model_items"] = model_items
        inventory["profile_models"] = {
            profile: [item["name"] for item in catalog if f"{profile}.model" in item.get("roles", [])]
            for profile in MODEL_PROFILE_IDS
        }
        # Extended clients use the identified roles rather than the historic
        # filename heuristic. Keep compact legacy inventories usable in embeds.
        if getattr(self.client, "resource_inspection", None):
            inventory["seedvr2_models"] = [item["name"] for item in catalog if "seedvr2.model" in item.get("roles", [])]
            inventory["seedvr2_vaes"] = [item["name"] for item in catalog if "seedvr2.vae" in item.get("roles", [])]
        return inventory

    async def verify_workflow(self, templates: WorkflowTemplates, resolution: dict, inventory: dict, *,
                              submission: dict | None = None, model_load: ModelAttempt | None = None) -> None:
        """Use one verifier before admission and again on the final submission."""
        settings, issues = resolution["effective_settings"], resolution["issues"]
        try:
            graph = submission["prompt"] if submission is not None else templates.preview_graph(
                settings, spectrum_inputs=resolution.get("spectrum_inputs"), model_load=model_load,
            )
            if model_load is not None:
                negotiate = getattr(self.client, "model_load_capability", None)
                if not negotiate or not (await negotiate()).get("supported"):
                    raise WorkflowError("当前 ComfyUI 缺少主模型核验能力")
                if checked_attempt(graph, main_model_loader(graph))[1] != model_load:
                    raise WorkflowError("实际工作流缺少与本次尝试匹配的主模型核验")
            read_schemas = getattr(self.client, "workflow_schemas", None)
            if read_schemas and not isinstance(inventory, DispatchInventory):
                schemas = await read_schemas({node["class_type"] for node in graph.values()})
                inventory = {**inventory, "workflow_schemas": schemas}
            requirements = (submission_issues(submission, settings, inventory) if submission is not None
                            else graph_issues(graph, settings, inventory))
            if (settings.get("pipeline_version") == 2 and requirements
                    and all(row["code"] == "missing_node" and row["field"] == "nodes.VRAM_Debug" for row in requirements)
                    and bypass_legacy_image_debug(graph, templates.api)):
                if submission is not None:
                    refresh_submission_workflow(submission, templates.ui)
                    requirements = submission_issues(submission, settings, inventory)
                else:
                    requirements = graph_issues(graph, settings, inventory)
            for item in requirements:
                if not any(row["field"] == item["field"] and row["code"] == item["code"] for row in issues):
                    issues.append(item)
        except (WorkflowError, ComfyError) as error:
            if not any(str(error) in item["message"] for item in issues):
                issues.append({"module": "base", "field": "workflow", "code": "invalid_workflow", "message": str(error)})
        resolution["ready"] = not issues

    @staticmethod
    def resolve(settings: dict[str, Any], inventory: dict[str, Any], *, frozen_spectrum: dict | None = None,
                default_fields: frozenset[str] = frozenset()) -> dict[str, Any]:
        return resolve_resources(settings, inventory, frozen_spectrum=frozen_spectrum, default_fields=default_fields)
