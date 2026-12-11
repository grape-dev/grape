# Task: Issue #6477

- [x] 新增 `src/api/frontend/app/src/lib/repo-order.js`（载入快照 + 展示比较器）
- [x] `ReposView.vue` 接入快照排序，点击星标不再即时重排
- [x] 新增 JS 行为回归 `tests/js/test_issue_6477_favorite_click_order.js`（5/5 通过）并登记 `.github/workflows/lint.yml` tests/js 步骤
- [x] 新增后端跨平台精确键回归 `tests/mgmt/test_issue_6477_favorite_exact_key.py`
- [x] 相关 JS/Python 回归与前端 lint 均通过（命令与结果见 PR 描述）
- [x] 自审查 + 敏感信息增量扫描
- [x] 创建 PR、Issue 评论、A2A 通知 QA