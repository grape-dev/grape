# Plan: Issue #6879 — 工作台跨仓库数据串用修复

## 1. 派发详情绑定当前需求 + 当前仓库

- 后端 `GET /api/orgs/{org_id}/dispatches` 新增 `org_repo_key` 过滤，
  `list_dispatches()` 在编号过滤之上叠加 `org_repo_key=?`。
- 前端 `loadDispatchDetails()` 取当前需求自己的 `repo_key` 一并上送，并对返回项
  二次校验 `org_repo_key` 与编号；不匹配的批次一律丢弃。
- 组织需求可展示但无匹配批次时渲染 `dispatch.no_records`（「暂无派发记录」）。

## 2. 列表/看板按当前仓库收敛

- 新增 `taskInRepo` / `scopeTasks`：卡片带 `repo_key` 且与当前仓库不一致时剔除，
  首次替换、轮询 merge、看板列合并、回合提交四处统一收敛。
- 「我的需求 / 仓库全部」模式持久化记录归属仓库（`tasks_view_mode_repo`），
  读取时归属仓库不一致回退 `mine`。

## 3. 仓库上下文变化使缓存失效

- app.js 在 `_applyRepoState` / `switchRepo` / 组织需求中心入口广播
  `grape:repo-context-changed`。
- IssuesView 维护 `repoScopeKey`：变化时 `resetRepoScopedState()` 清空列表、选中、
  详情、派发、看板列游标与筛选，并把范围重置为当前仓库。
- 在途列表/看板/派发响应按请求发起时的仓库键校验，切仓后直接丢弃。
- 列表缓存键追加组织上下文，避免同用户跨组织复用。

## 4. 卡片/详情仓库标识

- 看板卡片固定展示仓库名（原先仅有创建人时隐藏仓库），列表行补充完整仓库标题。
- 详情展示带平台标识的仓库名（`repoLabel`），区分同名/同编号仓库。

## 5. 仓库下拉按空间隔离 + 选仓对齐组织

- `_repoInOrgScope` 的个人分支只保留个人仓库：被团队组织关联的普通仓库（org_id 指向
  团队组织）与组织自动仓库一样不可见。下拉、选仓标签、仓库维度视图共用这一入口，
  从源头消除「个人空间能选到其它组织仓库」。
- `_syncOrgFromRepo` 去掉「个人空间短路」：显式选仓（仓库大厅/深链）一律把
  `current_org_id` 对齐到仓库所属组织，与 `_applyRepoState` 的写入行为一致。
- `switchRepo` 对齐后调用 `initSidebarRepos()`，仓库下拉按新组织收敛。
- `tests/js/test_issue_5483_repo_org_scope.js`：Test 1/1b 覆盖个人空间隔离（含下拉
  实际渲染），Test 6 覆盖选仓后组织对齐。

## 6. 测试

- `tests/js/test_issue_6879_workbench_cross_repo.js`：覆盖派发绑定、空态、仓库收敛、
  换仓失效、范围重置、仓库标识、组织对齐与服务端过滤接线。
- `tests/mgmt/test_org_dispatch.py::test_list_dispatches_filters_by_source_repo`：
  同编号两仓批次按来源仓库过滤，符合查询语义。