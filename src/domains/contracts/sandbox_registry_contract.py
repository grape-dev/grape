from __future__ import annotations


def _mg():
    from src.domains.mgmt import public as mg

    return mg


def sandbox_template_ready(provider_id: str, engine_type: str = "",
                           template_id: str = "") -> tuple:
    return _mg().sandbox_template_ready(provider_id, engine_type, template_id)


def sandbox_template_unavailable(provider_id: str, template_id: str, error: str = "") -> int:
    return _mg().sandbox_template_unavailable(provider_id, template_id, error)


def sandbox_templates_for_backfill() -> list:
    return _mg().sandbox_templates_for_backfill()


def sandbox_provider_validation_states(provider_ids) -> dict:
    return _mg().sandbox_provider_validation_states(provider_ids)


def plugin_registry_readable() -> bool:
    return _mg().plugin_registry_readable()
