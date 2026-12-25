# Task: Issue #5428 — 任务拆解

| # | 任务 | 验证 | 状态 |
|---|------|------|------|
| 1 | 写失败测试 `tests/deploy/test_issue_5428_alerts_backlog.py`：GrapeTaskQueueBacklog expr=总积压口径（max by (source) 去重 + sum + 阈值 10）、description 总积压文案、注释含口径说明与 task_queue_backlog 边界、GrapeTaskStuck 去重、dashboard 两处排队查询口径 | pytest 当前红 | done |
| 2 | 修改 `deploy/alerts.yml`（Backlog expr/注释/description；Stuck expr 去重） | pytest 绿；yaml 可解析 | done |
| 3 | 修改 `deploy/grafana/dashboards/grape-task-pipeline.json`（当前排队 stat + 队列深度按来源面板） | pytest 绿；JSON 可解析 | done |
| 4 | promtool 校验（可用则跑；不可用记录降级） | promtool check rules | done（本机不可用，降级见 PR 说明） |
| 5 | 自审查（5 轴 + pre-pr 增量检查）→ 建 PR → Issue 评论 → A2A QA | 见 PR | done |
