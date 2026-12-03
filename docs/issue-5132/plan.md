# Plan: Issue #5132 — QA 复审派发幂等门禁

## 方案

门禁插入 `/api/a2a` 派发入口（`src/domains/runtime/routes/webhook.py`）中
`agent_name == "qa"` 的 #5034 门禁块，位于 DispatchHandler / #1770 下游门禁之前，
因此不触碰 webhook 入口与 QA skill 文本。

### 组件

| 组件 | 文件 | 职责 |
|------|------|------|
| `evaluate_qa_review_dispatch` | `src/domains/runtime/engine/qa_review_dispatch_guard.py` | 判定 allow/dedupe/delay，force 旁路，异常 fail-open |
| `qa_review_gate_markers` | 同上 | 生成可查询 payload 标记 |
| `find_active_coding_event_by_pr` | `src/domains/runtime/event_store.py` | 同 (repo, PR) 活跃 coding 事件读取 |
| 跳过响应 | `src/domains/runtime/routes/webhook.py` | `qa_review_same_head_duplicate` / `qa_review_downstream_coding_active` |

### 状态源与幂等键

- 幂等键：`(repo, pr, head_sha)`。
- 状态源复用 events 表 a2a_event payload（`_review_head_sha`、`pr_number`），
  与 #5034 共用 `resolve_live_pr_head` / `_sha_aligned` / `find_latest_qa_event_by_pr`。
- 不新增表/迁移，避免与 #4909 / #5034 并存第二套判定。

### 判定顺序

1. `force=true` → allow（记录 force_bypass）。
2. 实时 PR head 读取失败 → fail-open allow + 告警。
3. 最新 QA 事件 completed 且 head 与当前 head 一致 → dedupe。
4. 同 PR 存在 running/queued coding 事件 → delay。
5. 其余（head 变更 / 无历史）→ allow。

### 作用域区分

本门禁防「同 head 重复复审」，#5119 防「同阶段跨通道重复派发」；可共享幂等记录，
不可互相替代。

## 测试

`tests/runtime/test_issue_5132_qa_review_dispatch_gate.py`：
同 head 跳过 / 下游运行中延迟 / head 变更放行 / force 放行 / 查询异常 fail-open /
自事件不误判 / 标记可查询。