# Task: Issue #6843

- [ ] T1 后端场景选项聚合：`get_scene_options_for_repos` + public 契约口
- [ ] T2 后端接口：`GET /api/issues/{owner}/{repo}/scene-options`；列表响应带 `scene_options`
- [ ] T3 后端用例：多场景全量、别名键去重、q 搜索、scene_id 过滤一致性
- [ ] T4 前端用例：场景下拉全量取数、超量搜索、选中过滤
- [ ] T5 前端实现：`IssuesView.vue` 场景筛选 + zh/en 文案
- [ ] T6 自审查 + 现有测试回归