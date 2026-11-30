# Plan: Issue #5087

## 方案概述
不新增第二套派生规则，而是把「失败终态」持久化到权威行 `issue.status`，列表与详情继续
读同一行，天然同源（Spec 方案 A 的落地口径）。

## 实现路径
1. `src/domains/runtime/issues_center.py` 新增：
   - `_batch_issues_with_active_tasks`：与失败回写同口径，判断是否仍有
     `ACTIVE_TASK_STATUSES` 节点。
   - `_batch_latest_pipeline_event_status`：取各需求最新「流水线事件」status（排除
     `admin_action`/`assignee_changed` 审计事件与 `skipped`/`deduped` 留痕）。
   - `reconcile_failed_issue_statuses`：对 `active/processing` 且最新流水线事件为
     `failed`、无在跑节点的卡片幂等回填 `failed`（按主键分块，不扫全表）。
2. `src/domains/runtime/engine/cleanup.py` 的 `sweep_events_loop` 每轮调用上述回填，
   实现存量自愈与遗漏失败回写的兜底。

## 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 派生源 | 持久化 `issue.status` 为 failed | 列表 SQL `statuses=failed` 与详情同源，看板失败列可直接命中 |
| 多节点中途失败 | 仍有在跑节点则不置 failed | 与 #4238 既定口径一致，不提前显示失败 |
| 审计事件 | `admin_action` 等不参与「最新流水线事件」判定 | 避免重派审计记录掩盖真实失败终态 |
| 回填范围 | 仅 `active/processing` | 不覆盖 completed/cancelled/pending_review/awaiting_input |

## 影响面
- 新增两个批量查询（每轮 sweeper / 回填一次），有界分块，不改变请求路径。
- 重派成功仍由 `resume_issue_from_failed` 回到 processing；最新事件为 running 时回填不命中。
