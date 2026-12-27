# Task: Issue #4890

- [x] T1 红测试：`tests/insight/test_issue_4890_ghost_firing_resolve.py`（5 用例）
- [x] T2 绿实现：`alerts.py` 默认维度助手 + `_repo_metrics_ok` + val=None 收口 + 静默收口
- [x] T3 存量迁移：db_setup `202612270001` 幂等 resolve alert:1009/1933/3350
- [x] T4 回归：tests/insight + migration_track_guard + make lint + check-arch
- [x] T5 自审查（5 轴 + pre-pr 增量检查）→ 建 PR → 评论 → A2A QA
