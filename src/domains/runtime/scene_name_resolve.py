
from __future__ import annotations

__all__ = ["resolve_scene_name", "SCENE_NAME_SOURCE_OPERATOR",
           "SCENE_NAME_SOURCE_REGISTRY", "SCENE_NAME_SOURCE_NONE"]

SCENE_NAME_SOURCE_OPERATOR = "operator"
SCENE_NAME_SOURCE_REGISTRY = "registry"
SCENE_NAME_SOURCE_NONE = "none"


def _clean(value) -> str:
    return str(value or "").strip()


def resolve_scene_name(scene_id: str = "", repo_key: str = "",
                       operator_name: str = "") -> tuple[str, str]:
    explicit = _clean(operator_name)
    if explicit:
        return explicit, SCENE_NAME_SOURCE_OPERATOR

    sid = _clean(scene_id)
    if not sid:
        return "", SCENE_NAME_SOURCE_NONE

    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config

        cfg = get_pipeline_config(sid, repo_key=repo_key)
    except Exception:  # noqa: BLE001 - display derivation must never break a card
        cfg = None

    if not cfg or cfg.get("fallback") or cfg.get("fallback_source"):
        return "", SCENE_NAME_SOURCE_NONE

    name = _clean(cfg.get("display_name") or cfg.get("name"))
    if not name:
        return "", SCENE_NAME_SOURCE_NONE
    return name, SCENE_NAME_SOURCE_REGISTRY
