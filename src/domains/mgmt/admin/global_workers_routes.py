from __future__ import annotations

from fastapi import APIRouter

from src.domains.mgmt.admin import global_workers_jobs as _jobs
from src.domains.mgmt.admin import global_workers_probe as _probe
from src.domains.mgmt.admin import sandbox_providers as _providers
from src.domains.mgmt.admin import global_workers_templates as _templates
from src.domains.mgmt.admin import global_workers_workers as _workers

from src.domains.mgmt.admin.global_workers_probe import (
    _PROBE_EVENT_PURGE_LAST,
    _PROBE_JOB_COLS,
    ProbeJobBody,
    ProbeResponse,
    _cleanup_stale_probe_sandboxes,
    _evict_probe_contexts,
    _expire_stale_probe_jobs,
    _insert_probe_job_if_absent,
    _maybe_purge_probe_events,
    _probe_job_payload,
    _probe_job_row,
    _provider_has_bound_worker,
    _recover_stale_probe_jobs,
    admin_create_probe_job,
    admin_get_probe_job,
    admin_list_probe_jobs,
)
from src.domains.mgmt.admin.sandbox_providers import (
    ProviderCreateBody,
    ProviderDeleteBody,
    ProviderUpdateBody,
    admin_create_provider,
    admin_delete_provider,
    admin_global_provider_observe,
    admin_list_sandbox_inventory,
    admin_provider_sandboxes,
    admin_update_provider,
)
from src.domains.mgmt.admin.global_workers_support import (
    _GOVERNANCE,
    SCAN_JOB_TIMEOUT_SEC_DEFAULT,
    SCAN_JOB_TIMEOUT_SEC_FLOOR,
    WORKER_SCAN_TIMEOUT_SEC,
    _provider_visible_in_admin,
    _admin_user,
    _command,
    _insert_ignore_verb,
    _probe_executor_fields,
    _probe_executor_mode,
    _require_global_provider,
    _require_worker_executor,
    _template_engine_names,
    _validate_governance,
)
from src.domains.mgmt.admin.global_workers_templates import (
    ScanJobResponse,
    TemplatePublishBody,
    _expire_stale_scan_jobs,
    _scan_job_row,
    _wait_scan_job,
    admin_cleanup_missing_templates,
    admin_create_scan_job,
    admin_delete_template,
    admin_disable_template,
    admin_get_scan_job,
    admin_list_templates,
    admin_publish_template,
    admin_scan_templates,
)
from src.domains.mgmt.admin.global_workers_jobs import (
    admin_get_worker_job,
    admin_list_dead_letter_jobs,
    admin_redrive_job,
)
from src.domains.mgmt.admin.global_workers_workers import (
    GlobalWorkerBody,
    ReissueBody,
    RevokeWorkerBody,
    WorkerUpdateBody,
    admin_create_global_worker,
    admin_disable_global_worker,
    admin_enable_global_worker,
    admin_reissue_global_worker,
    admin_reset_device_binding,
    admin_revoke_global_worker,
    admin_update_global_worker,
)

router = APIRouter(tags=["admin-global-workers"])
router.include_router(_providers.router)
router.include_router(_workers.router)
router.include_router(_templates.router)
router.include_router(_probe.router)
router.include_router(_jobs.router)


__all__ = [
    "SCAN_JOB_TIMEOUT_SEC_DEFAULT",
    "SCAN_JOB_TIMEOUT_SEC_FLOOR",
    "WORKER_SCAN_TIMEOUT_SEC",
    "_GOVERNANCE",
    "_PROBE_EVENT_PURGE_LAST",
    "_PROBE_JOB_COLS",
    "GlobalWorkerBody",
    "ProbeJobBody",
    "ProbeResponse",
    "ProviderCreateBody",
    "ProviderDeleteBody",
    "ProviderUpdateBody",
    "ReissueBody",
    "RevokeWorkerBody",
    "ScanJobResponse",
    "TemplatePublishBody",
    "WorkerUpdateBody",
    "_provider_visible_in_admin",
    "_admin_user",
    "_cleanup_stale_probe_sandboxes",
    "_command",
    "_evict_probe_contexts",
    "_expire_stale_probe_jobs",
    "_expire_stale_scan_jobs",
    "_insert_ignore_verb",
    "_insert_probe_job_if_absent",
    "_maybe_purge_probe_events",
    "_probe_executor_fields",
    "_probe_executor_mode",
    "_probe_job_payload",
    "_probe_job_row",
    "_provider_has_bound_worker",
    "_recover_stale_probe_jobs",
    "_require_global_provider",
    "_require_worker_executor",
    "_scan_job_row",
    "_wait_scan_job",
    "_template_engine_names",
    "_validate_governance",
    "admin_cleanup_missing_templates",
    "admin_create_global_worker",
    "admin_create_probe_job",
    "admin_create_provider",
    "admin_create_scan_job",
    "admin_delete_provider",
    "admin_delete_template",
    "admin_disable_global_worker",
    "admin_disable_template",
    "admin_enable_global_worker",
    "admin_get_probe_job",
    "admin_get_worker_job",
    "admin_get_scan_job",
    "admin_global_provider_observe",
    "admin_list_sandbox_inventory",
    "admin_list_dead_letter_jobs",
    "admin_list_probe_jobs",
    "admin_list_templates",
    "admin_provider_sandboxes",
    "admin_publish_template",
    "admin_redrive_job",
    "admin_reissue_global_worker",
    "admin_reset_device_binding",
    "admin_revoke_global_worker",
    "admin_scan_templates",
    "admin_update_global_worker",
    "admin_update_provider",
    "router",
]
