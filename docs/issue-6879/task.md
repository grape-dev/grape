# Task: Issue #6879 — 工作台跨仓库数据串用修复

- [x] 派发列表 API 支持 `org_repo_key` 过滤（route + domain）。
- [x] 派发详情查询绑定当前需求 `issue_number` + `repo_key`，空态显示「暂无派发记录」。
- [x] 列表/看板结果按当前仓库收敛（替换、merge、回合提交）。
- [x] 仓库上下文变更广播并在工作台内重置列表/看板/派发状态。
- [x] 「仓库全部」范围按仓库持久化，换仓回退「我的需求」。
- [x] 看板卡片/列表行/详情展示仓库标识（详情带平台名）。
- [x] 列表缓存键纳入组织上下文。
- [x] 仓库下拉按当前空间隔离（个人空间只列个人仓库），选仓（大厅/深链）对齐组织。
- [x] 同步前端缓存版本棘轮（app.js / issues-view / all-views.css / i18n cacheVer）。
- [x] 新增 JS 回归 `tests/js/test_issue_6879_workbench_cross_repo.js`。
- [x] 新增后端回归 `test_list_dispatches_filters_by_source_repo`。