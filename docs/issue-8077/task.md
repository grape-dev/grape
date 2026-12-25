# Issue #8077 任务拆解

1. 新增反馈入口、面板 UI 与 scoped 样式（含 768px 图标化）。
2. 实现登录门、面板校验、`page_url` 拼装与 `/api/feedback` 提交。
3. 实现 `obs_feedback` 曝光/点击/成功/失败打点与降级。
4. 新增 `tests/js/test_obs_feedback_entry_8077.js` 覆盖核心行为。
5. 构建前端并同步缓存棘轮测试与 `index.html` 版本键。
6. 运行相关测试、自审查、创建 PR 并交办 QA。