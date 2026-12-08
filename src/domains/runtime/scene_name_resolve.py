"""Single-point scene_name resolver for issue cards and the create chain (Issue #5455).

The ``issue`` table only persists ``scene_id`` (no ``scene_name`` column and no
data migration is allowed). Every read surface therefore has to derive the
display name from the scene registry at read time. This module is the one place
that derivation lives so the card list, card detail and create response cannot
drift apart.

Priority (earlier wins)
-----------------------
1. ``operator_name`` — the name explicitly supplied by the person opening the
   issue (``scene_name`` in the create body). Conflicting registry values must
   never override it.
2. the scene registry resolved from ``scene_id`` (+ ``repo_key``).
3. neither -> ``("", "none")``; callers must keep the field empty instead of
   falling back to a placeholder/pipelines.json default name.

``source`` is one of ``operator`` / ``registry`` / ``none``.
"""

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
    """Resolve ``(scene_name, source)`` for a task card.

    ``operator_name`` wins over the registry. A registry hit that is really the
    ``pipelines.json`` ``default`` fallback (``get_pipeline_config`` marks it with
    ``fallback``/``fallback_source``) is treated as a miss: per spec a missing
    registry row must stay empty rather than inherit an unrelated default name.
    """
    explicit = _clean(operator_name)
    if explicit:
        return explicit, SCENE_NAME_SOURCE_OPERATOR

    sid = _clean(scene_id)
    if not sid:
        return "", SCENE_NAME_SOURCE_NONE

    try:
        from src.api.pipeline_config import get_pipeline_config

        cfg = get_pipeline_config(sid, repo_key=repo_key)
    except Exception:  # noqa: BLE001 - display derivation must never break a card
        cfg = None

    if not cfg or cfg.get("fallback") or cfg.get("fallback_source"):
        return "", SCENE_NAME_SOURCE_NONE

    name = _clean(cfg.get("display_name") or cfg.get("name"))
    if not name:
        return "", SCENE_NAME_SOURCE_NONE
    return name, SCENE_NAME_SOURCE_REGISTRY
