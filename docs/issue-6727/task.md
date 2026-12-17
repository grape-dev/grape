# Task — Issue #6727

1. runtime public 原语 `pr_lifecycle_rows_any`（events 只读扫描）。
2. `pr_family.py`：字段提取 → 状态机 → 归并 → 阻塞码 → patrol/recurrence。
3. `alerts.py`：`pr_family_alert_rows` 告警分类（纯函数）。
4. 路由 ×2。
5. 测试 + 回归 + 自审查 + PR（base=dev-liufei）。
