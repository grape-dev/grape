"""Admin 全局 Worker 路由：A8 拆分后的薄装配层 + 兼容 re-export。

路由实现按域拆到同目录子模块（A8 / 巨型模块治理）：
- ``sandbox_providers``：Provider 列表/创建/更新/observe/删除（通用 Provider 管理，
  非 global worker 专属）；
- ``global_workers_workers``：Worker 创建/改名/重发命令/启停/解绑/吊销；
- ``global_workers_templates``：模板列表/发布/禁用/删除/清理 + scan/scan-jobs；
- ``global_workers_probe``：probe job 生命周期/创建/查询（不执行 probe）；
- ``global_workers_jobs``：job 异步查询 / dead-letter 列表 / redrive；
- ``global_workers_support``：常量与跨子模块 helper。

本模块保持两件事不变：
1) ``router`` 语义不变：同一个 APIRouter 实例（tags=["admin-global-workers"]、
   无 prefix），``src/domains/mgmt/admin/routes.py`` 仍然只 include 这一个对象；
   子路由按原路径直接 include，不再叠加 prefix，HTTP 路径/operationId/鉴权依赖
   与拆分前一致。
2) 兼容 import 面：拆分前能从本模块 import 的符号（handler、Body 模型、常量、
   私有 helper）在这里全部 re-export；tests 与 ``src/api/server_tasks.py`` 的
   ``from ...global_workers_routes import X`` 不受影响。
"""
from __future__ import annotations

from fastapi import APIRouter

from src.domains.mgmt.admin import global_workers_jobs as _jobs
from src.domains.mgmt.admin import global_workers_probe as _probe
from src.domains.mgmt.admin import sandbox_providers as _providers
from src.domains.mgmt.admin import global_workers_templates as _templates
from src.domains.mgmt.admin import global_workers_workers as _workers

# ---- 兼容 re-export（保持拆分前的 import 面）-----------------------------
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


# 排序口径由 RUF022 约束（isort 式：常量 -> 类 -> 私有 helper -> 公开 handler），
# 组内按名字自然排序；增删符号时请保持整体有序，不要手工再分组。
__all__ = [
    # 常量
    "SCAN_JOB_TIMEOUT_SEC_DEFAULT",
    "SCAN_JOB_TIMEOUT_SEC_FLOOR",
    "WORKER_SCAN_TIMEOUT_SEC",
    "_GOVERNANCE",
    "_PROBE_EVENT_PURGE_LAST",
    "_PROBE_JOB_COLS",
    # bodies / responses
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
    # 私有 helper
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
    # 公开 handler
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
    # 路由对象
    "router",
]
