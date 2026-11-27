# Plan: Issue #4237

## 方案
1. 新增纯函数模块 `src/api/frontend/app/src/lib/personalOrg.js`：
   - `buildPersonalOrgMap(orgs)`：从 profile/orgs 列表提取 `{id: true}` 的个人组织映射。
   - `isPersonalOrg(orgId, map)`：按字符串 id 判定。
2. `IssuesView.vue`：
   - `fetchPersonalOrgMap()`：`G.API.get('/orgs')` 拉取组织清单，30s 内复用缓存；失败降级为空映射（不阻断）。
   - `loadDispatchDetails()`：请求派发列表前先判 `isPersonalOrg(orgId, map)`；
     命中 → 置 `dispatchPersonal=true`、清空列表、不发任何 `/orgs/*/dispatches` 请求；
     未命中 → 走原请求链路。
   - 模板新增 `v-else-if="dispatchPersonal"` 分支，渲染 `dispatch.personal_hint` 静态说明。
3. i18n：`shell/locales/{zh,en}/tasks.json` 新增 `dispatch.personal_hint`；
   `shell/index.html` i18n 缓存版本 98→99（新键可下发）；组件 `TASK_DEFAULTS` 兜底。

## 影响面
- 个人组织：无派发请求、无 400，区块显示"个人空间无组织派发"。
- 团队组织：行为不变（短路判定在前，请求照常）。
- 后端 400 语义保留为防御（Out of Scope）。

## 测试
- `tests/js/test_issue_4237_personal_org_dispatch_short_circuit.js`（node 直跑）：
  纯函数行为 + 短路顺序（判定先于请求）+ 模板静态说明 + 双语文案 + 缓存版本。
