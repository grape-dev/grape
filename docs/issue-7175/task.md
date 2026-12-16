# Task: Issue #7175

- [ ] T1 红：test_fetch_pages_full_window（_fetch(limit=2) 5 行全回）
- [ ] T2 绿：public 分页（id 键集 + ORDER BY）+ _fetch 页循环 + _DETAIL_COLS 补 id
- [ ] T3 红→绿：window_of d 后缀契约 + engine/task 同源一致回归
- [ ] T4 全量回归：python3 -m unittest（insight 全量）+ 现有测试全通过
- [ ] T5 文档提交（spec/plan/task）
- [ ] T6 自审查（5 轴 + pre-PR 检查）→ push → PR（base=dev-liufei）→ 评论 → A2A QA
