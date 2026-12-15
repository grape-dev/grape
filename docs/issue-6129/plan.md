# Issue #6129 方案设计

## 改动点（`src/domains/runtime/engine/service.py`）

1. 新增 `_aggregate_event_payload(task)`：一次性读取当前任务事件 payload（异常/无行返回 `{}`）。
2. 新增 `_is_org_aggregate_attribution(transition, payload)`：判定是否归属组织聚合收口
   （节点 id/tag/skill 命中，或 payload 含 `aggregate_recheck`/`aggregate_round>0`）。
3. 新增 `_is_org_aggregate_recheck(payload)`：判定是否为确需 dispatch_id 的聚合重排。
4. `_finalize_org_aggregate_on_complete(task, transition=None)` 收口入口先做归属判定：
   - 非归属 → `{"action": "not_org_aggregate"}`，`log.debug`；
   - 归属但无聚合批次 → 同上（等价普通单本）；
   - 确属重排但 `_aggregate_dispatch_ref` 为空 → `log.error` +
     `{"action": "skipped", "reason": "aggregate_dispatch_ref_missing"}`；
   - 正常路径行为不变。
5. `_auto_advance_after_complete`：
   - 调用 finalize 时透传 `_transition`；
   - `not_org_aggregate` → 直接置 `pending_review`（保留普通单语义，不打聚合 WARNING）；
   - `skipped` 且 `aggregate_dispatch_ref_missing` → 返回 `pending_finalize`，保留 stage
     交由 sweeper/重排兜底，不降级为普通 `pending_review`；
   - `dispatch_not_terminal` 及既有分支保持不变。

## 兼容性

- `_finalize_org_aggregate_on_complete` 新增可选参数 `transition`，旧调用方无需改动。
- 未引入新模块，无模块级环；无数据库结构变更。

## 测试

`tests/runtime/test_issue_6129_org_aggregate_finalize_logging.py`：
普通单（无 WARNING）、无批次聚合节点、聚合缺失 dispatch（ERROR + 独立 reason）、
聚合正常收口、普通末节点经 `_auto_advance_after_complete` 仍 `pending_review`。