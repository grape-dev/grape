from __future__ import annotations

from typing import Any


def _rt():
    from src.domains.runtime import public as rt

    return rt


def sandbox_provider_capacity_snapshot(provider_ids=None) -> list[dict]:
    return _rt().sandbox_provider_capacity_snapshot(provider_ids)


def cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids=()) -> int:
    return _rt().cloud_sandboxes_capacity_count(provider_ids, exclude_task_ids)


def cloud_sandboxes_capacity_counts(provider_ids) -> dict:
    return _rt().cloud_sandboxes_capacity_counts(provider_ids)


def cloud_sandboxes_for_provider(provider_id: str, page: int = 1, page_size: int = 20,
                                 state: str = "", q: str = "") -> dict:
    return _rt().cloud_sandboxes_for_provider(
        provider_id, page=page, page_size=page_size, state=state, q=q)


def cloud_sandbox_kill_target(sandbox_id: str) -> dict[str, Any] | None:
    return _rt().cloud_sandbox_kill_target(sandbox_id)


def converge_admin_sandbox_kill(sandbox_id: str, *, actor: str = "",
                                reason: str = "admin_killed") -> dict[str, Any]:
    return _rt().converge_admin_sandbox_kill(sandbox_id, actor=actor, reason=reason)


def get_cloud_registry() -> dict:
    return _rt().get_cloud_registry()


def validate_sandbox_provider_extra_config(platform: str, extra) -> dict:
    return _rt().validate_sandbox_provider_extra_config(platform, extra)


def sandbox_platform_supports(platform: str, capability: str) -> bool:
    return _rt().sandbox_platform_supports(platform, capability)
