# Issue #5427 A 档方案：入站事件跨入口去重收敛

## 范围

本 PR 实现 Spec 的 A 档（去重收敛，0 DDL）。B 档（单仓令牌桶）与 C 档（超额延迟回放）
按 Spec 的「三个可独立上线的 PR」拆分为后续 PR；A 档是 B/C 的前置。

## 问题

同一 Issue 的建单同步补发与平台 webhook 回流可能以不同的 `event_type` 到达
（`issue_opened` / 空串）。近窗去重若按 `event_type` 判等，两条入口互不判定，
同一 Issue 会被派发两次。

## 设计

`src/domains/runtime/pipeline/event_pipeline.py`

- 通用近窗去重键为 `(repo_key, issue_id, agent_type)`，窗口固定 60s（Spec 固定值；
  仓库级 `dedup_window_seconds` 属后续配置化档位，本档不新增全局 env）。
- 窗口下界由 `db_now_str` 按存储层口径生成（MySQL `NOW()` / SQLite `datetime('now')`），
  与 `events.created_at` 同源，避免 Python 时钟与数据库时区错位造成窗口漂移。
- 豁免 `a2a_event` 与评论族（`issue_comment` / `note_hook_pr`）；非入站审计/系统留痕
  事件（`admin_action` / `assignee_changed` / `takeover` / `cross_scene_handoff` /
  `skill_resolve_failed` / `runtime_retry` / `runtime_stalled` / `runtime_blocked` /
  `runtime_disposal`）同样排除。两者入站不参与通用近窗，SELECT 也排除这些已落库行
  作为命中源，避免它们拦掉后续合法 `issue_opened` / `issue_updated`。
- `src/domains/runtime/event_store.py` 的 `find_recent_same_event` 对齐同键语义：
  去掉 `event_type` 等值条件，并排除豁免源行。
- `event_active_guard` 的 `(repo_key, issue_id, agent_type)` 原子抢占保留为共同的
  活跃守卫；本改动收敛其后的近窗兜底层。

## 上线前历史回放（Spec 验收）

统计口径：按 `seq` 升序回放历史事件；剔除豁免类型（`a2a_event` / 评论族 / 审计与系统
留痕事件）后，对非豁免入站事件分别计算：
- 旧规则：同 `(repo, issue, agent, event_type)` 60s 内已有事件则跳过；
- 新规则：同 `(repo, issue, agent)` 60s 内已有非豁免源事件则跳过。

数据源：`grape events list --owner grape-dev --repo grape --page 1..629 --page_size 100`
（采样时间 2026-12-22T14:51Z，覆盖 `seq 66867..302949`）。

| 指标 | 数量 |
|---|---:|
| 扫描事件总数 | 62,882 |
| 豁免入站（不参与通用近窗） | 53,797 |
| 通用入站事件 | 9,085 |
| 其中带 task_id 的通用入站 | 9,024 |
| 旧规则会跳过 | 21 |
| 新规则会跳过 | 32 |
| 新规则新增跳过（潜在误跳） | 11 |
| 其中带 task_id | 8（占带 task 通用入站 0.09%） |
| 其中 issue/PR 入站 | 9（带 task_id 6） |

新增跳过的全部 prev→cur 类型对：`issue_opened→issue_updated` 5、`tag_created→release_created` 2、
`pull_request_merged→pull_request_closed` 2、`pull_request_opened→pull_request_updated` 1、
`pull_request_closed→pull_request_merged` 1。
带 task_id 的 8 条中，`issue_opened→issue_updated` 5 条为建单 60s 内编辑回流，
其余为 `tag_created→release_created` 2 条与 `pull_request_opened→pull_request_updated` 1 条。
结论：60s 同键窗口新增拦截面为 11 条（带 task 8 条，占 0.09%）；A 档上线前误跳量已量化，
合入后按 Spec M1 复测 claim p95 / waiters 再评估 B/C 节奏。

## 测试

`tests/runtime/test_issue_5427_cross_entry_dedup.py`

- 两条同键入口：第二条返回 `duplicate_recent_window` 并复用首条 seq。
- 不同 `event_type`、同键（`issue_updated` → `issue_opened`）：仍判重。
- 超出窗口：合法重派放行。
- 已落库豁免源行（`a2a_event` / 评论族 / 审计与系统留痕）：不拦截普通入站。

`tests/runtime/test_dedup_window_time_basis.py`

- 时区口径（MySQL 墙钟 / SQLite UTC）与近窗边界；豁免类型行不作为命中源；
  源码护栏确认 cutoff 由 `db_now_str` 生成且不再按 `event_type` 判等。

## 后续

- B 档：单仓令牌桶，计数落库原子累加，豁免 `pull_request_merged` / `autopilot_event` / 人工触发。
- C 档：超额事件置 deferred，按 seq 升序回放，深度上限与排队可见。
