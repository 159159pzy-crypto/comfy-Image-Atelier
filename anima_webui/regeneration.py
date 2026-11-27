"""Shared prompt-source requirements for history inspection and execution."""
from __future__ import annotations

from typing import Any

from .krea_draw import EMPTY_POOL, eligible_records
from .workflow import WorkflowError, migrate_settings


def is_krea_random(settings: dict[str, Any]) -> bool:
    if settings.get("model_profile") not in ("anima", "krea2"):
        settings = migrate_settings(settings)
    return settings.get("model_profile") == "krea2" and settings.get("workbench", "random") == "random"


def uses_frozen_prompt(regeneration: dict[str, Any] | None) -> bool:
    return (regeneration or {}).get('mode') in {'replay', 'prompt_variant'}


def prompt_source_issues(settings: dict[str, Any], pools: Any,
                         regeneration: dict[str, Any] | None = None) -> list[dict[str, str]]:
    if (uses_frozen_prompt(regeneration) or settings.get('workbench') == 'single'
            or settings.get('model_profile') != 'krea2'):
        return []
    selection = settings.get('krea_prompt_pool') or {}
    if selection.get('enabled'):
        try:
            if pools is None:
                raise WorkflowError(EMPTY_POOL)
            eligible_records(pools, selection)
        except WorkflowError as error:
            return [{'type': 'prompt_pool', 'label': 'Krea 2 提示词池', 'name': str(error)}]
    return []
