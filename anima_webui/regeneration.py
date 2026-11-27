"""Shared prompt-source requirements for history inspection and execution."""
from __future__ import annotations

from typing import Any

from .krea_draw import EMPTY_POOL, EXCLUDED_POOL, eligible_records


def uses_frozen_prompt(regeneration: dict[str, Any] | None) -> bool:
    return (regeneration or {}).get('mode') in {'replay', 'prompt_variant'}


def prompt_source_issues(settings: dict[str, Any], pools: Any,
                         regeneration: dict[str, Any] | None = None) -> list[dict[str, str]]:
    if (uses_frozen_prompt(regeneration) or settings.get('workbench') == 'single'
            or settings.get('model_profile') != 'krea2'):
        return []
    selection = settings.get('krea_prompt_pool') or {}
    if selection.get('enabled') and (pools is None or not eligible_records(pools, selection)):
        return [{'type': 'prompt_pool', 'label': 'Krea 2 提示词池',
                 'name': EXCLUDED_POOL if selection.get('excluded_ids') else EMPTY_POOL}]
    return []
