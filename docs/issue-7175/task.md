# Task: Issue #7175

- [x] T1 红：test_fetch_pages_full_window（_fetch(limit=2) 5 行全回）
- [x] T2 绿：public 分页（id 键集 + ORDER BY）+ `_fetch` 页循环 + public 导出明细列序常量
- [x] T3 红→绿：window_of d 后缀契约（`2d`=48h，基线 24h 即红）
- [x] T4 红→绿：明细窗口流式聚合（页内精确裁剪，取数内存与页大小同阶；聚合状态随分组数与组内不同任务数线性）
- [x] T5 全量回归：tests/insight/test_obs_tokens.py 8 passed + make lint
- [x] T6 文档提交（spec/plan/task）
- [x] T7 自审查（5 轴 + pre-PR 检查）→ push feat/issue-7175 → PR #4043（base=dev-liufei）
- [x] T8 Spec 复审整改：内存边界口径按实现校正（engines 每组另持 `task_id` 去重集，三路峰值都不与页大小同阶），spec/plan/本文同句同步