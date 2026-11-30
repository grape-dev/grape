# Plan: Issue #5168 实现方案

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 触发口径 | 仅 `compensated_by` 类型为 `manual` | patrol/watchdog 带 source_seq 也不得被改写为 manual（二轮 Standards#1） |
| 鉴权顺序 | 源事件解析前完成 JWT/托管或 `_authorize_a2a` | 防未授权调用方按任意 seq 探测事件（二轮 Standards#2） |
| 源事件 Issue 一致性 | 不一致 → 400 `source_event_issue_mismatch` | 禁止同仓跨 Issue 继承错误 pr_number（二轮 Spec#1） |
| issue_number | manual 允许缺省并由源事件继承，继承后仍空则 400 | 让继承分支真实可达（二轮 Spec#3） |
| source_seq 指向 | 被补发源事件 seq | 支持「补发事件 → 被补发事件」一跳追溯 |
| pr_number 填充优先级 | 请求非空优先，仅空缺继承 | 不破坏调用方显式传参语义 |
| 缺 PR 处理 | `source_pr_number_missing=true` + 响应提示 | 满足「不静默留空」 |
| 队列/终态 | payload 与短路响应透传补发字段 | 排队/终态早退也不丢补发语义（二轮 Spec#2） |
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
## 二轮复审落点

- `_a2a_compensation_intent`：仅按 `compensated_by` 类型判定补发，并解析源 seq（不读事件）。
- `_a2a_manual_compensation`：在鉴权后解析源事件；校验同仓 + 同 Issue；缺省继承 `issue_number`。
- `/api/a2a`：鉴权块前移到补发解析之前；补发后校验 `issue_number` 非空/合法。
- `_enqueue_a2a_queued`：新增 `compensation_info`，把补发结构化字段写入队列 payload。
- `_a2a_attach_compensation_notice`：同时支持 dict 与 JSONResponse，覆盖排队/终态短路响应。
