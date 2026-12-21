# Plan: Issue #2075

## 1. 数据模型（独立终结表，新增 DDL 与迁移）

新增 `grape_t_folded_terminal`（runtime 域，主键
`(repo_key, carrier_pr, issue_number)`）：

- `repo_key` / `carrier_pr` / `issue_number`：定位折叠关系，兼作幂等键；
- `status`：`pending`（已登记待终结）/ `closing`（认领执行中）/ `notified`
  （本地已终结、评论已发，只剩 VCS 关闭）/ `closed`（终态）/ `failed`（可重试）；
- `source`：`merge_event` / `coding_report`，区分 merge 事件触发与 coding 回报兜底；
- `created_at` / `updated_at`：认领与陈旧 `closing` 重试依据。

与 Issue #6102 的 `grape_t_pr_issue_auto_close` 分表，原因见
`src/domains/runtime/pr_issue_auto_close.py` 模块注释：同一 `(repo, pr, issue)`
可能同时存在普通「合入后自动关闭」登记，共用一张表会让两种语义互覆 `reason`/`status`。

落库配套：

- DDL 定义在 `src/domains/runtime/schema_ddl.py`，`src/api/db_setup.py` 的
  `TABLE_REGISTRY` 注册并按启动迁移幂等建表（建表失败不盖章、下次启动重试）；
- `configs/table_ownership.json` 登记归属 `runtime`；
- `src/domains/` 已在 worker 包清单内，worker 侧兜底路径无需额外打包。

## 2. 终结链路（`src/domains/runtime/pr_issue_auto_close.py`）

1. `finalize_folded_on_merge(repo_key, carrier_pr)`：
   - 取 VCS client（不可用 → `skipped:no_client`）；
   - `get_pr` 确认 `merged=true`（未确认 → `skipped:not_merged`）；
   - `resolve_folded_issues` 反查；
   - 对每个候选 `finalize_folded_issue`。
2. `resolve_folded_issues`：
   - PR 侧 `folded-in:` 单行解析（遇换行终止，防跨行吞数字）；
   - Issue 侧本地 `task_description`（active/processing 且描述含 `folded-into`，SQL 内先过滤后 `ORDER BY issue_number LIMIT` 有界，Python 侧解析承载 PR）；
   - 仅返回本地存在且仍可变（active/processing）的 Issue。
3. `finalize_folded_issue`：
   - 已有 `closed` 终结行 → `noop:already_terminal`；
   - 干跑 `GRAPE_FOLD_TERMINAL_DRY_RUN=1` → 只记日志；
   - 非可变 Issue → `noop:not_mutable`，不落标记；
   - 认领为 `pending`/`closing` → 状态置 `completed` + `completed_reason=folded_merged`；
     未实际变更 → 补偿删除登记并返回 `noop:state_update_failed`；
   - `set_issue_stage(..., "done", "issue")`：推进方写 agent 名，不污染 `owner_agent`；
   - `[Issue Agent]` 一条终结评论 + 关闭 VCS Issue（均 fail-open）；
   - 登记置 `closed`；
   - 每次状态迁移经 `_audit_fold` 落 `folded_issue_finalize` 审计（`detail.outcome`
     取 `ok`/`failed`/`partial`），状态更新失败、评论失败、关闭失败均留痕。
4. `consume_coding_fold_report`：解析结构化字段或肯定式文本 → `get_pr` 复核 merged →
   复用 `finalize_folded_issue`；否定语义、未合入、Issue 不存在均不落标记并留痕。

## 3. 派发抑制

- `check_fold_terminal`：命中 status 属 `pending`/`closing`/`notified`/`closed`
  的终结行即返回标记，并 `record_skip(folded_terminal)`。
- `src/domains/runtime/routes/webhook.py` A2A 入口：在 #1770 门禁前短路，即使
  `force=true` 也拦截。
- `src/api/a2a_dispatch.py` `run_a2a_dispatch`：覆盖排队补发/重放；事件落 `skipped`。
- `src/domains/runtime/routes/events.py` redispatch：鉴权通过后、重派前返回 409。

## 4. 事件接线

- `src/domains/runtime/pipeline/event_pipeline.py`：`pull_request_merged` 分支先
  `finalize_folded_on_merge` 再 `close_pending_on_merge`，折叠行置 closed 后不会被
  关联 Issue 自动关闭重复处理。
- `src/domains/runtime/engine/service.py` `complete_task`：终态判定提到 `event_seq`
  分支之外，coding completed 后消费 5b.4 回报（无 event_seq 的任务同样生效）。

## 5. 测试

`tests/runtime/test_issue_2075_folded_terminal.py`：

- 单行 `folded-in` 解析不吞下一行数字；`folded-into` 解析；
- merge 终结 + 幂等重放（状态/评论/关闭均不重复）；
- Issue 侧仅本地 `folded-into` 的候选可被反查；
- 未合入 PR、普通 PR、pending_review 单均不改动；
- coding 回报否定语义不终结；结构化回报未合入只留痕；合入后终结；
- 终结后 `is_fold_terminal` / `check_fold_terminal` 命中。