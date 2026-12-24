from __future__ import annotations


def _rt():
    from src.domains.runtime import public as rt

    return rt


def evict_probe_job_context(job_id: str) -> None:
    _rt().evict_probe_job_context(job_id)


def engine_types() -> list[str]:
    return _rt().engine_types()


def has_engine_type(engine_type: str) -> bool:
    return _rt().has_engine_type(engine_type)


def engine_provider_template(runtime_id: int) -> tuple:
    return _rt().engine_provider_template(runtime_id)


def count_online_engines_by_credential() -> dict[int, int]:
    return _rt().count_online_engines_by_credential()


def admin_offline_provider_runtimes(provider_id: str, template_id: str, now_iso: str) -> int:
    return _rt().admin_offline_provider_runtimes(provider_id, template_id, now_iso)
