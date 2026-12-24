"""Sandbox control-plane 跨域契约（本需求范围）。

Runtime 侧只依赖本模块：Provider 绑定/owner、Probe job 生命周期、Provider 配置读写。
Local adapter 在调用时懒加载 `src.domains.mgmt.public`（不在 import 期依赖，避免循环）。
全仓其余历史跨域 import 不在本次范围，见文档“待收敛债务”。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class SandboxProbeJob:
    job_id: str
    provider_id: str = ""
    template_ref: str = ""
    template_name: str = ""
    status: str = ""
    claimed_by: str = ""
    claim_credential_id: int = 0
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxProviderRef:
    provider_id: str
    runtime_credential_id: int = 0
    updated_by: str = ""


class SandboxControlPort(ABC):
    @abstractmethod
    def provider_ids_by_credential(self, credential_id: int) -> list[str]: ...

    @abstractmethod
    def probe_job_context(self, job_id: str) -> dict: ...

    @abstractmethod
    def probe_job_provider(self, job_id: str) -> dict: ...

    @abstractmethod
    def provider_owner_context(self, provider_id: str) -> dict: ...

    @abstractmethod
    def provider_owner_contexts(self, provider_ids) -> dict: ...

    @abstractmethod
    def provider_by_credential(self, credential_id: int) -> tuple: ...

    @abstractmethod
    def provider_endpoint(self, provider_id: str) -> str: ...

    @abstractmethod
    def update_provider(self, provider_id: str, endpoint: str, api_key_enc: str,
                        extra_config: str, updated_by: str) -> int: ...

    @abstractmethod
    def insert_provider(self, provider_id: str, platform: str, endpoint: str,
                        api_key_enc: str, extra_config: str, enabled: int,
                        max_sandboxes: int, updated_by: str,
                        runtime_credential_id: int) -> int: ...

    @abstractmethod
    def providers_by_credential(self, credential_id: int) -> list: ...

    @abstractmethod
    def provider_credential_id(self, provider_id: str) -> int: ...

    @abstractmethod
    def provider_credential_ids(self, provider_ids) -> dict: ...

    @abstractmethod
    def provider_uid(self, provider_id: str) -> str: ...

    @abstractmethod
    def provider_platform(self, provider_id: str) -> str: ...

    @abstractmethod
    def provider_owned_by(self, provider_id: str, credential_id: int) -> bool: ...

    @abstractmethod
    def provider_capacity_config(self, provider_id: str) -> dict: ...

    @abstractmethod
    def governance_by_credential(self, credential_id: int) -> str: ...

    @abstractmethod
    def claim(self, provider_ids, *, worker_name="", worker_version="",
              lease_seconds=None, platforms=None, credential_id=0,
              capabilities=None, limit=1) -> list: ...

    @abstractmethod
    def queued_job_types(self, provider_ids) -> list: ...

    @abstractmethod
    def acquire_claim_slot(self, credential_id: int, min_interval_sec: float = 2.0) -> dict: ...

    @abstractmethod
    def renew(self, job_id: str, *, worker_name: str, lease_seconds: int = 600,
              credential_id: int = 0) -> dict: ...

    @abstractmethod
    def report(self, job_id: str, *, worker_name: str, status: str, engines=None,
               error: str = "", result=None, credential_id: int = 0) -> dict: ...


class SandboxControlLocal(SandboxControlPort):
    @staticmethod
    def _mg():
        # 懒加载：contract 不参与 mgmt import 期的依赖图，避免循环。
        from src.domains.mgmt import public as mg
        return mg

    def provider_ids_by_credential(self, credential_id):
        return self._mg().sandbox_provider_ids_by_credential(int(credential_id))

    def probe_job_context(self, job_id):
        return self._mg().sandbox_probe_job_context(str(job_id))

    def probe_job_provider(self, job_id):
        return self._mg().sandbox_probe_job_provider(str(job_id))

    def provider_owner_context(self, provider_id):
        return self._mg().sandbox_provider_owner_context(str(provider_id))

    def provider_owner_contexts(self, provider_ids):
        return self._mg().sandbox_provider_owner_contexts(list(provider_ids or []))

    def provider_by_credential(self, credential_id):
        return self._mg().sandbox_provider_by_credential(int(credential_id))

    def provider_endpoint(self, provider_id):
        return self._mg().sandbox_provider_endpoint(str(provider_id))

    def update_provider(self, provider_id, endpoint, api_key_enc, extra_config, updated_by):
        return self._mg().update_sandbox_provider(
            str(provider_id), endpoint, api_key_enc, extra_config, updated_by)

    def insert_provider(self, provider_id, platform, endpoint, api_key_enc,
                        extra_config, enabled, max_sandboxes, updated_by,
                        runtime_credential_id):
        return self._mg().insert_sandbox_provider(
            str(provider_id), platform, endpoint, api_key_enc, extra_config, enabled,
            max_sandboxes, updated_by, int(runtime_credential_id))

    def providers_by_credential(self, credential_id):
        return self._mg().sandbox_providers_by_credential(int(credential_id))

    def provider_credential_id(self, provider_id):
        return self._mg().sandbox_provider_credential_id(str(provider_id))

    def provider_credential_ids(self, provider_ids):
        return self._mg().sandbox_provider_credential_ids(list(provider_ids or []))

    def provider_uid(self, provider_id):
        return self._mg().sandbox_provider_uid(str(provider_id))

    def provider_platform(self, provider_id):
        return self._mg().sandbox_provider_platform(str(provider_id))

    def provider_owned_by(self, provider_id, credential_id):
        return self._mg().sandbox_provider_owned_by(str(provider_id), int(credential_id))

    def provider_capacity_config(self, provider_id):
        return self._mg().sandbox_provider_capacity_config(str(provider_id))

    def governance_by_credential(self, credential_id):
        return self._mg().sandbox_provider_governance_by_credential(int(credential_id))

    def claim(self, provider_ids, *, worker_name="", worker_version="",
              lease_seconds=None, platforms=None, credential_id=0,
              capabilities=None, limit=1):
        return self._mg().claim_sandbox_probe_job(
            list(provider_ids or []), worker_name=worker_name,
            worker_version=worker_version, lease_seconds=lease_seconds,
            platforms=list(platforms or []), credential_id=int(credential_id),
            capabilities=capabilities, limit=limit)

    def queued_job_types(self, provider_ids):
        return self._mg().queued_sandbox_worker_job_types(list(provider_ids or []))

    def has_pending_jobs(self, provider_ids):
        return self._mg().has_pending_sandbox_worker_jobs(list(provider_ids or []))

    def acquire_claim_slot(self, credential_id, min_interval_sec=2.0):
        return self._mg().acquire_probe_claim_slot(int(credential_id), min_interval_sec)

    def renew(self, job_id, *, worker_name, lease_seconds=600, credential_id=0):
        return self._mg().renew_sandbox_probe_job(
            str(job_id), worker_name=worker_name, lease_seconds=lease_seconds,
            credential_id=int(credential_id))

    def report(self, job_id, *, worker_name, status, engines=None, error="",
               result=None, credential_id=0):
        return self._mg().report_sandbox_probe_job(
            str(job_id), worker_name=worker_name, status=status, engines=engines,
            error=error, result=result, credential_id=int(credential_id))


_PORT = None


def get_sandbox_control_port() -> SandboxControlPort:
    global _PORT
    if _PORT is None:
        _PORT = SandboxControlLocal()
    return _PORT


# Drop-in wrappers: runtime call sites keep their existing names/shapes.
def sandbox_provider_ids_by_credential(credential_id):
    return get_sandbox_control_port().provider_ids_by_credential(credential_id)


def sandbox_probe_job_context(job_id):
    return get_sandbox_control_port().probe_job_context(job_id)


def sandbox_probe_job_provider(job_id):
    return get_sandbox_control_port().probe_job_provider(job_id)


def sandbox_provider_owner_context(provider_id):
    return get_sandbox_control_port().provider_owner_context(provider_id)


def sandbox_provider_owner_contexts(provider_ids):
    return get_sandbox_control_port().provider_owner_contexts(provider_ids)


def sandbox_provider_by_credential(credential_id):
    return get_sandbox_control_port().provider_by_credential(credential_id)


def sandbox_provider_endpoint(provider_id):
    return get_sandbox_control_port().provider_endpoint(provider_id)


def update_sandbox_provider(provider_id, endpoint, api_key_enc, extra_config, updated_by):
    return get_sandbox_control_port().update_provider(
        provider_id, endpoint, api_key_enc, extra_config, updated_by)


def insert_sandbox_provider(provider_id, platform, endpoint, api_key_enc, extra_config,
                            enabled, max_sandboxes, updated_by, runtime_credential_id):
    return get_sandbox_control_port().insert_provider(
        provider_id, platform, endpoint, api_key_enc, extra_config, enabled,
        max_sandboxes, updated_by, runtime_credential_id)


def sandbox_providers_by_credential(credential_id):
    return get_sandbox_control_port().providers_by_credential(credential_id)


def sandbox_provider_credential_id(provider_id):
    return get_sandbox_control_port().provider_credential_id(provider_id)


def sandbox_provider_credential_ids(provider_ids):
    return get_sandbox_control_port().provider_credential_ids(provider_ids)


def sandbox_provider_uid(provider_id):
    return get_sandbox_control_port().provider_uid(provider_id)


def sandbox_provider_platform(provider_id):
    return get_sandbox_control_port().provider_platform(provider_id)


def sandbox_provider_owned_by(provider_id, credential_id):
    return get_sandbox_control_port().provider_owned_by(provider_id, credential_id)


def sandbox_provider_capacity_config(provider_id):
    return get_sandbox_control_port().provider_capacity_config(provider_id)


def sandbox_provider_governance_by_credential(credential_id):
    return get_sandbox_control_port().governance_by_credential(credential_id)


def claim_sandbox_probe_job(provider_ids, **kw):
    return get_sandbox_control_port().claim(provider_ids, **kw)


def queued_sandbox_worker_job_types(provider_ids):
    """Queued job types for the provider set (claim reason derivation)."""
    return get_sandbox_control_port().queued_job_types(provider_ids)


def has_pending_sandbox_worker_jobs(provider_ids) -> bool:
    """Whether any queued/running worker job exists for the provider set."""
    return get_sandbox_control_port().has_pending_jobs(provider_ids)


def acquire_probe_claim_slot(credential_id, min_interval_sec=2.0):
    return get_sandbox_control_port().acquire_claim_slot(credential_id, min_interval_sec)


def renew_sandbox_probe_job(job_id, **kw):
    return get_sandbox_control_port().renew(job_id, **kw)


def report_sandbox_probe_job(job_id, **kw):
    return get_sandbox_control_port().report(job_id, **kw)