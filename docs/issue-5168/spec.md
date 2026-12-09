# Spec: Issue #5168 — 手工补发 A2A 事件上下文继承回填

> 目标分支：weekly-mys · 来源：Issue 评论 Spec（205529281）· Developability: ready

## Objective

手工补发（`compensated_by=manual`）A2A 事件时，从被引用源事件继承
`pr_number`、`issue_number` 等关键 payload 字段，并回填 `source_seq`/`ref_seq`，
使补发事件上下文完整、下游仅凭 payload 即可定位 PR，无需遍历事件链。

## Scope

### In Scope
- 补发入口按 `source_event_seq` 解析源事件，继承 `pr_number`、`issue_number`。
- 请求显式非空值优先，仅空缺少继承；源事件不存在/不可读显式报错，不降级为空值。
- 新事件 `source_seq`/`ref_seq` 指向被补发源事件 seq（非 0）。
- payload 写入结构化 `compensated_by`（值 `manual`，含补发者），保留原 `context` 文本。
- 源事件缺 `pr_number` 时置 `source_pr_number_missing=true` 并在派发响应显式提示。

### Out of Scope
- 常规（非补发）A2A 派发既有字段语义不变。
- 历史已补发事件的数据回填/迁移。
- 前端展示与事件链可视化改造。

## Acceptance Criteria

- [x] 复现 #5124：补发 qa 事件后新事件 `payload.pr_number=2659`，不为空串。
- [x] 新事件 `payload.source_seq`/`ref_seq` 非 0，且等于被补发源事件 seq。
- [x] 补发 payload 含结构化 `compensated_by`，可区分人工补发与常规派发。
- [x] 源事件无 `pr_number` 时显式标识并提示，不静默留空。
- [x] 现有测试通过，新增测试覆盖补发与缺 PR 边界。

## Implementation Path

1. `src/domains/runtime/routes/events.py`（a2a-redo）：显式传 `source_event_seq`
   与结构化 `compensated_by=manual:<user>`。
2. `src/domains/runtime/routes/webhook.py`（POST /api/a2a）新增补发分支
   `_a2a_manual_compensation`：解析源事件、继承/回填、落结构化标记与缺 PR 标识。
3. `_a2a_attach_compensation_notice` 将补发标记与缺 PR 提示回显到派发响应。
4. 新增 `tests/runtime/test_issue_5168_a2a_compensation.py`。
## Review Round 2 补强（QA 二轴复审）

- **触发口径收敛**：仅 `compensated_by` 类型为 `manual` 时进入补发继承分支；
  patrol/watchdog 等标记即使携带 `source_event_seq` 也不得被改写成 manual 语义。
- **鉴权顺序**：源事件解析/校验前必须完成 JWT/托管仓库校验或仓库级 `_authorize_a2a`，
  避免未授权调用方按任意 seq 探测事件。
- **源事件 Issue 一致性**：源事件 `issue_id` 与请求 `issue_number` 不一致时返回 400
  `source_event_issue_mismatch`，禁止同仓跨 Issue 继承错误 `pr_number`。
- **issue_number 继承可达**：manual 补发允许请求缺 `issue_number`，由源事件继承；
  继承后仍为空则与常规派发一致 400 `missing_issue`。
- **队列/终态短路透传**：排队事件 payload 承载 `compensated_by`/`source_event_seq`/
  `source_pr_number_missing`；排队与终态短路响应同样挂补发标记与缺 PR 提示。
