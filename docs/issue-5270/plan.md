# Plan: Issue #5270 — qa_verdict 纯工序放行 + 结构化拒绝 + force 审计

## 方案

在既有 #5034 门禁（`src/domains/runtime/engine/qa_verdict_dispatch_guard.py`）内
增加工序意图判定，并扩展 `/api/a2a` 的拒绝响应与 force 审计；不改动门禁读取链路与
其余 fail-open 分支。

### 组件

| 组件 | 文件 | 职责 |
|---|---|---|
| `detect_procedure_intent` | `qa_verdict_dispatch_guard.py` | 识别纯工序意图（显式字段优先，文本双语义兜底） |
| `evaluate_coding_dispatch(..., dispatch_payload)` | 同上 | pass + head 一致时，工序放行、其余仍 block |
| `_a2a_qa_verdict_skip_response` | `src/domains/runtime/routes/webhook.py` | 结构化拒绝字段 + force 说明 |
| force 审计 | 同上（coding gate 分支） | `a2a_qa_verdict_force_bypass` 留痕 |
| runbook | `docs/openapi/12-a2a.md` | 触发条件 / 误报 / force 边界 |

### 判定顺序（新增部分）

1. verdict=pass 且 head 一致。
2. `detect_procedure_intent(payload)` 非空 → `allow`，`reason=qa_verdict_procedure_dispatch`。
3. 否则维持 `block`，`reason=qa_verdict_head_aligned`。

### 工序意图判据

1. 显式：`payload.task_kind/task_type/intent/dispatch_intent` ∈ 工序值集合；
   `no_code_change=true`；`code_changes=false`。
2. 文本：`context/message/summary/description` 同时命中「无代码改动」正则与
   rebase/squash/基线同步等工序正则。

### force 审计

`/api/a2a` 中 coding 门禁在 force 路径也会评估（原先即执行、只是不消费 block）。
当 force=true 且 gate 判定为 block/dedupe 时，写 `a2a_qa_verdict_force_bypass`，
detail 只放标识（repo/agent/issue/pr/verdict/head），不放 payload 正文。

> 注意：`a2a_qa_verdict_force_bypass` 必须登记进 `src/domains/mgmt/auth/audit.py`
> 的 `EVENT_TYPES`，否则 `log_audit` 走 Unknown 分支静默丢弃。

## 测试

`tests/runtime/test_issue_5270_qa_verdict_procedure_dispatch.py`：

- 纯工序（文本命中）放行、显式 `task_kind=procedure` 放行；
- 真实代码修复（仅含 rebase / 改了代码）仍被拒绝；
- 拒绝响应含 `verdict_head` / `pr_live_head` / `aligned` / `criterion` / `force`；
- `force=true` 放行并产生专属审计；
- 审计事件类型已在 `EVENT_TYPES` 白名单。