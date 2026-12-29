# Issue #7751 Task — 实现与验证清单

- [x] 派发侧：`_inject_work_branch_env` PR 伪卡片 payload 回退 + 来源标记 + not-applicable 标记
- [x] 派发侧：`scene_recommend` 未选定场景 not-applicable 标记（不写空值）
- [x] 派发侧：`build_task_env` 与 `events.py` 重派携带事件上下文同源回退
- [x] 运行侧：`GRAPE_WORK_BRANCH` 适用性分级与独立计数、跳过无效 WARNING
- [x] 运行侧：保留有声明基线的补齐与不一致告警、#6299 显式 agent_type 分级
- [x] 回归：`tests/runtime/test_issue_7751_work_branch_grading.py`
- [ ] 运行回归：新测试 + 既有 #6299/#3905/#4363 等 runtime 测试
- [ ] 自审查、门禁电池、建 PR、A2A 通知 QA