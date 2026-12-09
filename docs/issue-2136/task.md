# Task: Issue #2136

- [x] T1 baseline 一致性量化：`workspace_baseline_state`
- [x] T2 陈旧快照重物化 + 失败显式报错：`ensure_workspace_baseline_materialized`
- [x] T3 submodule 显式策略（empty 默认 / init 可选）：`apply_workspace_submodule_strategy`
- [x] T4 工作区身份汇总与标记落盘：`workspace_identity` / `_write_workspace_marker`
- [x] T5 任务开始事件写入身份：direct `merge_event_payload` + worker `task_start` 携带身份（单一投递路径）
- [x] T6 测试：`tests/runtime/test_issue_2136_workspace_baseline_identity.py`
- [x] T7 回归 + lint + check-arch