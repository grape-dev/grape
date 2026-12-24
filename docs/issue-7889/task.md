# Issue #7889 任务拆解（Task）

> 目标合入分支：`arch-weekly-11-yaw` | Spec：`spec.md` / Plan：`plan.md`

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | composable 状态扩展 | `useKeyAdmin.js`（加载态、请求序号、定位序号、高亮状态） | done |
| 2 | 行内展开与未授权入口 | `PermissionsView.vue`（行内展开行、去授权按钮、ARIA） | done |
| 3 | 编辑定位与高亮 | `PermissionsView.vue`（ref、滚动定位、聚焦、当前 Key 名称、高亮样式） | done |
| 4 | 中英文文案 | `locales/{zh,en}/permissions.json` | done |
| 5 | 回归测试 | `tests/js/test_issue_7889_key_actions_feedback.js` | done |
| 6 | 验证与自审查 | 前端 JS 测试 + 语法门禁 + 五轴自审查 | done |

## 验收对照

| 验收项 | 证据 |
|--------|------|
| 未授权 Key 查看后行内显示「尚未授权」与「去授权」 | 行内展开行 `keyScopes` 判空分支 + `go_grant` 按钮 |
| 已授权 Key 查看结果语义不变 | `keyDetailShown` 渲染范围与能力，复用既有数据路径 |
| 编辑自动定位、显示当前 Key 名称并高亮 | `keyEditSeq` watcher + `keyEditorEl` + `editing_key` + `is-highlight` |
| 长表格与窄屏反馈 | `.tw` 滚动容器 + 行内展开 + `scrollIntoView` 滚动定位 |
| 仅改前端交互展示 | 未触碰授权接口与权限判定逻辑 |
| 文案与测试 | zh/en 文案断言 + 行为级 composable 测试 + 视图交互断言 |