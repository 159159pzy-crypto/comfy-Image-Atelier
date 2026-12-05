"""Shared prompt-source requirements for history inspection and execution."""
from __future__ import annotations

from typing import Any

from .model_profiles import MODEL_PROFILE_IDS
from .workflow import migrate_settings


def is_krea_random(settings: dict[str, Any]) -> bool:
    if settings.get("model_profile") not in MODEL_PROFILE_IDS:
        settings = migrate_settings({key: value for key, value in settings.items() if key != "krea_prompt_pool"})
    if settings.get("workbench", "random") != "random":
        return False
    return (settings.get("model_profile") == "krea2" or
            settings.get("model_profile") == "moss_image" and settings.get("prompt_source") == "krea_cards")


def retired_pool_in_history(settings: dict[str, Any], selection: Any) -> bool:
    """Frozen replay retains the old selection even when its execution settings are upgraded."""
    if not is_krea_random(settings) or settings.get("model_profile") == "moss_image":
        return False
    cast = settings.get("krea_cast")
    if isinstance(cast, dict) and cast.get("enabled"):
        return False
    pool = settings.get("krea_prompt_pool")
    if isinstance(pool, dict):
        return bool(pool.get("enabled"))
    return isinstance(selection, dict) and isinstance(selection.get("krea_prompt_pool"), list)
