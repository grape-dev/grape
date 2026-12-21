# Plan: Issue #6749 — 无 PR 归一与 QA 结论查询补 issue 维度

## 1. PR 号归一（qa_verdict_dispatch_guard）

- `_normalize_pr` 改为复用 `src.kernel.pr_scope.normalize_pr_number`：去 `#` 后
  只保留数值；非数字、`"0"`、空值返回空串。
- 新增 `_payload_issue_number(payload)` 从 `issue_number` / `issue_id` 取单号。

## 2. 门禁早退（qa_verdict_dispatch_guard）

- `_evaluate_coding_dispatch_impl`：初始化结果含 `skipped` /
  `verdict_issue_number` / `verdict_created_at`；无 PR 时置 `skipped=no_pr`、
  `action=allow` 并 `log.info` 留痕。
- `latest_qa_verdict(repo_key, pr, issue_number=None)`：无 PR 直接返回 `{}` 并留痕；
  查询透传 issue 维度；返回体补 `issue_number` / `created_at`。
- infra_error 拒绝日志追加 `issue=#...` 与 `verdict_at=...`。

## 3. QA 事件查询（event_store）

- `find_latest_qa_event_by_pr(repo_key, pr, round_number=0, issue_number=None, limit=...)`：
  PR 号按同一归一，缺失即返回 `{}`；`issue_number` 非空时过滤 payload 不同单的
  事件（payload 无该字段时保留旧行为）。

## 4. A2A 入口（webhook）

- coding 无论 `pr_number` 是否缺失都进入守卫（由守卫归一），qa 保持「有 PR 才进」。
- `_a2a_qa_verdict_skip_response`：三类拒绝分支的 extra/detail 与
  `coding dispatch gated` 日志追加 `verdict_issue_number` / `verdict_created_at`。

## 5. 测试

- 新增 `tests/runtime/test_issue_6749_qa_verdict_no_pr.py`：归一四形态、查询
  无 PR 与 issue 过滤、门禁三形态放行、端到端「其它 issue 旧 infra 不拦」、
  真实 PR infra 仍阻断且回显 issue/时间。
- 回归同域：`test_issue_5034` / `6133` / `5270` / `6406` / `5132` / `6530` /
  `5202` / `5379` / `6540` / `5208`。
