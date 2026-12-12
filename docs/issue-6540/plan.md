# Plan: Issue #6540 — QA 同 head 判重的整改豁免与 force 指引

## 方案

在既有 QA 复审同 head 判重（Issue #5132 / #5202）上叠加两轨：**自动豁免**与
**结构化 force 指引**，互为兜底，不改变四元组去重键与窗口机制。

### 组件

| 组件 | 文件 | 职责 |
|------|------|------|
| `detect_comment_only_rectification` | `src/api/a2a_dispatch_idempotency.py` | 识别「仅评论/登记类整改、未改代码」语义 |
| `_qa_review_same_head_force_guide` | `src/domains/runtime/routes/webhook.py` | 生成结构化 force 指引（字段名/示例/命令/原因/边界），展示层归属 webhook |
| `evaluate_qa_review_dispatch` | `src/domains/runtime/engine/qa_review_dispatch_guard.py` | 同 head 命中时判豁免放行并留痕 |
| `qa_review_gate_markers` | 同上 | 记录 `_qa_review_rectification_source` 审计标记 |
| 跳过响应 | `src/domains/runtime/routes/webhook.py` | `force` 对象 + 自动放行写法写进 hint |

### 判定顺序（同 head 已完成结论）

1. `force=true` → 既有 force 旁路放行。
2. 上下文显式「仅评论/登记类整改、未改代码」→ 放行，
   `reason=qa_review_comment_only_rectification`，记录整改来源。
3. 否 → 维持 `qa_review_same_head_duplicate`，响应附结构化 `force` 指引。

### 豁免判据

逐字段判定（`context`/`message`/`summary`/`description`/`rectification_kind`），
不跨字段拼接：

- 显式整改复合词（`评论类整改`、`仅评论整改`、`comment-only`、`registration-only`
  等）直接命中；
- 或裸限定词（`仅评论`、`评论类`、`仅登记`、`登记类` 等）与整改语义
  （`整改`/`rectification`）在**同一字段**同现；
- 或「未改代码」语义（含 `docs-only`）与后续语义（`复审`/`re-review`/`qa 审查`
  等）在**同一字段**同现。
- 业务名词（`号码登记`/`号段预留`/`号段登记`）与裸「复审」均不豁免，避免整体
  削弱幂等。

## 测试

`tests/runtime/test_issue_6540_qa_same_head_rectification.py`：
整改语境放行 / 普通复审仍拦截 / 无后续语义的「未改代码」不豁免 /
拒绝响应 `force` 结构 / 放行留痕。

## 风险

| 风险 | 处理 |
|------|------|
| 误放行真实重复审查 | 仅显式整改声明豁免；普通复审判据无整改标记即 dedupe |
| 下游 coding 占用被绕过 | 豁免后仍走下游 coding active 延迟判定 |