# Issue #6129 需求文档：普通 Issue 末节点收口 WARNING 消除

## 背景

普通（非组织下派）Issue 在末节点收口时，`_auto_advance_after_complete` 无条件调用
`_finalize_org_aggregate_on_complete(task)`。该函数在 `_aggregate_dispatch_ref(task)`
返回空串时直接返回 `{"action": "skipped", "reason": "no_dispatch_ref"}`，调用侧对任何
`skipped` reason 一律 `log.warning`，导致普通单本收口恒打：

```
auto-advance: org aggregate finalize skipped issue=#N reason=no_dispatch_ref
```

24h 内约 373 条（4 台主控），掩盖了「真正聚合重排事件却丢失 dispatch_ref」的异常。

## 目标

1. 普通单本末节点收口不再出现上述 WARNING（1h 由约 69 条降至 0）。
2. 把「普通单本无组织批次」与「聚合重排本应有 dispatch_ref 却丢失」在**日志级别**与
   **reason 枚举**上彻底区分：
   - 普通单本/无聚合批次 → `action=not_org_aggregate`，仅 DEBUG 或静默；
   - 确属聚合重排却取不到 dispatch_id → `reason=aggregate_dispatch_ref_missing`，打 ERROR。
3. 语义不变：普通单末节点 stage 仍置 `pending_review`；`dispatch_not_terminal` 仍走重排。

## 判定规则

- **组织聚合归属**：节点 `id/tag/skill` 命中 `org_aggregate` / `org-aggregate-cli`，
  或事件 payload 含 `aggregate_recheck` / `aggregate_round>0`。
- **确需 dispatch_id 的聚合重排**：payload `aggregate_recheck` 为真 或 `aggregate_round>0`。
- 归属但不满足重排条件（如只有 org_aggregate 节点、无批次）→ 按普通单本收口处理。

## 验收

- 普通单收口无 WARNING；stage 仍 `pending_review`。
- `aggregate_recheck=true` 且无 `dispatch_id` 的事件打 ERROR，reason 可区分。
- `dispatch_not_terminal` 重排语义不变。
- 现有测试全绿。