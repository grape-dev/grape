# Issue #4965 — 任务拆解

1. [x] 抽出 `_self_loop_block_info` / `_self_loop_event_meta`，与既有重派拦截判定同源。
2. [x] 重派拦截点新增 `clear_self_loop + reason` 受控分支：仓库管理方校验、原因必填、清除 + 审计。
3. [x] 未携带清除意图仍原样 409，错误体新增 `self_service` 自助入口标识。
4. [x] 受控清除请求跳过 30s 回放缓存，保证清除分支可执行。
5. [x] `outbound_ledger.forget_outbound` + mgmt `delete_outbound_ledger_by_cid` 清除台账命中。
6. [x] 事件详情返回 `self_loop_blocked` / `self_service`，供前端按权限渲染入口。
7. [x] 前端入口按钮、二次确认弹窗、风险提示、原因必填、失败入口直达。
8. [x] zh/en 文案补齐。
9. [x] 新增回归测试 `tests/runtime/test_issue_4965_self_loop_clear_redispatch.py`（6 用例）。