"""Task status vocabulary shared by kernel and the runtime domain.

The runtime domain owns the agent_tasks table, but kernel-level token
verification also needs to know which task states mean "finished". kernel must
not import domains (check-arch R1), so the vocabulary lives here and the
domain references it, not the other way round.
"""

# blocked（Issue #4412）：阻塞类错误（401/403/缺配置）的终态——与慢/排队区分，
# 修好凭据/权限/配置后由人工「重置并重试」，不属于可自动重试的瞬时失败。
TERMINAL_TASK_STATUSES = ("completed", "failed", "cancelled", "timeout_failed", "blocked")
ACTIVE_TASK_STATUSES = ("queued", "dispatched", "running", "pending_self_report")

# Issue #6475：派发期 engine_unavailable 失败快照被同一事件的兜底执行接管后，
# 该快照行不再代表业务结果，落非失败终态（cancelled）+ 独立错误码，避免
# completed_at==created_at 的 failed 快照与成功 event 并存污染可观测性。
SUPERSEDED_TASK_STATUS = "cancelled"
SUPERSEDED_ERROR_CODE = "DISPATCH_COMPENSATION_SUPERSEDED"
