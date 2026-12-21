# Issue #7290 — 任务拆解

- [x] `dispatch_closure`：新增基线快照闸 / Issue 租约闸三态与原因码（唯一来源）。
- [x] `dispatch_identity`：新增 `repo_key + issue_number` 派发租约键。
- [x] `a2a_dispatch_guard`：新增 `claim_issue_dispatch_lease`（`event_active_guard`
      唯一键原子租约，覆盖乱序/补派），`duplicate_dispatch_inflight` 原因码改为从
      `dispatch_closure` 单一来源引用。
- [x] `run_a2a_dispatch`：双闸抽为 `_enforce_dispatch_pre_gates`；基线闸 fail-closed
      （failed + failure_info + 原因码），租约闸 skipped（`duplicate_dispatch_inflight`
      + 指向在跑 seq），均在建会话前收口。
- [x] `handoff_guard`：新增 `target_base_sha_unresolved` 拒绝分支，`_event_payload`
      读路径收敛。
- [x] 测试：阻断 / 互斥（含乱序补派）/ 重派 / 真实 apply 集成路径 + handoff 分支；
      `_patch_dispatch` 抽到 `tests/runtime/conftest.py`。
- [x] 文档：明确闸门作用面、force/reissue 越过互斥口径、解析器异常 fail-open 取舍。