# Issue #7290 — 方案设计

## 决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 解析失败语义 | 阻断（fail-closed） | 事故根因即 fail-open 派发 |
| 基线闸适用面 | 仅 coding 建 PR 卡，且「已声明基线却解析失败」 | 不误伤 issue/qa/vod；未声明基线无快照交下游告警 |
| 互斥粒度 | 同 Issue + 同目标节点（coding） | 阻断同单双跑，不误伤 issue/qa/vod |
| 互斥实现 | 原子租约：`event_active_guard(repo_key, issue_id, agent_type)` 唯一键 | 唯一约束原子抢占，乱序/补派都看到在跑方；不靠状态+seq 先后来判定 |

## 实现
- `src/domains/runtime/pipeline/dispatch_closure.py`
  - 新增 `PHASE_BASE_SHA_CHECK` / `PHASE_ISSUE_LEASE` 与原因码常量（原因码单一来源）；
  - 新增 `evaluate_target_base_sha_gate`（coding 卡 unresolved 且无 sha、且错误码不是
    `target_branch_unresolved` → fail）与 `evaluate_issue_dispatch_lease`（命中在跑 →
    skip），复用三态 decision。
- `src/domains/runtime/pipeline/dispatch_identity.py`
  - 新增 `issue_dispatch_lease_key`，以 `repo_key + issue_number` 为租约键口径。
- `src/api/a2a_dispatch_guard.py`
  - 新增 `claim_issue_dispatch_lease`：以既有 `claim_stage_guard` 原子抢占 coding 阶段
    租约并把租约绑定到当前事件 seq；被其它在跑 seq 占用即返回其持有者。查询/抢占
    异常 fail-open。
- `src/api/a2a_dispatch.py`（`run_a2a_dispatch`）
  - 内联双闸抽为 `_enforce_dispatch_pre_gates`：`apply_a2a_sha_authority` 之后先过基线闸：
    命中 → `_fail_event` 落 failed（failure_info + 原因码），返回 `status=failed`，不建会话；
  - 再过 Issue 派发租约：命中 → `event_skipped` 留痕 + 事件置 skipped，返回
    `skipped=duplicate_dispatch_inflight`，指向在跑 seq。租约事件终态时由
    `update_event_status` 的守卫释放路径回收。
- `src/domains/runtime/handoff_guard.py`
  - `_scene_recommend_event` 复用 `_event_payload`（单一 payload 读路径）；
  - `check_task_handoff` 读取事件 payload，卡片 unresolved 且无 sha 时返回
    `reason=target_base_sha_unresolved`，不误判缺交接。

## 重派
基线重新解析成功 → 卡片带新 `target_base_sha`、unresolved 清除 → 基线闸放行；
若旧会话仍活跃，租约闸仍会拦截，保证单会话。

## 测试
`tests/runtime/test_issue_7290_dispatch_fail_closed.py` 覆盖阻断 / 互斥（含乱序补派）/
重派 / 真实 apply 集成路径；`tests/runtime/test_handoff_guard.py` 覆盖 handoff 拒绝分支。
派发测试脚手架 `_patch_dispatch` 收敛到 `tests/runtime/conftest.py` 的 `patch_dispatch`。