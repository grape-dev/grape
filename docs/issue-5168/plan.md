# Plan: Issue #5168 实现方案

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 触发口径 | `compensated_by` 类型为 `manual`，或显式 `source_event_seq` + 补发标记 | 与常规 `source_event_seq` 审计语义隔离，Out of Scope 不被改写 |
| source_seq 指向 | 被补发源事件 seq | 支持「补发事件 → 被补发事件」一跳追溯 |
| pr_number 填充优先级 | 请求非空优先，仅空缺继承 | 不破坏调用方显式传参语义 |
| 缺 PR 处理 | `source_pr_number_missing=true` + 响应提示 | 满足「不静默留空」 |
| 源事件不可用 | 400/503 显式报错 | 不降级为空上下文 |

## 修改点

1. `src/domains/runtime/routes/events.py`
   - a2a-redo payload 增加 `source_event_seq=源事件 seq`、`compensated_by=manual:<user>`。
2. `src/domains/runtime/routes/webhook.py`
   - 新增 `_a2a_manual_compensation`：按 seq 经 `event_routing_payload` 读源事件，
     校验存在/可读/同仓；继承 `issue_number`/`pr_number`；写
     `compensated_by`/`source_event_seq`/`source_seq`/`ref_seq`/`source_pr_number_missing`。
   - `_a2a_attach_compensation_notice`：派发响应回显补发标记与缺 PR 提示。
   - `_a2a_ref_seq` 在补发分支指向源事件 seq。
3. 测试：`tests/runtime/test_issue_5168_a2a_compensation.py`。

## 风险与回归

- 常规派发：无 manual 标记且无补发标记时不进入分支，字段语义不变（有回归用例）。
- 源事件读取跨域口失败 → 503 显式失败，不静默。
- 既有关联测试：a2a_redo / 1962 时间窗 / 5148 / 544 L2 / 4345 / 4091 全绿。