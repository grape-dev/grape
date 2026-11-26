# Spec: Issue #3635 — 排队/认领判死治本

> 目标分支：`weekly-mys`

## Objective
消除排队/认领环节的误判死：900s 排队硬超时与 600s「认领后无会话」超时，判死前必须先核查
「同 `issue_session_id` 串行占槽」与「任务在池内是否真的可被认领」。

## Scope（In）
- `src/domains/runtime/engine/service.py`
  - `_check_stale_queued_tasks` 判死前核查同会话占槽，命中则跳过并记 `waiting_serialized_session`。
  - 保留 900s 硬窗口为最后安全网，`_fail_task_pool_unclaimed` 文案拆分
    all_busy / capability_mismatch / physically_unreachable / unclaimed。
  - 同会话查询条件与 `claim_by_tag` 的串行槽 SQL 单一来源。
- `src/domains/runtime/engine/scheduler.py`
  - 600s `PENDING_NO_SESSION_TIMEOUT` 判死前自动重派一次（限 1 次，审计留痕），
    重派仍无会话才终态。

## Out of Scope
- #3353 会话重建全链路、#1487/#1667 既有治标方案回改。
- 不改 claim 并发模型、引擎 max_concurrent/扩容策略。

## Acceptance Criteria
- [x] 同会话存在 running 长任务、兄弟 queued 等待 3600s → 不判死，result_text 含
      `waiting_serialized_session`
- [x] 同会话无兄弟且池内可达但无人认领 → 900s 判死，文案为「未被认领」
- [x] 认领后 600s 无会话 → 自动重派一次并留下 `redispatch_attempt=1` 审计
- [x] 同会话查询条件与 claim SQL 单一来源并有单测覆盖
- [x] 现有测试通过，新增测试覆盖以上边界