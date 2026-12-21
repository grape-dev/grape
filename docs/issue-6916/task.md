# Issue #6916 任务拆解

- [x] 定位 `visibilitychange` 恢复路径与 `SkillsView` 挂载契约
- [x] `app.js`：技能视图跳过强制 `nav`，其余视图仍以一级视图名作 nav 目标
- [x] `SkillsView.vue`：页签/上传表单草稿内存 + sessionStorage 保留与回填，`onMounted` 先回填再取数
- [x] 回归用例 `tests/js/test_issue_6916_skills_tab_restore.js`
- [x] 抬高 `skills-view.js` / `all-views.css` / `app.js` 缓存版本并同步棘轮冻结表
- [x] 自审查（5 轴 + 无关内容/敏感信息增量检查）
- [x] 创建 PR 并 A2A 交办 QA