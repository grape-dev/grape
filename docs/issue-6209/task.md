# Task: Issue #6209

- [ ] T1 skill_materialize：read_skill_version_text / resolve_taskbook_skill_baseline / build_taskbook_version_check
- [ ] T2 verify_skill_execution_consistency 接入 taskbook_check（分叉 fail-closed + 结构化字段）
- [ ] T3 调用点经 evaluate_taskbook_version 比对并写入 taskbook/version_ok（materialize_skill_with_fallback 本身不接该参数）
- [ ] T4 direct/worker 调用点解析任务书目标仓/分支基线并透传门禁
- [ ] T5 dispatch_decision 派发单结构化明细（无 dead-letter 台账路径）
- [ ] T6 新增/扩展测试（一致 + 不一致双路径），回归 test_issue1635 / test_issue887 / test_issue5206
- [ ] T7 make lint + scripts/check-arch.py